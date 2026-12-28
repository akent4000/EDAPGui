"""Local-only EDAPGui CLI mailbox; no sockets, shell or game input.
Single UI-thread consumer: Dispatcher.poll() calls only injected allowlisted
handlers. Mutating handlers must independently verify game foreground/state.
The mailbox is under the user's checkout; preserve its inherited private ACL.
"""
from __future__ import annotations
import argparse
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parent / "configs" / ".edap-control"
MAX_BYTES = 16_384
TTL = 20.0
MAX_TTL = 30.0
COMMANDS = frozenset(("status", "start_align", "start_jump", "stop", "prepare_station"))
CLI_COMMANDS = {"status":"status", "start-align":"start_align", "start-jump":"start_jump", "stop":"stop", "prepare-station":"prepare_station"}
NONCE = re.compile(r"[0-9a-f]{32}")
REQ = re.compile(r"([0-9a-f]{32})\.request\.json")


class ProtocolError(ValueError):
    pass


def _regular(path: Path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or getattr(s, "st_file_attributes", 0) & 1024:
        raise ProtocolError("not a regular mailbox file")
    return s


def prepare(root: Path):
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for p in (root, root.parent):
        s = p.lstat()
        if not stat.S_ISDIR(s.st_mode) or getattr(s, "st_file_attributes", 0) & 1024:
            raise ProtocolError("unsafe mailbox directory")
    if os.name != "nt" and root.stat().st_mode & 0o077:
        raise ProtocolError("mailbox must be owner-only")
    return root


def _encode(value):
    raw = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise ProtocolError("JSON too large")
    return raw


def _write_atomic(path: Path, value):
    raw = _encode(value)
    tmp = path.parent / ("." + uuid.uuid4().hex + ".tmp")
    try:
        with open(tmp, "xb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try: tmp.unlink()
        except FileNotFoundError: pass


def _pairs(pairs):
    out = {}
    for k,v in pairs:
        if k in out: raise ProtocolError("duplicate JSON key")
        out[k]=v
    return out


def _load(path):
    if _regular(path).st_size > MAX_BYTES:
        raise ProtocolError("JSON too large")
    with open(path,"rb") as f:
        raw = f.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES: raise ProtocolError("JSON too large")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ProtocolError("nonfinite JSON")))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ProtocolError("invalid JSON") from exc


def _number(v):
    if type(v) not in (float, int):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def validate_request(value, nonce, now):
    required={"version","nonce","command","created","expires"}
    if not isinstance(value,dict) or set(value)!=required or type(value["version"]) is not int or value["version"]!=1:
        raise ProtocolError("invalid request schema")
    if not isinstance(value["nonce"],str) or not NONCE.fullmatch(value["nonce"]) or value["nonce"]!=nonce:
        raise ProtocolError("nonce mismatch")
    if not isinstance(value["command"],str) or value["command"] not in COMMANDS:
        raise ProtocolError("unsupported command")
    created,expires=value["created"],value["expires"]
    if not _number(created) or not _number(expires) or not 0 < expires-created <= MAX_TTL:
        raise ProtocolError("invalid TTL")
    if not _number(now) or not created <= now < expires:
        raise ProtocolError("expired or future request")
    return value["command"]


def submit(root, command, *, now=None, ttl=TTL):
    if command not in COMMANDS: raise ProtocolError("unsupported command")
    if not _number(ttl) or not 0 < ttl <= MAX_TTL: raise ProtocolError("invalid TTL")
    now=time.time() if now is None else now
    if not _number(now): raise ProtocolError("invalid clock")
    root=prepare(root)
    nonce=uuid.uuid4().hex
    req={"version":1,"nonce":nonce,"command":command,"created":now,"expires":now+ttl}
    validate_request(req,nonce,now)
    _write_atomic(root/(nonce+".request.json"),req)
    return nonce


def read_response(root, nonce):
    if not isinstance(nonce,str) or not NONCE.fullmatch(nonce): raise ProtocolError("invalid nonce")
    p=Path(root)/(nonce+".response.json")
    try: r=_load(p)
    except FileNotFoundError: return None
    if not isinstance(r,dict) or set(r)!={"version","nonce","ok","result","error"} or r["version"]!=1 or r["nonce"]!=nonce or type(r["ok"]) is not bool:
        raise ProtocolError("invalid response")
    return r


def wait_response(root, nonce, timeout=TTL):
    if not _number(timeout) or not 0 < timeout <= MAX_TTL: raise ProtocolError("invalid response timeout")
    deadline=time.monotonic()+timeout
    while True:
        r=read_response(root,nonce)
        if r is not None: return r
        remaining=deadline-time.monotonic()
        if remaining<=0: raise TimeoutError("EDAPGui response timed out; command outcome unknown, do not automatically retry")
        time.sleep(min(0.1,remaining))


