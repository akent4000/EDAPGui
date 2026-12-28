"""Read-only evidence collector and durable one-shot callback adapter.

No game input, screen capture, OCR, menu navigation, or market networking.
A future caller must provide an independent image verifier and foreground
attestor. Fake callbacks are used only by tests. A callback is invoked at most
once per persisted checkpoint; a crash or exception is an uncertain outcome.
"""
from collections import deque
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, fields, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import struct
import tempfile
import time
from trade_validation_lab import Plan, Rejected, State
from trade_snapshot_adapter import Cursor, JournalState, journal_files, read_events, read_json, update_context
from trade_task_orchestrator import (Evidence, Order, Phase, Preview, Task,
                                    blocked, claim, observe, prepare, require, waiting)


@dataclass(frozen=True)
class ScreenshotFixture:
    png_bytes: bytes
    captured_at: float
    window_id: int
    width: int
    height: int

    @property
    def digest(self):
        return hashlib.sha256(self.png_bytes).hexdigest()


@dataclass(frozen=True)
class DialogProof:
    screenshot_sha256: str
    window_id: int
    captured_at: float
    process_name: str
    confirmation_visible: bool
    exact_labels_verified: bool
    market: int
    station: str
    system: str
    side: str
    commodity: str
    amount: int
    unit_price: int
    total: int


@dataclass(frozen=True)
class ForegroundProof:
    window_id: int
    process_name: str
    is_foreground: bool
    checked_at: float


@dataclass(frozen=True)
class SubmissionPermit:
    order_id: str
    token: str
    side: str
    commodity: str
    market: int
    amount: int
    unit_price: int
    total: int


def fresh_time(value,now,age):
    return type(value) in (float,int) and math.isfinite(value) and 0<=now-value<=age


def is_game(name):
    return type(name) is str and name.casefold()=="elitedangerous64.exe"


def fixture_check(fixture,now,max_age):
    require(isinstance(fixture,ScreenshotFixture) and type(fixture.png_bytes) is bytes
            and 33<=len(fixture.png_bytes)<=20*1024*1024,"missing or oversized game screenshot fixture")
    require(fixture.png_bytes[:8]==b"\x89PNG\r\n\x1a\n" and fixture.png_bytes[12:16]==b"IHDR",
            "expected explicit PNG screenshot")
    width,height=struct.unpack(">II",fixture.png_bytes[16:24])
    require(type(fixture.width) is int and type(fixture.height) is int and
            (width,height)==(fixture.width,fixture.height) and 100<=width<=8192 and 100<=height<=8192,
            "screenshot dimensions mismatch")
    require(type(fixture.window_id) is int and fixture.window_id>0
            and fresh_time(fixture.captured_at,now,max_age),"stale screenshot or invalid window")


def check_foreground(fixture,callback,now,age=1.0):
    require(callable(callback),"independent foreground verifier not implemented")
    proof=callback()
    require(isinstance(proof,ForegroundProof) and proof.is_foreground is True
            and is_game(proof.process_name) and proof.window_id==fixture.window_id
            and fresh_time(proof.checked_at,now,age),"exact game foreground not verified")
    return proof


def preview_from_fixture(order,fixture,verifier,foreground,now,age=1.5):
    """The independent image verifier is given ONLY the screenshot fixture,
    never the expected order, quotes or journal values to avoid echoing them.
    This adapter verifies its evidence contract, not the OCR implementation.
    """
    fixture_check(fixture,now,age)
    require(callable(verifier),"independent exact confirmation dialog verifier not implemented")
    check_foreground(fixture,foreground,now)
    p=verifier(fixture)
    require(isinstance(p,DialogProof),"invalid dialog attestation schema")
    require(p.screenshot_sha256==fixture.digest and p.window_id==fixture.window_id
            and p.captured_at==fixture.captured_at and is_game(p.process_name),
            "dialog attestation not tied to supplied screenshot/window")
    require(p.confirmation_visible is True and p.exact_labels_verified is True,
            "exact confirmation dialog not independently verified")
    require((p.market,p.station,p.system,p.side,p.commodity,p.amount)==
            (order.market,order.station,order.system,order.side,order.commodity,order.amount),
            "independent screenshot fields do not match exact order")
    require(all(type(v) is int and v>0 for v in (p.market,p.amount,p.unit_price,p.total))
            and p.total==p.unit_price*p.amount,"invalid confirmation prices or quantity")
    return Preview(fixture.digest,fixture.captured_at,p.market,p.side,p.commodity,p.amount,
                   p.unit_price,p.total,True,True)


