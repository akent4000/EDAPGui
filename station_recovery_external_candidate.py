"""Offline external adapter for terminal StationTask alignment recovery (game only).

No game access/input, mailbox, threads, or production wiring. Future local owner
must supply real structured release receipts and independent read-only evidence.
"""
from dataclasses import dataclass,asdict
import hashlib,json,math
from station_task_orchestrator import StationTask,Phase,Token
from station_align_evidence import StationProof
from station_reentry_recommendation import Identity,Stop,Observation,TRANSIENT,finite
from station_recovery_budget_candidate import RecoveryBudget,RecoveryDecision
from trade_snapshot_adapter import Batch,Cursor,timestamp,Rejected
from game_hud_diagnostic import Window,validate_window,CaptureError

def sha(raw):return hashlib.sha256(raw).hexdigest()
def canonical_digest(value):
    return sha(json.dumps(asdict(value),sort_keys=True,separators=(",",":")).encode())
def require(ok,reason):
    if not ok:raise Rejected(reason)

@dataclass(frozen=True)
class ReleaseProof:
    stop:Stop
    original_token:Token
    process_id:int
    held_keys:tuple
    watchdog_alive:bool
    other_assists:bool
    pending_dispatch:bool
    receipt_verified:bool # structured local owner's receipt, not log inference

@dataclass(frozen=True)
class StableStatus:
    raw:bytes
    before:tuple # (inode,size,mtime_ns), same open handle before/after plus path
    after:tuple
    path_now:tuple
    read_mono:float

@dataclass(frozen=True)
class VisualProof:
    frame_sha:str
    captured_mono:float
    window:Window
    layout_id:str
    speed_km_s:float
    zero_throttle_verified:bool
    warning:str
    compass_confidence:float
    visual_context_verified:bool

@dataclass(frozen=True)
class Sample:
    status:StableStatus
    journal:Batch
    journal_after:Cursor
    proof:StationProof
    before_window:Window
    after_window:Window
    frame_pixels:bytes
    visual:VisualProof
    owner_idle:bool
    other_assists:bool
    pending_dispatch:bool
    observed_mono:float
    observed_wall:float

def _journal(p,b,after,scope,token):
    require(type(p) is StationProof,"ordinary current-visit proof required; historical fallback not integrated")
    require(p.identity==(scope.system_address,scope.body,scope.name)
            and canonical_digest(p)==scope.proof_digest,"exact current station journal proof changed")
    require(isinstance(b,Batch) and not b.pending_line and not b.capped
            and b.cursor==after and b.records and b.records[-1].sequence==b.cursor.sequence
            and b.records[-1].file==b.cursor.file and b.records[-1].offset<b.cursor.offset,
            "complete identical journal cursor required before and after read")
    require(b.cursor.file==token.cursor.generation and b.cursor.sequence>=token.cursor.sequence,
            "journal generation/cursor changed before re-preflight")
    rs=b.records
    require(all(r.file==b.cursor.file for r in rs) and len({r.identity for r in rs})==len(rs)
            and all(y.sequence==x.sequence+1 and y.offset>x.offset and y.time>=x.time for x,y in zip(rs,rs[1:])),
            "journal continuity missing")
    names=[r.data.get("event") for r in rs]
    sessions=[r for r in rs if r.data.get("event") in ("LoadGame","Shutdown","Died","Resurrect")]
    require(sessions and sessions[-1].data.get("event")=="LoadGame" and sessions[-1].time==p.session_time,
            "current game session changed")
    session=sessions[-1]
    arrival=[r for r in rs if r.sequence>session.sequence and r.data.get("event") in ("Location","FSDJump","CarrierJump")]
    require(arrival and arrival[-1].time==p.location_time
            and arrival[-1].data.get("SystemAddress")==scope.system_address
            and arrival[-1].data.get("StarSystem")==p.system.name
            and not any(arrival[-1].data.get(x,False) for x in ("Taxi","Multicrew","OnFoot")),
            "current exact own-ship system/visit changed")
    ship=[r for r in rs if r.sequence>session.sequence and r.data.get("event") in ("Loadout","ShipyardSwap","ShipyardBuy","ShipyardNew")]
    require(ship and ship[-1].data.get("event")=="Loadout" and ship[-1].data.get("ShipID")==scope.ship_id
            and ship[-1].data.get("Ship")=="type9","exact Type9 ship proof missing")
    records=[r for r in rs if r.identity==p.journal_event]
    require(len(records)==1 and records[0].time==p.journal_time and p.journal_time>=p.location_time,
            "original signal receipt not in current journal")
    signal=records[0].data
    require(signal.get("event")=="FSSSignalDiscovered" and signal.get("IsStation") is True
            and signal.get("SignalName")==scope.name and signal.get("SystemAddress")==scope.system_address
            and signal.get("SignalType")==p.signal_type and
            ("BodyID" not in signal or signal["BodyID"]==scope.body),"exact station signal mismatch")
    # New local journal events may only be explicitly nontransitioning during
    # recovery. Unknown transitions fail closed; this is intentionally narrow.
    harmless={"Music","ReceiveText","Scanned","Scan","FSSSignalDiscovered"}
    require(all(r.data.get("event") in harmless for r in rs if r.sequence>token.cursor.sequence),
            "unreviewed post-alignment journal transition")

