"""Standalone caller-owned Elite Dangerous ship-service adapter.
Read-only by default: preview() and poll() never send input. No game key API
is imported or implemented. execute_one() requires explicit caller approval,
a fresh exact UI quote, independently verified dock/foreground/status/journal,
and a caller-owned durable checkpoint callback before one injected Select.
A pending/uncertain action is never retried. No live execution at import/CLI.
"""
from dataclasses import dataclass,asdict
import hashlib,math,time,copy
from pathlib import Path
import cv2,numpy as np
from docking_validation_lab import Station,normalized
from docking_evidence_adapter import Cursor as GateCursor
from station_service_validation import ServiceGate,ServiceEvidence,ORDER,Phase
from station_service_recognition import identify,already_full,VERIFIED_LABELS,FULL_LABELS,Text
from game_hud_diagnostic import Window,validate_window
from trade_snapshot_adapter import Cursor,Record,Batch,read_events,read_json

DOCKED=1<<0
MAIN=1<<24
UNSAFE=(1<<1)|(1<<4)|(1<<17)|(1<<22)|(1<<23)|(1<<30)

class RuntimeBlocked(RuntimeError):pass

@dataclass(frozen=True)
class FullProof:
    """Independent same-frame disabled-control proof; default runtime has no
    disabled detector. The detector must establish actual selected tile, the
    disabled blue/white appearance and exact max text, not infer from cost=0.
    """
    action:str
    tile:int
    label:Text
    frame_sha256:str
    disabled_visual_verified:bool
    selected_verified:bool
    hull_pct:int|None=None

@dataclass(frozen=True)
class Preview:
    action:str
    cost:int
    already_full:bool
    captured_at:float
    frame_sha256:str
    cursor:Cursor
    balance:int
    window:Window
    evidence:ServiceEvidence


def gate_cursor(c):return GateCursor(c.file,c.sequence)


def frame_digest(frame):
    return hashlib.sha256(np.ascontiguousarray(frame).tobytes()).hexdigest()


def dock_record_matches(station,address,record,cursor):
    return (isinstance(record,Record) and isinstance(cursor,Cursor)
            and type(address) is int and address>0 and record.sequence==cursor.sequence
            and record.file==cursor.file and type(cursor.offset) is int and cursor.offset>record.offset
            and bool(cursor.anchor) and bool(record.identity))


def local_sources(directory):
    """Explicit adapter factory only; importing or constructing does no capture.
    Caller must own the user's current game session. No input callback supplied.
    """
    from game_hud_diagnostic import live_frame,windows_reader
    from jump_runtime_adapter import _stable_json
    directory=Path(directory)
    return dict(capture=live_frame,foreground_reader=windows_reader,
                status_reader=lambda:_stable_json(directory/"Status.json")[0],
                journal_reader=lambda c:read_events(directory,c,max_records=500))