def calibrated_market_regions(calibration_path):
    """Reuse the existing EDStationServicesInShip calibrated ROI hierarchy.
    The rectangles are *crop candidates only*, never proof of a trade dialog.
    No ED_AP/Screen_Regions imports or UI-input methods are used.
    """
    data=read_json(calibration_path)
    prefix="EDStationServicesInShip.commodities_market"
    def rect(key):
        node=data.get(key)
        require(type(node) is dict and type(node.get("rect")) is list
                and len(node["rect"])==4,"missing calibrated market ROI")
        values=node["rect"]
        require(all(type(v) in (float,int) and math.isfinite(v) and 0<=v<=1 for v in values)
                and values[0]<values[2] and values[1]<values[3],"invalid calibrated market ROI")
        return tuple(float(v) for v in values)
    outer=rect(prefix)
    x,y,r,b=outer
    result={"market":outer}
    for name in ("commodity_column","commodity_name","buy_qty_box","sell_qty_box"):
        l,t,rr,bb=rect(prefix+".subregion."+name)
        result[name]=(x+(r-x)*l,y+(b-y)*t,x+(r-x)*rr,y+(b-y)*bb)
    return result


class SnapshotReader:
    """Bounded complete-line journal replay, read-only game files."""
    def __init__(self,directory,*,max_session_records=50000,max_transaction_records=100):
        self.directory=Path(directory)
        require(type(max_session_records) is int and 1<=max_session_records<=100000
                and type(max_transaction_records) is int and 1<=max_transaction_records<=1000,
                "invalid read bounds")
        self.max_session_records=max_session_records
        self.max_transaction_records=max_transaction_records

    def session_cursor(self):
        files=journal_files(self.directory)
        last=files[-1].name
        m=re.fullmatch(r"(Journal\..+)\.(\d{2,})\.log",last)
        require(m is not None,"unrecognized session journal naming")
        first=m.group(1)+".01.log"
        require(any(f.name==first for f in files),"session start journal missing")
        return Cursor(first)

    def evidence(self,preview):
        batch=read_events(self.directory,self.session_cursor(),max_records=self.max_session_records)
        require(not batch.capped and not batch.pending_line,"journal session incomplete or exceeds scan bound")
        ctx=update_context(JournalState(),batch.records)
        require(ctx.docked and ctx.market is not None and ctx.market_open_time is not None,
                "exact current dock and market-open journal event missing")
        docks=[r for r in batch.records if r.data["event"] in ("Docked","Location")]
        markets=[r for r in batch.records if r.data["event"]=="Market"]
        require(docks and markets,"no current dock/market records")
        dock,market=docks[-1],markets[-1]
        data=read_json(self.directory/"Market.json")
        cargo=read_json(self.directory/"Cargo.json")
        status=read_json(self.directory/"Status.json")
        require(status.get("GuiFocus")==5,"station-services game GUI focus not confirmed")
        # If files/events changed while reading, do not manufacture a coherent snapshot.
        second=read_events(self.directory,batch.cursor,max_records=1)
        require(not second.records and not second.pending_line and not second.capped
                and second.cursor==batch.cursor,"journal advanced during pre-trade read")
        require(data==read_json(self.directory/"Market.json")
                and cargo==read_json(self.directory/"Cargo.json"),
                "market or cargo changed during pre-trade read")
        return Evidence(data,status,cargo,ctx,batch.cursor,dock,market,preview)

    def post(self,baseline):
        batch=read_events(self.directory,baseline,max_records=self.max_transaction_records)
        if batch.capped or batch.pending_line:
            return batch,{},{}
        from jump_runtime_adapter import _stable_json
        status=_stable_json(self.directory/"Status.json")
        cargo=_stable_json(self.directory/"Cargo.json")
        second=read_events(self.directory,batch.cursor,max_records=1)
        if (second.records or second.pending_line or second.capped or second.cursor!=batch.cursor
                or cargo!=_stable_json(self.directory/"Cargo.json")
                or status!=_stable_json(self.directory/"Status.json")):
            return None
        return batch,status[0],cargo[0]


