"""Read-only Type9 next-stage CLI. Never sends game input or execution permits.

Game files and window are observed only. Explicit --query-idle sends one
local status-only mailbox diagnostic (creates normal status request/response
files, never a game action). Without that flag no mailbox is touched.
"""
from argparse import ArgumentParser
from dataclasses import asdict
import json,time,math,re
from pathlib import Path
from trade_event_handoff_candidate import Scope,Line,Evidence,recommend,pending
from trade_snapshot_adapter import read_events,Rejected,timestamp
from jump_runtime_adapter import _stable_json,_latest_session_cursor,TransientSnapshot
from game_hud_diagnostic import windows_reader,validate_window,CaptureError,Window
from type9_mixed_fill_planner import HAV,WITT,require
from edap_local_cli import ROOT,submit,wait_response,ProtocolError

ADDRESS=58129697753944
DEFAULT_DIRECTORY=Path.home()/"Saved Games"/"Frontier Developments"/"Elite Dangerous"
def read_only_idle():
    # Hard-coded status operation; no caller command string or action dispatch.
    nonce=submit(ROOT,"status",ttl=1.)
    return nonce,wait_response(ROOT,nonce,timeout=1.)

def collect(scope,directory,*,query_idle,clock=time.time,mono=time.monotonic,
            window_reader=windows_reader,stable_read=_stable_json,events=read_events,
            start_cursor=_latest_session_cursor,idle_reader=read_only_idle,
            consumed=frozenset(),inflight=frozenset(),expected_balance=None):
    if not query_idle:
        return pending("observe_only","fresh independent idle proof unavailable; explicit --query-idle required")
    if inflight:
        return pending("wait_idle","an external proposal is outstanding")
    try:
        # Scan session baseline before querying Idle to avoid aging the proof.
        directory=Path(directory)
        batch=events(directory,start_cursor(directory),max_records=50000)
        if batch.capped or batch.pending_line or not batch.records:
            return pending("observe_only","journal incomplete or capped")
        dock=[r for r in batch.records if r.data.get("event") in ("Docked","Location","Undocked")][-1]
        wanted=HAV if scope.side=="buy" else WITT
        require(dock.data.get("event") in ("Docked","Location") and
                (dock.data.get("SystemAddress"),dock.data.get("StarSystem"),dock.data.get("MarketID"),dock.data.get("StationName"))==
                (ADDRESS,wanted.system,wanted.market,wanted.station),"exact current route dock identity mismatch")
        w=window_reader();validate_window(w)
        t0=mono();nonce,response=idle_reader();t1=mono()
        if not 0<=t1-t0<=.75:
            return pending("observe_only","status-only helper response too slow")
        require(type(nonce) is str and re.fullmatch(r"[0-9a-f]{32}",nonce)
                and isinstance(response,dict) and set(response)=={"version","nonce","ok","result","error"}
                and response["version"]==1 and response["nonce"]==nonce and response["ok"] is True
                and response["error"] is None and type(response["result"]) is dict,
                "invalid or unmatched helper diagnostic response")
        idle=response["result"]
        if idle.get("running") is not False or idle.get("other_assists") is not False or idle.get("mode") is not None:
            return pending("wait_idle","helper or another assist is not idle")
        require(idle.get("game_foreground") is True and idle.get("ship_cached")=="type9"
                and idle.get("cargo_capacity_cached")==784,"helper foreground/ship evidence mismatch")
        # No start/stop/prepare/align commands. Observe exact stable file data.
        snapshot_started_wall=clock()
        status=stable_read(directory/"Status.json")
        cargo=stable_read(directory/"Cargo.json")
        market=stable_read(directory/"Market.json")
        if (stable_read(directory/"Market.json")!=market or stable_read(directory/"Cargo.json")!=cargo
                or stable_read(directory/"Status.json")!=status):
            return pending("observe_only","snapshot generation changed during read")
        tail=events(directory,batch.cursor,max_records=1)
        if tail.capped or tail.pending_line or tail.records or tail.cursor!=batch.cursor:
            return pending("observe_only","journal advanced during read")
        w2=window_reader();validate_window(w2)
        if w!=w2:return pending("observe_only","foreground game window changed")
        captured=clock();end_mono=mono()
        if not 0<=end_mono-t0<=.75:
            return pending("observe_only","local Idle proof expired while collecting")
        # Match the independent helper read to stable fresh raw Status values.
        raw=status[0]
        if not 0<=captured-status[1]<=15 or not 0<=captured-timestamp(raw.get("timestamp"))<=15:
            return pending("observe_only","current Status timestamp/mtime stale or future")
        require(all(idle.get(k)==raw.get(v) for k,v in (
            ("flags","Flags"),("flags2","Flags2"),("gui_focus","GuiFocus"),
            ("destination","Destination"),("balance","Balance"),("cargo","Cargo"))),
            "helper/raw Status mismatch")
        if expected_balance is not None:
            require(type(expected_balance) is int and raw.get("Balance")==expected_balance,"expected live balance mismatch")
        e=Evidence(batch,raw,cargo[0],market[0],w2.hwnd,w.hwnd,captured,snapshot_started_wall,True,True,False)
        # No additional action after this wall timestamp except pure planner.
        # Wall clock jumps during the operation are rejected by planner freshness.
        now=clock()
        return recommend(scope,e,now,consumed=consumed,inflight=inflight)
    except TransientSnapshot as exc:
        return pending("observe_only",str(exc))
    except (TimeoutError,ProtocolError,CaptureError) as exc:
        return pending("observe_only",str(exc))
    except (Rejected,OSError,ValueError,TypeError,KeyError,AttributeError,IndexError) as exc:
        return pending("blocked",str(exc))

def parse_line(value):
    parts=value.split(":")
    if len(parts)!=3:raise ValueError("line must be commodity:quantity:price_limit")
    return Line(parts[0],int(parts[1]),int(parts[2]))

def main(argv=None):
    p=ArgumentParser(description=__doc__)
    p.add_argument("--journal-directory",type=Path,default=DEFAULT_DIRECTORY)
    p.add_argument("--leg-id",required=True);p.add_argument("--start-identity",required=True)
    p.add_argument("--baseline-balance",required=True,type=int)
    p.add_argument("--side",required=True,choices=("buy","sell"))
    p.add_argument("--line",required=True,action="append",help="commodity:quantity:maximum buy / minimum sell unit price")
    p.add_argument("--reserve",required=True,type=int)
    p.add_argument("--expected-balance",type=int)
    p.add_argument("--consumed-token",action="append",default=[])
    p.add_argument("--inflight-token",action="append",default=[])
    p.add_argument("--query-idle",action="store_true",help="explicitly request status-only EDAP local mailbox diagnostic")
    a=p.parse_args(argv)
    try:
        scope=Scope(a.leg_id,a.start_identity,a.baseline_balance,a.side,tuple(parse_line(x) for x in a.line),a.reserve)
        r=collect(scope,a.journal_directory,query_idle=a.query_idle,
                  consumed=frozenset(a.consumed_token),inflight=frozenset(a.inflight_token),expected_balance=a.expected_balance)
    except ValueError as exc:r=pending("blocked",str(exc))
    print(json.dumps({"mode":"read_only_preflight","system_address":ADDRESS,**asdict(r)},ensure_ascii=True))
    return 0 if r.state in ("trade_menu_preflight","market_refresh_preflight","departure_preflight") else 1
if __name__=="__main__":raise SystemExit(main())