class ServiceRuntime:
    def __init__(self,station:Station,system_address:int,docked_record:Record,docked_cursor:Cursor,
                 initial_balance:int,*,capture,foreground_reader,status_reader,journal_reader,
                 ocr=None,recognizer=identify,full_detector=None,clock=time.monotonic,
                 budget=100_000,allow_verified_repair_rounding=False,max_age=1.5):
        if not dock_record_matches(station,system_address,docked_record,docked_cursor):
            raise ValueError("exact Docked journal cursor required")
        if not 0<max_age<=2:raise ValueError("invalid frame freshness")
        self.station=station;self.address=system_address;self.cursor=docked_cursor
        self.docked_identity=docked_record.identity;self.docked_event=dict(docked_record.data)
        self.gate=ServiceGate.after_docked(station,system_address,docked_record.data,gate_cursor(docked_cursor),initial_balance,budget=budget,allow_verified_repair_rounding=allow_verified_repair_rounding)
        self.capture=capture;self.foreground_reader=foreground_reader;self.status_reader=status_reader;self.journal_reader=journal_reader
        self.ocr=ocr;self.recognizer=recognizer;self.full_detector=full_detector;self.clock=clock;self.max_age=max_age
        self.pending=None;self.uncertain=False;self.busy=False;self.last_error=""

    def _block(self,reason,*,terminal=False):
        self.last_error=str(reason)
        if terminal:self.gate.fail(self.last_error)
        raise RuntimeBlocked(self.last_error)

    def _window(self):
        try:w=self.foreground_reader();validate_window(w);return w
        except Exception as exc:self._block("game_foreground_unverified",terminal=self.pending is not None)

    def _status(self,*,allow_balance_change=False,allow_transient=False):
        from jump_runtime_adapter import TransientSnapshot
        try:s=self.status_reader()
        except TransientSnapshot:
            if allow_transient:raise
            self._block("status_unavailable",terminal=self.pending is not None)
        except Exception:self._block("status_unavailable",terminal=self.pending is not None)
        if not isinstance(s,dict):self._block("status_invalid",terminal=True)
        flags=s.get("Flags");dest=s.get("Destination");balance=s.get("Balance")
        if (type(flags) is not int or not flags&DOCKED or not flags&MAIN or flags&UNSAFE
                or s.get("GuiFocus")!=0 or not isinstance(dest,dict)
                or dest.get("System")!=self.address or normalized(dest.get("Name",""))!=normalized(self.station.name)
                or type(balance) is not int or balance<0):self._block("docked_station_or_cockpit_unverified",terminal=True)
        if not allow_balance_change and balance!=self.gate.balance:self._block("unexpected_balance_change",terminal=True)
        return s

    @staticmethod
    def _signature(s):
        d=s["Destination"]
        return (s["Flags"],s.get("Flags2"),s["GuiFocus"],s["Balance"],d["System"],d.get("Body"),d["Name"])

    def _sync(self,*,require_complete=True):
        self._window()
        try:b=self.journal_reader(self.cursor)
        except Exception:self._block("journal_unavailable_or_invalid",terminal=True)
        if not isinstance(b,Batch) or b.capped:self._block("journal_batch_invalid_or_capped",terminal=True)
        if b.cursor.file!=self.cursor.file:self._block("journal_rotated",terminal=True)
        if (b.cursor.sequence!=self.cursor.sequence+len(b.records) or b.cursor.offset<self.cursor.offset
                or (not b.records and b.cursor!=self.cursor)):
            self._block("journal_batch_discontinuous",terminal=True)
        prev_offset=self.cursor.offset
        for i,r in enumerate(b.records,1):
            if (not isinstance(r,Record) or r.file!=self.cursor.file or r.sequence!=self.cursor.sequence+i
                    or r.offset<prev_offset or r.offset>=b.cursor.offset):self._block("journal_record_discontinuous",terminal=True)
            prev_offset=r.offset+1
            self.gate.event(GateCursor(r.file,r.sequence),r.data,self.clock(),foreground=True)
            if self.gate.phase==Phase.FAILED:self._block(self.gate.reason,terminal=True)
        self.cursor=b.cursor
        if b.pending_line and require_complete:self._block("journal_line_pending")
        return not b.pending_line

    def _expected(self):
        if self.uncertain or self.pending is not None or self.gate.phase!=Phase.READY:
            self._block("service_not_ready")
        return ORDER[self.gate.index]

    def preview(self):
        """Read-only evidence; never creates a purchase/action token."""
        action=self._expected();self._sync();w0=self._window();s0=self._status()
        try:frame,t,w=self.capture()
        except Exception:self._block("game_capture_failed")
        if w!=w0:self._block("game_window_changed")
        try:validate_window(w)
        except Exception:self._block("game_capture_unverified")
        if not isinstance(frame,np.ndarray) or frame.shape[:2]!=(1600,2560) or frame.ndim!=3 or frame.shape[2] not in (3,4):self._block("uncalibrated_layout")
        bgr=cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR) if frame.shape[2]==4 else frame
        dig=frame_digest(bgr)
        try:rec=self.recognizer(bgr,self.ocr)
        except Exception:self._block("service_recognition_failed")
        if not isinstance(rec,dict):self._block("service_recognition_invalid")
        label,tile=VERIFIED_LABELS[action]
        if rec.get("verified") is True and rec.get("action")==action and rec.get("highlight")==tile and type(rec.get("cost")) is int and rec["cost"]>0:
            q=rec.get("quote_candidate")
            if not isinstance(q,dict) or normalized(q.get("label",""))!=normalized(label) or q.get("cost")!=rec["cost"]:
                self._block("quote_not_exact")
            cost=rec["cost"];full=False;actual_label=q["label"]
        elif self.full_detector is not None:
            # A positive/conflicting payable quote must never be overridden by
            # a caller full detector; require a genuinely disabled-looking frame.
            q=rec.get("quote_candidate")
            if rec.get("verified") is True or (isinstance(q,dict) and type(q.get("cost")) is int and q["cost"]>0):self._block("conflicting_payable_quote")
            # This callback is caller-owned visual verification, calibrated to
            # exact disabled state; never derive full from absent highlight.
            proof=self.full_detector(bgr,action)
            if (not isinstance(proof,FullProof) or proof.action!=action or proof.tile!=tile
                    or proof.frame_sha256!=dig or proof.selected_verified is not True
                    or not already_full(action,proof.label,disabled_visual_verified=proof.disabled_visual_verified,hull_pct=proof.hull_pct)):
                self._block("service_quote_or_disabled_state_unverified")
            # already_full above has verified the exact allowed label; repair has
            # two actual locale/UI variants, both with hull=100 and disabled proof.
            cost=0;full=True;actual_label=proof.label.text;label=actual_label
        else:self._block("service_quote_or_disabled_state_unverified")
        if self.gate.total+cost>self.gate.budget or cost>self.gate.balance:self._block("service_budget_exceeded")
        self._sync();s1=self._status();w1=self._window();now=self.clock()
        if w1!=w or self._signature(s0)!=self._signature(s1) or not math.isfinite(t) or not 0<=now-t<=self.max_age:self._block("stale_or_changed_evidence")
        ev=ServiceEvidence(self.station.system,self.station.name,self.station.market_id,True,True,True,action,actual_label,label,True,True,not full,cost,True,s1["Balance"],t,full)
        return Preview(action,cost,full,t,dig,self.cursor,s1["Balance"],w,ev)

    def checkpoint(self):
        """Serializable evidence, caller persists durably; not a replay token."""
        return {"docked_identity":self.docked_identity,"cursor":asdict(self.cursor),"station":asdict(self.station),"system_address":self.address,
                "phase":self.gate.phase.value,"pending":copy.deepcopy(self.pending),"uncertain":self.uncertain,
                "balance":self.gate.balance,"initial_balance":self.gate.initial_balance,"budget":self.gate.budget,
                "quoted_total":self.gate.total,"actual_total":self.gate.actual_total,"results":copy.deepcopy(self.gate.results)}

    def execute_one(self,approved_preview:Preview,*,approved=False,send_select=None,persist_checkpoint=None):
        """Caller explicitly authorizes one action. Fresh recapture and matching
        quote required. Persist pending checkpoint before callback; callback
        accepts no arguments and must send exactly one already-selected action.
        No callback by default, no arbitrary keys, no automatic retry.
        """
        if approved is not True or not callable(persist_checkpoint):self._block("explicit_approval_and_checkpoint_required")
        if self.busy or not isinstance(approved_preview,Preview):self._block("invalid_or_reentrant_request")
        if not approved_preview.already_full and not callable(send_select):self._block("caller_select_callback_required")
        # Never reuse stale/different preview, even if a later quote happens to match.
        if not 0<=self.clock()-approved_preview.captured_at<=self.max_age:self._block("approved_preview_expired")
        self.busy=True
        try:
            fresh=self.preview()
            if (fresh.action,fresh.cost,fresh.already_full,fresh.balance,fresh.cursor,fresh.window)!=(approved_preview.action,approved_preview.cost,approved_preview.already_full,approved_preview.balance,approved_preview.cursor,approved_preview.window):
                self._block("approved_quote_or_context_changed")
            # Recheck tail/window/status immediately before gate; any pending record blocks.
            self._sync();s=self._status();w=self._window()
            if self.cursor!=fresh.cursor or w!=fresh.window or s["Balance"]!=fresh.balance or not 0<=self.clock()-fresh.captured_at<=self.max_age:self._block("evidence_changed_before_dispatch")
            if fresh.already_full:
                token=self.gate.begin(fresh.evidence,gate_cursor(self.cursor),self.clock())
                if token or self.gate.phase==Phase.FAILED:self._block(self.gate.reason or "invalid_noop",terminal=True)
                try:persist_checkpoint(self.checkpoint())
                except Exception:self._block("checkpoint_write_failed",terminal=True)
                return {"sent":False,"already_full":True,"action":fresh.action}
            if not self.gate.begin(fresh.evidence,gate_cursor(self.cursor),self.clock()):self._block(self.gate.reason,terminal=True)
            self.pending={"action":fresh.action,"cost":fresh.cost,"frame_sha256":fresh.frame_sha256,"cursor":asdict(fresh.cursor),"state":"pending_dispatch"}
            try:persist_checkpoint(self.checkpoint())
            except Exception:self.pending["state"]="checkpoint_failed_no_input";self._block("checkpoint_write_failed",terminal=True)
            # Don't dispatch after a slow checkpoint or changed foreground/tail.
            self._sync();s=self._status();w=self._window()
            if self.cursor!=fresh.cursor or w!=fresh.window or s["Balance"]!=fresh.balance or not 0<=self.clock()-fresh.captured_at<=self.max_age:
                self.pending["state"]="evidence_changed_no_input";self._block("evidence_changed_after_checkpoint",terminal=True)
            try:send_select()
            except Exception:
                self.uncertain=True;self.pending["state"]="uncertain";self.gate.fail("select_callback_failed_uncertain")
                try:persist_checkpoint(self.checkpoint())
                except Exception:pass
                self._block("select_callback_failed_uncertain",terminal=True)
            self.pending["state"]="submitted";return {"sent":True,"already_full":False,"action":fresh.action,"cost":fresh.cost}
        finally:self.busy=False

    def poll(self,*,persist_checkpoint=None):
        """Read-only journal/balance reconciliation. Never sends/retries input.
        Once submitted, timeout, lost focus or persistence failure leaves an
        explicit uncertain checkpoint and blocks all future actions.
        """
        if self.uncertain:return self.checkpoint()
        if self.pending is None:return self.checkpoint()
        try:
            from jump_runtime_adapter import TransientSnapshot
            self._sync(require_complete=False)
            try:s=self._status(allow_balance_change=True,allow_transient=True)
            except TransientSnapshot:
                # A pending action is already issued. Observe again only;
                # no additional input and no deadline extension.
                self._window()
                if not self.gate._time(self.clock()):self._block(self.gate.reason,terminal=True)
                self.last_error="transient_snapshot_waiting"
                return self.checkpoint()
            self._window()
            done=self.gate.balance_observed(s["Balance"],self.clock(),docked=True,foreground=True)
            if self.gate.phase==Phase.FAILED:self._block(self.gate.reason,terminal=True)
            if done:
                old=self.pending;self.pending=None
                try:
                    if not callable(persist_checkpoint):raise RuntimeError("checkpoint required")
                    persist_checkpoint(self.checkpoint())
                except Exception:
                    self.pending=old;self.uncertain=True;self.gate.fail("completion_checkpoint_failed");self._block("completion_checkpoint_failed",terminal=True)
            return self.checkpoint()
        except RuntimeBlocked:
            self.uncertain=True
            if self.pending is not None:self.pending["state"]="uncertain"
            if callable(persist_checkpoint):
                try:persist_checkpoint(self.checkpoint())
                except Exception:pass
            return self.checkpoint()