def _obs(sample,release,scope):
    require(isinstance(sample,Sample),"independent observation missing")
    require(sample.owner_idle is True and sample.other_assists is False and sample.pending_dispatch is False,
            "local owner/other assist/dispatch not idle")
    w=sample.before_window
    require(isinstance(w,Window) and sample.after_window==w and sample.visual.window==w,
            "window changed around cockpit capture")
    validate_window(w)
    require(w.hwnd==scope.hwnd and w.pid==release.process_id,"original game process/window changed")
    _journal(sample.proof,sample.journal,sample.journal_after,scope,release.original_token)
    status=sample.status
    require(isinstance(status,StableStatus) and type(status.raw) is bytes and 0<len(status.raw)<=1048576
            and type(status.before) is tuple and len(status.before)==3
            and status.before==status.after==status.path_now and all(type(x) is int and x>=0 for x in status.before)
            and status.before[1]==len(status.raw),"torn or replaced Status read")
    try:raw=json.loads(status.raw.decode("utf-8-sig"))
    except (UnicodeError,json.JSONDecodeError) as exc:raise Rejected("incomplete Status bytes") from exc
    require(type(raw) is dict and raw.get("event")=="Status","invalid Status event")
    dst=raw.get("Destination")
    require(type(dst) is dict and (dst.get("System"),dst.get("Body"),dst.get("Name"))==
            (scope.system_address,scope.body,scope.name),"exact current destination changed")
    vis=sample.visual
    require(isinstance(vis,VisualProof) and type(sample.frame_pixels) is bytes
            and 0<len(sample.frame_pixels)<=67_108_864 and sha(sample.frame_pixels)==vis.frame_sha
            and vis.layout_id==scope.layout_id,"actual frame digest/layout mismatch")
    return Observation(scope,True,True,raw.get("Flags"),raw.get("Flags2"),raw.get("GuiFocus"),
                       sha(status.raw),status.before[2],timestamp(raw.get("timestamp")),status.read_mono,
                       vis.frame_sha,vis.captured_mono,sample.observed_mono,sample.observed_wall,
                       vis.zero_throttle_verified,vis.speed_km_s,vis.warning,vis.compass_confidence,
                       vis.visual_context_verified)

class ExternalRecovery:
    """Integrates existing terminal pure StationTask with one external budget.

    The original StationTask (including pending token) stays UNCERTAIN forever.
    A proposal may only be handed to another independent read-only preflight;
    there is no action authorization or new StationTask creation here.
    """
    def __init__(self,task,release,*,automation_authorized):
        require(isinstance(task,StationTask) and task.phase==Phase.UNCERTAIN
                and isinstance(release,ReleaseProof) and task.pending==release.original_token
                and task.pending is not None and task.pending.action=="align_station_test_only",
                "terminal local-station alignment token required")
        p=release.stop.original;t=task.target
        require((t.system.address,task.body,t.station)==(p.system_address,p.body,p.name)
                and p.ship_id==6,"original task scope mismatch")
        require(release.receipt_verified is True and release.held_keys==()
                and release.watchdog_alive is False and release.other_assists is False
                and release.pending_dispatch is False and type(release.process_id) is int and release.process_id>0
                and release.stop.keys_released is True and release.stop.watchdog_joined is True
                and release.stop.helper_idle is True and release.stop.no_fsd is True,
                "structured local release/idle proof not available")
        self.task=task;self.release=release;self.used=False
        self.budget=RecoveryBudget(initial_run_id=release.stop.run_id,identity=p,
                                   automation_authorized=automation_authorized)

    def evaluate(self,samples,*,now_mono,next_run_id):
        if self.used:return RecoveryDecision("terminal_hold","proposal consumed or recovery closed",0)
        if self.task.phase!=Phase.UNCERTAIN or self.task.pending!=self.release.original_token:
            self.used=True;return RecoveryDecision("terminal_hold","original task token changed",0)
        try:
            require(type(samples) in (tuple,list) and len(samples)<=2,"bounded observation count")
            obs=tuple(_obs(s,self.release,self.release.stop.original) for s in samples)
        except (Rejected,CaptureError,ValueError,TypeError,AttributeError,KeyError) as exc:
            # Torn raw read permits another read-only observation, never motion.
            if str(exc) in ("torn or replaced Status read","incomplete Status bytes"):
                if not finite(now_mono) or not 0<=now_mono-self.release.stop.idle_mono<=self.budget.MAX_POST_IDLE:
                    self.used=True;return RecoveryDecision("terminal_hold","post-idle observation expired",0)
                return RecoveryDecision("observe_only",str(exc),0)
            self.used=True;return RecoveryDecision("terminal_hold",str(exc),0)
        d=self.budget.consider(self.release.stop,obs,now_mono=now_mono,next_run_id=next_run_id)
        if d.state in ("new_preflight_candidate","terminal_hold","observe_native_sca_only"):
            self.used=True
        return d