def strict_obj(value,cls):
    require(type(value) is dict and set(value)=={f.name for f in fields(cls)},
            "malformed durable "+cls.__name__)
    return value


def decode_task(raw):
    d=dict(strict_obj(raw,Task))
    d["order"]=Order(**strict_obj(d["order"],Order))
    d["phase"]=Phase(d["phase"])
    d["baseline"]=Cursor(**strict_obj(d["baseline"],Cursor))
    d["context"]=JournalState(**strict_obj(d["context"],JournalState))
    plan=dict(strict_obj(d["plan"],Plan))
    plan["before"]=State(**strict_obj(plan["before"],State))
    d["plan"]=Plan(**plan)
    task=Task(**d)
    require(type(task.revision) is int and task.revision>=0 and type(task.polls) is int
            and task.polls>=0 and type(task.token) is str and len(task.token)==64,
            "invalid durable checkpoint scalars")
    return task


@dataclass(frozen=True)
class Ledger:
    task: Task
    consumed_tokens: tuple[str,...]=()
    seen_events: tuple[str,...]=()


class TradeStore:
    """One durable checkpoint per order file, single-writer O_EXCL lease.
    Stale lock or other order is a blocker; never delete unrelated locks/files.
    """
    def __init__(self,path):
        self.path=Path(path)
        self.lock=self.path.with_name(self.path.name+".lock")

    @contextmanager
    def lease(self):
        try: fd=os.open(self.lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
        except FileExistsError as exc:raise Rejected("trade checkpoint busy/stale lock") from exc
        try:yield
        finally:
            os.close(fd)
            self.lock.unlink()

    def load(self):
        try:
            def pairs(items):
                d={}
                for k,v in items:
                    require(k not in d,"duplicate checkpoint JSON key")
                    d[k]=v
                return d
            data=json.loads(self.path.read_text(encoding="utf-8"),object_pairs_hook=pairs)
            require(type(data) is dict and set(data)=={"task","consumed_tokens","seen_events"},
                    "invalid ledger fields")
            for key in ("consumed_tokens","seen_events"):
                require(type(data[key]) is list and all(type(x) is str and x for x in data[key])
                        and len(data[key])==len(set(data[key])),"invalid token/event ledger")
            task=decode_task(data["task"])
            consumed=tuple(data["consumed_tokens"])
            seen=tuple(data["seen_events"])
            require((task.phase!=Phase.PREPARED)==(task.token in consumed),
                    "checkpoint/token state inconsistent")
            if task.phase==Phase.COMMITTED:
                require(task.event_id in seen and task.actual_quantity==task.order.amount,
                        "committed checkpoint/event ledger inconsistent")
            return Ledger(task,consumed,seen)
        except (OSError,ValueError,TypeError,KeyError) as exc:
            raise Rejected("cannot read durable trade ledger: "+str(exc)) from exc

    def _write(self,ledger):
        temp=None
        try:
            with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=self.path.parent,
                                             delete=False) as f:
                temp=Path(f.name)
                json.dump(asdict(ledger),f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp,self.path)
        finally:
            if temp and temp.exists():temp.unlink()

    def create(self,task):
        require(task.phase==Phase.PREPARED,"only prepared task can create ledger")
        with self.lease():
            require(not self.path.exists(),"order already has durable checkpoint")
            ledger=Ledger(task)
            self._write(ledger)
            return ledger

    def cas(self,expected,new_task):
        with self.lease():
            actual=self.load()
            require(actual==expected and new_task.revision==actual.task.revision+1
                    and new_task.token==actual.task.token,"stale checkpoint or invalid transition")
            consumed=actual.consumed_tokens
            seen=actual.seen_events
            if new_task.phase==Phase.ISSUED:
                require(actual.task.phase==Phase.PREPARED and new_task.token not in consumed,
                        "token already consumed")
                consumed=consumed+(new_task.token,)
            else:
                require(actual.task.phase in (Phase.ISSUED,Phase.WAITING)
                        and new_task.phase in (Phase.WAITING,Phase.COMMITTED,Phase.BLOCKED),
                        "invalid state transition")
            if new_task.phase==Phase.COMMITTED:
                require(new_task.event_id and new_task.event_id not in seen,"duplicate event commit")
                seen=seen+(new_task.event_id,)
            ledger=Ledger(new_task,consumed,seen)
            self._write(ledger)
            return ledger