# Read-only standalone entry point and explicit checkpoint discovery.
def discover_docked_checkpoint(directory,station,system_address,*,now_utc=None,max_age_seconds=1800,max_records=5000):
    """Discover a fresh, actual Docked event in the latest journal session.
    A Location{Docked:true} on launch is NOT a Docked checkpoint; past-session
    records and already-completed services cannot be replayed automatically.
    Existing caller-owned durable session can continue only from its original
    anchored cursor; supervised recovery must separately verify full/disabled
    state and user approval, never fabricate a Docked record.
    """
    from trade_snapshot_adapter import initial_cursor,anchor,timestamp
    if type(system_address) is not int or system_address<=0 or not 0<max_age_seconds<=3600:
        raise RuntimeBlocked("invalid_checkpoint_bounds")
    now_utc=time.time() if now_utc is None else now_utc
    start=initial_cursor(directory,latest_only=True)
    batch=read_events(directory,start,max_records=max_records)
    if batch.pending_line or batch.capped or batch.cursor.file!=start.file:raise RuntimeBlocked("journal_not_complete_single_session")
    candidate=None;location_only=False
    for i,r in enumerate(batch.records):
        d=r.data;kind=d.get("event")
        if kind in ("LoadGame","Commander","Shutdown","Undocked","SupercruiseEntry","FSDJump","Died"):
            candidate=None;location_only=False
        elif kind=="Location":
            same=(d.get("Docked") is True and d.get("SystemAddress")==system_address
                  and normalized(d.get("StarSystem",""))==normalized(station.system)
                  and normalized(d.get("StationName",""))==normalized(station.name)
                  and d.get("MarketID")==station.market_id)
            if not same:candidate=None
            location_only=same and candidate is None
        elif kind=="Docked":
            candidate=(i,r);location_only=False
    if candidate is None:
        raise RuntimeBlocked("location_docked_only_supervised_recovery_required" if location_only else "fresh_docked_checkpoint_missing")
    i,record=candidate;d=record.data
    if not 0<=now_utc-timestamp(d.get("timestamp"))<=max_age_seconds:raise RuntimeBlocked("docked_checkpoint_stale")
    # The next record's byte start is precisely the end of the Docked line.
    end=batch.records[i+1].offset if i+1<len(batch.records) else batch.cursor.offset
    with (Path(directory)/record.file).open("rb") as f:cursor=Cursor(record.file,end,record.sequence,anchor(f,end))
    if not dock_record_matches(station,system_address,record,cursor):raise RuntimeBlocked("invalid_docked_checkpoint")
    try:ServiceGate.after_docked(station,system_address,d,gate_cursor(cursor),100_000,budget=100_000)
    except ValueError as exc:raise RuntimeBlocked("exact_docked_checkpoint_unverified") from exc
    for r in batch.records[i+1:]:
        k=r.data.get("event")
        if ("Cost" in r.data or k in ("MarketBuy","MarketSell","BuyAmmo","RepairAll","RefuelAll","RestockVehicle","BuyDrones","ModuleBuy","ShipyardBuy","Loadout","ShipyardSwap")):
            raise RuntimeBlocked("post_dock_transaction_requires_saved_checkpoint_or_supervised_recovery")
    return record,cursor


