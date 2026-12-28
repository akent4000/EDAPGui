"""Pure offline post-hyperspace star clearance gate for Elite Dangerous.

This prototype classifies *synthetic observations*, not pixels. It never
captures the game, emits keyboard input, or prescribes a maneuver. A report
of CLEAR means the evidence contract passed, not that live clearance works.
"""
from dataclasses import dataclass
from enum import Enum
import math
from typing import Optional


class Decision(str, Enum):
    WAIT = "wait_for_evidence"
    OBSTRUCTED = "obstruction_detected"
    CLEAR = "clearance_evidence_confirmed"
    STOP = "stop_and_inspect"


@dataclass(frozen=True)
class Jump:
    event_id: str
    time: float
    arrived_system: int
    next_target: int
    next_label: str


@dataclass(frozen=True)
class Status:
    time: float
    flags: int
    flags2: int
    gui_focus: int
    target_system: int
    target_body: int


@dataclass(frozen=True)
class View:
    frame_id: str
    time: float
    hud_visible: bool
    target_label: Optional[str]
    marker_confidence: float
    occluded: Optional[bool]
    occlusion_confidence: float
    star_overlap: Optional[bool]
    star_confidence: float
    bright_percent: float
    heat_percent: Optional[float]


@dataclass(frozen=True)
class Result:
    decision: Decision
    reason: str
    clear_frames: int = 0


# Bit definitions match local StatusParser.py. These are game-only flags.
DOCKED = 1
LANDED = 2
SUPERCRUISE = 16
FUEL_SCOOPING = 2048
FSD_MASS_LOCKED = 65536
FSD_CHARGING = 131072
FSD_COOLDOWN = 262144
LOW_FUEL = 524288
OVERHEATING = 1048576
IN_DANGER = 4194304
INTERDICTED = 8388608
IN_MAIN_SHIP = 16777216
FSD_JUMP = 1073741824
FSD2_CHARGING = 524288
FSD2_SCO = 1048576


def finite(value):
    return type(value) in (float,int) and math.isfinite(value)


def norm(label):
    return label.strip().casefold() if isinstance(label,str) else ""


