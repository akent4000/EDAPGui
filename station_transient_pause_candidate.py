"""Offline-only local station transient-pause proposal, Elite Dangerous game.
A proposal is not an input permit; never reopen a closed key lease.
"""
from dataclasses import dataclass
from math import isfinite
import re
from EDAP_data import FlagsInMainShip,FlagsSupercruise,FlagsHasLatLong,FlagsAverageAltitude,Flags2FsdHyperdriveCharging,Flags2FsdScoActive,Flags2SupercruiseAssistActive
from jump_validation_lab import PRE_BLOCK,UNSAFE2
from trade_snapshot_adapter import Cursor

TRANSIENT={"Status.json incomplete during recent write","Status.json changed while reading"}

@dataclass(frozen=True)
class Scope:
    run_id:str
    hwnd:int
    pid:int
    ship_id:int
    target:tuple
    proof_digest:str
    layout_digest:str
    journal:Cursor

@dataclass(frozen=True)
class Owner:
    scope:Scope
    foreground:bool
    active:bool
    other_assists:bool
    cancel_requested:bool
    manual_takeover:bool

@dataclass(frozen=True)
class RawProof:
    scope:Scope
    read_id:str
    mtime_ns:int
    sha:str
    read_mono:float
    event_age:float
    mtime_age:float
    flags:int
    flags2:int
    gui_focus:int
    exact_stable_raw:bool
    journal_unchanged:bool

@dataclass(frozen=True)
class FrameProof:
    scope:Scope
    sha:str
    captured_mono:float
    recognized_mono:float
    visual_context_verified:bool
    full_target_captured:bool
    compass_confidence:float
    independent_current:bool
    target_occluded:bool=False

@dataclass(frozen=True)
class Release:
    old_lease_id:str
    detected_mono:float
    released_mono:float
    reason:str
    closed:bool
    tracked_keys_empty:bool
    watchdog_joined:bool
    watchdog_error:bool

@dataclass(frozen=True)
class Decision:
    state:str
    reason:str
    new_lease_id:str|None=None
    expires_mono:float|None=None
    authorizes_input:bool=False

def finite(v):return type(v) in (int,float) and isfinite(v)
def fresh(v,limit):return finite(v) and 0<=v<=limit
def digest(v):return type(v) is str and re.fullmatch(r"[a-f0-9]{64}",v) is not None