def main(argv=None):
    """Only a read-only preview CLI. No execute/select command exists here.
    Explicit --live demands caller permission to capture current game client.
    Example (from project, game already foreground and freshly docked):
      python -B station_service_runtime.py preview --live --journal-dir <dir> --system <name> --address <id> --station <name> --market <id>
    Offline fixture mode does not imply live verification:
      python -B station_service_runtime.py preview --fixture <png>
    Integrated caller obtains Preview, persists its durable pending checkpoint
    via execute_one(..., approved=True, send_select=one_select, persist_checkpoint=writer),
    then polls for event/balance. No resume of a pending/uncertain action.
    """
    import argparse,json,sys
    p=argparse.ArgumentParser(description="Read-only Elite Dangerous ship-service preview (never sends input)")
    p.add_argument("command",choices=("preview",))
    g=p.add_mutually_exclusive_group(required=True);g.add_argument("--live",action="store_true");g.add_argument("--fixture",type=Path)
    p.add_argument("--journal-dir",type=Path);p.add_argument("--system");p.add_argument("--address",type=int);p.add_argument("--station");p.add_argument("--market",type=int)
    p.add_argument("--max-dock-age",type=int,default=1800);p.add_argument("--budget",type=int,default=100000)
    a=p.parse_args(argv)
    try:
        if a.fixture is not None:
            from nav_fixture_recognition import standalone_ocr
            frame=cv2.imread(str(a.fixture));ocr=standalone_ocr()
            print(json.dumps({"diagnostic_only":True,"live_verified":False,"recognition":identify(frame,ocr)},ensure_ascii=True));return 0
        if not (a.journal_dir and a.system and a.station and a.address and a.market and 0<=a.budget<=100000):p.error("--live requires exact journal-dir/system/address/station/market and budget <=100000")
        if a.address<=0 or a.market<=0:p.error("positive system address and MarketID required")
        target=Station(a.system,a.station,a.market)
        record,cursor=discover_docked_checkpoint(a.journal_dir,target,a.address,max_age_seconds=a.max_dock_age)
        sources=local_sources(a.journal_dir);s=sources["status_reader"]();bal=s.get("Balance")
        if type(bal) is not int or bal<0:raise RuntimeBlocked("balance_unverified")
        from nav_fixture_recognition import standalone_ocr
        runtime=ServiceRuntime(target,a.address,record,cursor,bal,budget=a.budget,ocr=standalone_ocr(),**sources)
        preview=runtime.preview();print(json.dumps({"read_only":True,"preview":asdict(preview)},ensure_ascii=True));return 0
    except (RuntimeBlocked,ValueError,OSError) as exc:
        print(json.dumps({"read_only":True,"blocked":str(exc)},ensure_ascii=True),file=sys.stderr);return 1

if __name__=="__main__":raise SystemExit(main())