# Only fixed stage names and relative monotonic durations leave the instrument.
# No order IDs, permit tokens, labels, frame bytes, wall times or exception text.
TIMING_STAGES = frozenset({
    "prepare_preview","prepare_dialog_verifier","prepare_snapshot","prepare_evidence_freshness",
    "prepare_plan","prepare_checkpoint",
    "submit_load","submit_preview","submit_dialog_verifier","submit_snapshot","submit_evidence_freshness",
    "submit_claim","submit_checkpoint","submit_final_freshness","submit_block_cas",
    "submit_callback","observe_load","observe_receipt_poll","observe_reconcile",
    "observe_cas",
})
MAX_TIMING_SAMPLES = 512
MAX_TIMING_TICK = (1 << 63)-1


@dataclass(frozen=True)
class TradeTimingSample:
    stage: str
    duration_ns: int
    outcome: str  # "returned" or "raised"; not a trade verdict


class TradeStageTiming:
    """Optional bounded in-memory diagnostics. Never persisted with the ledger.

    Uses only a built-in monotonic clock, not the transaction wall clock.
    No callbacks, logging, file output, locking waits or game I/O.
    Ordinary timing/diagnostic failures drop the sample.
    """
    def __init__(self, capacity=MAX_TIMING_SAMPLES):
        if type(capacity) is not int or not 1<=capacity<=MAX_TIMING_SAMPLES:
            raise ValueError("invalid trade timing capacity")
        self._samples=deque(maxlen=capacity)

    def snapshot(self):
        return tuple(self._samples)

    @staticmethod
    def _tick():
        try:
            t=time.perf_counter_ns()
            if type(t) is int and 0<=t<=MAX_TIMING_TICK:
                return t
        except Exception:
            pass
        return None

    @contextmanager
    def measure(self,stage):
        start=self._tick()
        outcome="raised"
        try:
            yield
            outcome="returned"
        finally:
            # See original exception/return unchanged even if clock/append fails.
            try:
                end=self._tick()
                if (stage in TIMING_STAGES and start is not None and end is not None
                        and start<=end):
                    self._samples.append(TradeTimingSample(stage,end-start,outcome))
            except Exception:
                pass