class ClearanceGate:
    def __init__(self,jump,*,timeout=30,max_frames=60,status_age=3,view_age=.75,
                 stable_frames=3,min_gap=.08,max_gap=.8,min_confidence=.90,
                 bright_alert=5,heat_limit=85):
        if (not jump.event_id or not finite(jump.time) or not norm(jump.next_label)
                or jump.arrived_system<=0 or jump.next_target<=0
                or jump.arrived_system==jump.next_target):
            raise ValueError("invalid post-jump context")
        if (not all(finite(x) and x>0 for x in (timeout,status_age,view_age,min_gap,max_gap))
                or type(max_frames) is not int or type(stable_frames) is not int
                or not 1<=stable_frames<=max_frames<=500 or not min_gap<=max_gap
                or not 0<min_confidence<=1 or not 0<bright_alert<=100
                or not 0<heat_limit<=100):
            raise ValueError("invalid synthetic gate configuration")
        self.jump=jump
        self.timeout=timeout
        self.max_frames=max_frames
        self.status_age=status_age
        self.view_age=view_age
        self.stable_frames=stable_frames
        self.min_gap=min_gap
        self.max_gap=max_gap
        self.min_confidence=min_confidence
        self.bright_alert=bright_alert
        self.heat_limit=heat_limit
        self.count=0
        self.frames=set()
        self.streak=0
        self.last_frame=None
        self.stopped=False

    def _result(self,decision,reason,clear=False):
        if not clear:
            self.streak=0
        if decision==Decision.STOP:
            self.stopped=True
        return Result(decision,reason,self.streak)

    def evaluate(self,now,status,view,*,new_jump_event=None,heat_warning=False):
        """One pure decision. STOP is latched; CLEAR must be revalidated.

        Only the exact post-jump route target is allowed. Fresh, independent
        observations form a short streak. A duplicate cannot advance it.
        """
        if self.stopped:
            return self._result(Decision.STOP,"gate already stopped")
        if not finite(now) or now<self.jump.time or now-self.jump.time>self.timeout:
            return self._result(Decision.STOP,"post-jump observation deadline")
        if new_jump_event is not None and new_jump_event!=self.jump.event_id:
            return self._result(Decision.STOP,"another jump changed this clearance context")
        if heat_warning:
            return self._result(Decision.STOP,"journal heat warning/damage")
        if not isinstance(status,Status) or not finite(status.time) or not (
                self.jump.time<=status.time<=now and now-status.time<=self.status_age):
            return self._result(Decision.WAIT,"no fresh post-jump Status evidence")
        if (type(status.flags) is not int or status.flags<0 or type(status.flags2) is not int
                or status.flags2<0 or type(status.gui_focus) is not int):
            return self._result(Decision.STOP,"malformed game status")
        flags=status.flags
        if flags & (OVERHEATING|INTERDICTED|IN_DANGER|LOW_FUEL):
            return self._result(Decision.STOP,"game danger/interdiction/heat/fuel status")
        if status.target_system!=self.jump.next_target or status.target_body!=0:
            return self._result(Decision.WAIT,"selected target does not match next route system")
        if (not flags&SUPERCRUISE or not flags&IN_MAIN_SHIP or status.gui_focus!=0
                or flags&(DOCKED|LANDED|FSD_JUMP|FSD_CHARGING|FSD_COOLDOWN|FUEL_SCOOPING|FSD_MASS_LOCKED)
                or status.flags2&(FSD2_CHARGING|FSD2_SCO)):
            return self._result(Decision.WAIT,"post-jump flight/HUD state not ready")
        if not isinstance(view,View) or not view.frame_id or not finite(view.time) or not (
                self.jump.time<view.time<=now and now-view.time<=self.view_age):
            return self._result(Decision.WAIT,"missing fresh post-jump cockpit frame")
        if view.frame_id in self.frames or (self.last_frame is not None and view.time<=self.last_frame):
            return self._result(Decision.WAIT,"duplicate or reordered frame")
        if self.count>=self.max_frames:
            return self._result(Decision.STOP,"frame budget exhausted")
        self.count+=1
        self.frames.add(view.frame_id)
        gap=None if self.last_frame is None else view.time-self.last_frame
        self.last_frame=view.time
        if gap is not None and not self.min_gap<=gap<=self.max_gap:
            self.streak=0
        if not view.hud_visible:
            return self._result(Decision.WAIT,"HUD not recognized")
        if not all(finite(c) and 0<=c<=1 for c in (
                view.marker_confidence,view.occlusion_confidence,view.star_confidence)):
            return self._result(Decision.WAIT,"invalid image confidence")
        if not finite(view.bright_percent) or not 0<=view.bright_percent<=100:
            return self._result(Decision.WAIT,"invalid brightness evidence")
        if not finite(view.heat_percent) or not 0<=view.heat_percent<=1000:
            return self._result(Decision.WAIT,"HUD heat not recognized")
        if view.heat_percent>=self.heat_limit:
            return self._result(Decision.STOP,"HUD heat above synthetic limit")
        if view.occluded is True and view.occlusion_confidence>=self.min_confidence:
            return self._result(Decision.OBSTRUCTED,"recognized target obstruction")
        if view.star_overlap is True and view.star_confidence>=self.min_confidence:
            return self._result(Decision.OBSTRUCTED,"recognized star overlapping route view")
        if (norm(view.target_label)!=norm(self.jump.next_label) or
                view.marker_confidence<self.min_confidence or
                view.occluded is not False or view.occlusion_confidence<self.min_confidence or
                view.star_overlap is not False or view.star_confidence<self.min_confidence):
            return self._result(Decision.WAIT,"target identity or clearance not confidently recognized")
        # Whole-ROI brightness is not an obstacle detector. High brightness
        # can be other stars or glare, not geometric obstruction. Fail closed
        # until real gameplay fixtures establish a better recognition model.
        if view.bright_percent>self.bright_alert:
            return self._result(Decision.WAIT,"bright field/glare: insufficient clearance evidence")
        self.streak+=1
        if self.streak>=self.stable_frames:
            return self._result(Decision.CLEAR,"stable synthetic clearance evidence",clear=True)
        return self._result(Decision.WAIT,"gathering independent clear frames",clear=True)