class Pause:
    STATUS_BUDGET=.15
    FRAME_BUDGET=.25
    MAX_TOTAL=.40
    FRESH_PROPOSAL=.10

    def __init__(self,scope,old_status,old_frame,release,*,now):
        self.scope=scope;self.release=release;self.old_status=old_status;self.old_frame=old_frame
        self.first=None;self.frame=None;self.closed=False;self.last_now=now
        if not (isinstance(scope,Scope) and type(scope.run_id) is str and scope.run_id
            and all(type(i) is int and i>0 for i in (scope.hwnd,scope.pid,scope.ship_id))
            and type(scope.target) is tuple and len(scope.target)==3
            and all(type(i) is int and i>0 for i in scope.target[:2]) and type(scope.target[2]) is str and scope.target[2]
            and digest(scope.proof_digest) and digest(scope.layout_digest) and isinstance(scope.journal,Cursor)
            and isinstance(old_status,RawProof) and isinstance(old_frame,FrameProof)
            and old_status.scope==scope==old_frame.scope and digest(old_status.sha) and digest(old_frame.sha) and isinstance(release,Release)
            and release.reason in TRANSIENT and type(release.old_lease_id) is str and release.old_lease_id
            and release.closed is True and release.tracked_keys_empty is True and release.watchdog_joined is True
            and release.watchdog_error is False and fresh(release.released_mono-release.detected_mono,self.STATUS_BUDGET)
            and fresh(now-release.released_mono,self.STATUS_BUDGET)
            and finite(old_status.read_mono) and old_status.read_mono<=release.detected_mono
            and finite(old_frame.captured_mono) and old_frame.captured_mono<=release.detected_mono):
            raise ValueError("unverified old lease release / transient scope")
    def _terminal(self,reason,state="terminal_hold"):
        self.closed=True;return Decision(state,reason)
    def _time(self,owner,now):
        if self.closed:return self._terminal("pause closed")
        if not finite(now) or now<self.last_now or now-self.release.detected_mono>self.MAX_TOTAL:
            return self._terminal("monotonic pause deadline/clock invalid")
        self.last_now=now
        # Fast guard can ONLY revoke; never qualifies a status proof.
        if not isinstance(owner,Owner) or owner.scope!=self.scope or owner.foreground is not True or owner.active is not True or owner.other_assists is not False or owner.cancel_requested is not False or owner.manual_takeover is not False:
            return self._terminal("foreground/owner/target/cancel changed")
        return None
    def _raw(self,p,now):
        if not isinstance(p,RawProof) or p.scope!=self.scope:return "exact raw scope changed"
        if not (p.exact_stable_raw is True and p.journal_unchanged is True and
                type(p.read_id) is str and p.read_id and type(p.mtime_ns) is int and p.mtime_ns>=0 and digest(p.sha)
                and fresh(now-p.read_mono,.25) and fresh(p.event_age,2.) and fresh(p.mtime_age,.5)
                and p.event_age+now-p.read_mono<=2. and p.mtime_age+now-p.read_mono<=.5):
            return "raw Status freshness/stability/journal proof missing"
        if type(p.flags) is not int or type(p.flags2) is not int or min(p.flags,p.flags2)<0 or type(p.gui_focus) is not int or p.gui_focus!=0 or not p.flags&FlagsInMainShip or not p.flags&FlagsSupercruise or p.flags&(PRE_BLOCK|FlagsHasLatLong|FlagsAverageAltitude) or p.flags2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive):
            return "unsafe/raw cockpit mode changed"
        if p.flags2&Flags2SupercruiseAssistActive:return "native_sca"
        return ""
    def status(self,kind,reason,proof,*,owner,now):
        bad=self._time(owner,now)
        if bad:return bad
        if self.first is not None:return self._terminal("duplicate first status stage")
        if now-self.release.detected_mono>self.STATUS_BUDGET:return self._terminal("150ms status recheck exhausted")
        if kind=="transient" and reason in TRANSIENT:return Decision("observe_only","torn read; old lease remains closed")
        if kind not in ("align","native_sca_handoff"):return self._terminal(reason or "blocked status")
        fault=self._raw(proof,now)
        if fault=="native_sca":return self._terminal("fresh native SCA; observe only","observe_native_sca_only")
        if fault or kind!="align":return self._terminal(fault or "unverified native handoff")
        # A new raw file generation after invalidation, not a pre-pause cache.
        if (proof.read_mono<=self.release.released_mono or proof.mtime_ns<=self.old_status.mtime_ns
            or proof.read_id==self.old_status.read_id):
            return Decision("observe_only","fresh new Status generation required")
        self.first=proof
        return Decision("capture_new_frame","no motion; reacquire independent complete HUD")
    def visual(self,frame,*,owner,now):
        bad=self._time(owner,now)
        if bad:return bad
        if self.first is None or self.frame is not None:return self._terminal("fresh first Status must precede one visual proof")
        if (not isinstance(frame,FrameProof) or frame.scope!=self.scope or frame.independent_current is not True or frame.visual_context_verified is not True or frame.full_target_captured is not True or frame.target_occluded is not False
            or not digest(frame.sha) or frame.sha==self.old_frame.sha or not fresh(frame.compass_confidence,1.) or frame.compass_confidence<.55
            or not self.first.read_mono<frame.captured_mono<=frame.recognized_mono<=now
            or not fresh(now-frame.captured_mono,self.FRAME_BUDGET)):
            return self._terminal("fresh complete independent post-pause visual proof missing")
        self.frame=frame
        return Decision("recheck_status","no motion; independently re-read exact raw context")
    def finalize(self,kind,reason,proof,*,owner,now,new_lease_id,planner_reset):
        bad=self._time(owner,now)
        if bad:return bad
        if self.first is None or self.frame is None:return self._terminal("initial and visual evidence required")
        fault=self._raw(proof,now)
        if fault=="native_sca":return self._terminal("fresh native SCA; observe only","observe_native_sca_only")
        if fault or kind!="align":return self._terminal(fault or reason or "final status not align")
        if (proof.read_id in (self.old_status.read_id,self.first.read_id)
            or proof.read_mono<=self.frame.recognized_mono or proof.mtime_ns<self.first.mtime_ns
            or (proof.mtime_ns==self.first.mtime_ns and proof.sha!=self.first.sha)
            or not fresh(now-self.frame.captured_mono,self.FRAME_BUDGET)
            or type(new_lease_id) is not str or not new_lease_id or new_lease_id==self.release.old_lease_id
            or planner_reset is not True):
            return self._terminal("second raw read, new lease generation or planner reset not proven")
        expires=min(now+self.FRESH_PROPOSAL,self.release.detected_mono+self.MAX_TOTAL,self.frame.captured_mono+self.FRAME_BUDGET,proof.read_mono+.25)
        if expires<=now:return self._terminal("fresh proposal already expired")
        self.closed=True
        return Decision("fresh_preflight_candidate","new generation requires independent local preflight; old lease stays closed",new_lease_id,expires)