class TradeRuntime:
    """Caller-owned adapters only; no default game UI or foreground hooks."""
    def __init__(self,reader,store,*,dialog_verifier=None,foreground_verifier=None,clock=time.time,timing=None):
        self.reader=reader
        self.store=store
        self.dialog_verifier=dialog_verifier
        self.foreground_verifier=foreground_verifier
        self.clock=clock
        # Accept the built-in collector only; never execute arbitrary sinks.
        self.timing=timing if type(timing) is TradeStageTiming else None

    def _measure(self,stage):
        return self.timing.measure(stage) if self.timing is not None else nullcontext()

    def _evidence(self,order,fixture,age,operation):
        verifier=self.dialog_verifier
        if self.timing is not None and callable(verifier):
            original_verifier=verifier
            def verifier(f):
                with self._measure(operation+"_dialog_verifier"):
                    return original_verifier(f)
        with self._measure(operation+"_preview"):
            now=self.clock()
            preview=preview_from_fixture(order,fixture,verifier,
                                         self.foreground_verifier,now,age)
        with self._measure(operation+"_snapshot"):
            evidence=self.reader.evidence(preview)
        # Re-evaluate time after expensive reads; caller-supplied fixture must
        # still be fresh, not merely fresh before journal parsing.
        with self._measure(operation+"_evidence_freshness"):
            now=self.clock()
            fixture_check(fixture,now,age)
            check_foreground(fixture,self.foreground_verifier,now)
        return evidence,now

    def prepare(self,order,fixture,**limits):
        evidence,now=self._evidence(order,fixture,limits.get("preview_age",1.5),"prepare")
        with self._measure("prepare_plan"):
            task=prepare(order,evidence,now,**limits)
        with self._measure("prepare_checkpoint"):
            return self.store.create(task)

    def submit_once(self,fixture,submit_callback):
        require(callable(submit_callback),"caller-owned submit callback required")
        with self._measure("submit_load"):
            ledger=self.store.load()
        task=ledger.task
        require(task.phase==Phase.PREPARED,"trade already issued/committed/blocked; do not resubmit")
        evidence,now=self._evidence(task.order,fixture,task.preview_age,"submit")
        with self._measure("submit_claim"):
            issued=claim(task,evidence,now,consumed_tokens=set(ledger.consumed_tokens))
        # Durable CAS and consumed token are written before caller action.
        with self._measure("submit_checkpoint"):
            persisted=self.store.cas(ledger,issued)
        try:
            with self._measure("submit_final_freshness"):
                now=self.clock()
                fixture_check(fixture,now,task.preview_age)
                check_foreground(fixture,self.foreground_verifier,now)
        except Rejected as exc:
            with self._measure("submit_block_cas"):
                return self.store.cas(persisted,blocked(issued,"foreground/fixture changed before callback: "+str(exc)))
        permit=SubmissionPermit(issued.order.order_id,issued.token,issued.order.side,
            issued.order.commodity,issued.order.market,issued.order.amount,
            issued.unit_price,issued.order.amount*issued.unit_price)
        try:
            with self._measure("submit_callback"):
                submit_callback(permit)
        except Exception as exc:
            # Callback may have acted. Preserve ISSUED and consumed token for
            # read-only observation. Never retry even if callback raised.
            raise Rejected("caller callback uncertain; issued checkpoint retained; do not resubmit") from exc
        return persisted

    def observe_once(self):
        with self._measure("observe_load"):
            ledger=self.store.load()
        task=ledger.task
        require(task.phase in (Phase.ISSUED,Phase.WAITING),"no pending trade to observe")
        now=self.clock()
        if now>task.deadline or task.polls>=task.max_polls or now<task.prepared_at:
            result=blocked(task,"evidence deadline; do not resubmit")
        else:
            try:
                with self._measure("observe_receipt_poll"):
                    evidence=self.reader.post(task.baseline)
                now=self.clock()
                if now>task.deadline:
                    result=blocked(task,"evidence deadline; do not resubmit")
                elif evidence is None:
                    result=waiting(task,"journal/cargo advanced during read; gather evidence only")
                else:
                    with self._measure("observe_reconcile"):
                        result=observe(task,*evidence,now,seen_events=set(ledger.seen_events))
            except Rejected as exc:
                from jump_runtime_adapter import TransientSnapshot
                now=self.clock()
                if isinstance(exc,TransientSnapshot) and task.prepared_at<=now<=task.deadline:
                    # Only observation is retried, within the original durable
                    # poll budget. The consumed submission token stays issued.
                    result=waiting(task,"transient snapshot; gather evidence only")
                else:
                    result=blocked(task,"read-only journal/snapshot error: "+str(exc))
        with self._measure("observe_cas"):
            return self.store.cas(ledger,result)