class Dispatcher:
    """Poll only on the owner UI thread; inject status separately from actions.
    Caller must prevent reentrancy, ensure only one Dispatcher consumes mailbox,
    and return bounded JSON-serializable results. No callback on invalid request.
    Durable .claimed nonce is created before dispatch and never replayed.
    """
    def __init__(self, root, *, status, start_align, start_jump, stop, prepare_station=None, clock=time.time):
        self.root=prepare(root)
        self.handlers={"status":status,"start_align":start_align,"start_jump":start_jump,"stop":stop,"prepare_station":prepare_station or (lambda:{"accepted":False,"reason":"station_proof_not_available"})}
        if not all(callable(h) for h in self.handlers.values()): raise TypeError("handlers must be callable")
        self.clock=clock
        self.busy=False

    def _respond(self,nonce,ok,result=None,error=None):
        p=self.root/(nonce+".response.json")
        # Preserve the first response, including a success, against replays.
        if p.exists(): return
        value={"version":1,"nonce":nonce,"ok":ok,"result":result,"error":error}
        try: _write_atomic(p,value)
        except (TypeError,ValueError,RecursionError):
            _write_atomic(p,{"version":1,"nonce":nonce,"ok":False,"result":None,"error":"invalid_handler_result"})

    def _dispatch(self,p,nonce):
        claim=self.root/(nonce+".claimed")
        try:
            # Exclusive create is the durable duplicate barrier, also on restart.
            with open(claim,"xb") as f:
                f.write(b"1\n"); f.flush(); os.fsync(f.fileno())
        except FileExistsError:
            self._respond(nonce,False,error="duplicate_request")
            try: p.unlink()
            except FileNotFoundError: pass
            return
        try:
            cmd=validate_request(_load(p),nonce,self.clock())
            try: result=self.handlers[cmd]()
            except Exception:
                self._respond(nonce,False,error="handler_failed")
            else: self._respond(nonce,True,result=result)
        except (ProtocolError,OSError) as exc:
            self._respond(nonce,False,error=str(exc) if isinstance(exc,ProtocolError) else "mailbox_read_failed")
        finally:
            try: p.unlink()
            except FileNotFoundError: pass

    def poll(self, limit=8):
        if self.busy: return 0
        if type(limit) is not int or not 1<=limit<=32: raise ValueError("invalid poll limit")
        self.busy=True
        count=0
        try:
            # Only matching names; never process arbitrary directory contents.
            with os.scandir(self.root) as entries:
                for entry in entries:
                    match=REQ.fullmatch(entry.name)
                    if match is None: continue
                    self._dispatch(self.root/entry.name,match.group(1)); count+=1
                    if count>=limit: break
            return count
        finally: self.busy=False


def validate_task_file(path):
    """Offline structural validation only; never contacts the game mailbox."""
    from dataclasses import asdict
    from elite_task_plan import parse_task
    path=Path(path)
    limit=1_000_000
    if _regular(path).st_size>limit: raise ProtocolError("task file too large")
    with path.open("rb") as f:
        raw=f.read(limit+1)
    if len(raw)>limit: raise ProtocolError("task file too large")
    task=parse_task(raw.decode("utf-8-sig"))
    return {"ok":True,"mode":"offline_validation","execution_supported":False,
            "total_stages":task.total,"task":asdict(task)}


def main(argv=None):
    parser=argparse.ArgumentParser(description="Local Elite Dangerous EDAPGui control; no network")
    parser.add_argument("command",choices=(*CLI_COMMANDS,"validate-task"))
    parser.add_argument("--timeout",type=float,default=TTL)
    parser.add_argument("--task",type=Path,help="JSON plan for offline validation only")
    a=parser.parse_args(argv)
    if a.command=="validate-task":
        if a.task is None: parser.error("validate-task requires --task")
        try: result=validate_task_file(a.task)
        except (ValueError,OSError,RecursionError) as exc:
            print(json.dumps({"ok":False,"mode":"offline_validation","error":str(exc)}),file=sys.stderr)
            return 2
        print(json.dumps(result,ensure_ascii=True))
        return 0
    if a.task is not None: parser.error("--task is only valid for validate-task")
    try:
        nonce=submit(ROOT,CLI_COMMANDS[a.command],ttl=a.timeout)
        r=wait_response(ROOT,nonce,a.timeout)
    except (ProtocolError,OSError,TimeoutError) as exc:
        print(json.dumps({"ok":False,"error":str(exc)}),file=sys.stderr)
        return 2
    print(json.dumps(r,ensure_ascii=True))
    rejected=isinstance(r.get("result"),dict) and r["result"].get("accepted") is False
    return 0 if r["ok"] and not rejected else 1

if __name__=="__main__": raise SystemExit(main())
