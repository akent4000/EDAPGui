"""Pure, bounded Elite Dangerous station approach sequence.
No IO, keyboard, screen capture, control commands, or throttle suggestions.
Only a separately verified native Supercruise Assist is observed; no fallback
steering. The sole action token is the existing exact docking gate's token.
Feed all fresh journal records in order before each HUD/Status observation.
"""
from dataclasses import dataclass
from enum import Enum
import math
from docking_validation_lab import Station, State as DockState, normalized
from docking_evidence_adapter import Cursor, DockingAdapter, LocaleEvidence, PanelObservation

MAIN_SHIP=1 << 24
SC=1 << 4
SCA=1 << 21  # Status Flags2, EDAP_data.Flags2SupercruiseAssistActive
GLIDE=1 << 12
UNSAFE=(1<<0)|(1<<1)|(1<<17)|(1<<22)|(1<<23)|(1<<30)


class Phase(str,Enum):
    READY="ready"
    WAIT_SCA="wait_sca"
    WAIT_DROP="wait_drop"
    WAIT_EXIT="wait_exit"
    WAIT_NORMAL="wait_normal"
    WAIT_DOCK_EVIDENCE="wait_dock_evidence"
    DOCKING="docking"
    COMPLETE="complete"
    FAILED="failed"


@dataclass(frozen=True)
class ApproachTarget:
    system: str
    address: int
    station: str
    market_id: int | None = None


@dataclass(frozen=True)
class FlightObservation:
    status: dict
    ship: dict
    captured_at: float  # successful local status read, not Status.json timestamp
    foreground: bool


class StationApproach:
    def __init__(self,target: ApproachTarget,locale: LocaleEvidence,*,sca_seconds=30,
                 approach_seconds=900,drop_seconds=15,normal_seconds=15,dock_evidence_seconds=120,
                 max_age=2):
        if not target.system or type(target.address) is not int or target.address<=0 or not target.station:
            raise ValueError("exact target required")
        if target.market_id is not None and (type(target.market_id) is not int or target.market_id<=0):
            raise ValueError("invalid MarketID")
        limits=(sca_seconds,approach_seconds,drop_seconds,normal_seconds,dock_evidence_seconds,max_age)
        if any(type(x) not in (int,float) or not math.isfinite(x) or x<=0 for x in limits):
            raise ValueError("invalid time limit")
        self.target=target; self.locale=locale; self.phase=Phase.READY; self.reason=""
        self.cursor=None; self.last_now=None; self.deadline=None; self.drop_market_id=None
        self.sca_seconds=sca_seconds; self.approach_seconds=approach_seconds
        self.drop_seconds=drop_seconds; self.normal_seconds=normal_seconds
        self.dock_evidence_seconds=dock_evidence_seconds; self.max_age=max_age
        self.dock=None; self.sc_lost_at=None

    def fail(self,reason):
        if self.phase not in (Phase.COMPLETE,Phase.FAILED):
            self.phase,self.reason=Phase.FAILED,reason
        return False

    def _time(self,now):
        if not math.isfinite(now) or (self.last_now is not None and now<self.last_now):
            return self.fail("invalid_monotonic_clock")
        self.last_now=now
        if self.deadline is not None and now>=self.deadline and self.phase not in (Phase.COMPLETE,Phase.FAILED,Phase.DOCKING):
            return self.fail(self.phase.value+"_timeout")
        return self.phase not in (Phase.FAILED,Phase.COMPLETE)

    def _fresh(self,obs,now):
        return math.isfinite(obs.captured_at) and 0<=now-obs.captured_at<=self.max_age

    def _target_matches(self,obs):
        s=obs.status; j=obs.ship
        return (normalized(j.get("cur_star_system",""))==normalized(self.target.system)
                and s.get("Destination_System")==self.target.address
                and normalized(s.get("Destination_Name",""))==normalized(self.target.station))

    def _valid(self,obs,now):
        if not obs.foreground: return self.fail("foreground_lost")
        if not self._fresh(obs,now): return self.fail("stale_status")
        f=obs.status.get("Flags"); f2=obs.status.get("Flags2")
        if type(f) is not int or not f&MAIN_SHIP or f&UNSAFE: return self.fail("unsafe_flight_flags")
        if type(f2) is not int or f2&GLIDE: return self.fail("unsupported_status_flags2")
        if not self._target_matches(obs): return self.fail("wrong_selected_target")
        return True

    def begin(self,obs:FlightObservation,tail:Cursor,now:float):
        """Start observation only; never returns a game input action."""
        if self.phase!=Phase.READY: return False
        if not self._time(now) or not self._valid(obs,now): return False
        if not tail.generation or type(tail.sequence) is not int or tail.sequence<0:
            return self.fail("invalid_cursor")
        if not obs.status["Flags"]&SC or obs.ship.get("status")!="in_supercruise":
            return self.fail("not_in_supercruise")
        if obs.status.get("GuiFocus")!=0: return self.fail("cockpit_required")
        if obs.ship.get("has_supercruise_assist") is not True: return self.fail("native_sca_not_installed")
        self.cursor=tail
        if obs.status["Flags2"]&SCA:
            self.phase,self.deadline=Phase.WAIT_DROP,now+self.approach_seconds
        else:
            self.phase,self.deadline=Phase.WAIT_SCA,now+self.sca_seconds
        return True

    def observe(self,obs:FlightObservation,now:float):
        if not self._time(now): return
        if self.phase==Phase.DOCKING:
            self.dock.tick(now,obs.foreground); self._sync_dock(); return
        if self.phase==Phase.READY: return
        if not self._valid(obs,now): return
        flags=obs.status["Flags"]; f2=obs.status["Flags2"]
        if self.phase in (Phase.WAIT_SCA,Phase.WAIT_DROP,Phase.WAIT_EXIT,Phase.WAIT_NORMAL) and obs.status.get("GuiFocus")!=0:
            self.fail("cockpit_focus_lost"); return
        if self.phase==Phase.WAIT_SCA:
            if not flags&SC: self.fail("left_supercruise_before_sca")
            elif f2&SCA:
                self.phase,self.deadline=Phase.WAIT_DROP,now+self.approach_seconds
        elif self.phase==Phase.WAIT_DROP:
            # Native assist flag/SC can disappear just before journal write.
            # Allow a short event-settle window; no action during this window.
            if not flags&SC or not f2&SCA:
                if self.sc_lost_at is None: self.sc_lost_at=now
                elif now-self.sc_lost_at>=self.drop_seconds: self.fail("sca_lost_without_drop")
            else: self.sc_lost_at=None
        elif self.phase==Phase.WAIT_NORMAL:
            if not flags&SC and obs.ship.get("status")=="in_space":
                if obs.ship.get("has_adv_dock_comp") is not True and obs.ship.get("has_std_dock_comp") is not True:
                    self.fail("native_docking_computer_not_confirmed"); return
                self.phase,self.deadline=Phase.WAIT_DOCK_EVIDENCE,now+self.dock_evidence_seconds
        elif self.phase==Phase.WAIT_DOCK_EVIDENCE and (flags&SC or obs.ship.get("status")!="in_space"):
            self.fail("normal_space_lost")

    def _sync_dock(self):
        if self.dock.gate.state==DockState.COMPLETE:
            self.phase=Phase.COMPLETE
        elif self.dock.gate.state==DockState.FAILED:
            self.fail(self.dock.gate.reason)

    def event(self,cursor:Cursor,data:dict,now:float,foreground=True):
        if not self._time(now) or self.phase==Phase.READY: return
        if not foreground: self.fail("foreground_lost"); return
        if cursor.generation!=self.cursor.generation: self.fail("journal_rotated"); return
        if type(cursor.sequence) is not int or cursor.sequence<0: self.fail("invalid_cursor"); return
        if cursor.sequence<=self.cursor.sequence: return
        if cursor.sequence!=self.cursor.sequence+1: self.fail("journal_sequence_gap"); return
        if not isinstance(data,dict) or not isinstance(data.get("event"),str): self.fail("invalid_journal_event"); return
        self.cursor=cursor
        if self.phase==Phase.DOCKING:
            self.dock.accept_event(cursor,data,now,foreground); self._sync_dock(); return
        kind=data["event"]
        if kind in ("Died","Shutdown","Interdicted","Interdiction","FSDJump","SupercruiseEntry","Undocked"):
            self.fail("unexpected_"+kind); return
        if kind=="SupercruiseDestinationDrop":
            if self.phase!=Phase.WAIT_DROP: self.fail("unexpected_destination_drop"); return
            mid=data.get("MarketID")
            if (normalized(data.get("Type",""))!=normalized(self.target.station) or type(mid) is not int or mid<=0
                    or data.get("Threat",0)!=0 or (self.target.market_id is not None and mid!=self.target.market_id)):
                self.fail("wrong_destination_drop"); return
            self.drop_market_id=mid; self.phase,self.deadline=Phase.WAIT_EXIT,now+self.drop_seconds
        elif kind=="SupercruiseExit":
            if self.phase!=Phase.WAIT_EXIT: self.fail("exit_without_verified_drop"); return
            if (normalized(data.get("StarSystem",""))!=normalized(self.target.system)
                    or data.get("SystemAddress")!=self.target.address or data.get("BodyType")!="Station"
                    or normalized(data.get("Body",""))!=normalized(self.target.station)
                    or data.get("Taxi") is not False or data.get("Multicrew") is not False):
                self.fail("wrong_supercruise_exit"); return
            self.phase,self.deadline=Phase.WAIT_NORMAL,now+self.normal_seconds
        elif kind in ("DockingRequested","DockingGranted","DockingDenied","DockingCancelled","Docked"):
            self.fail("unexpected_"+kind)

    def begin_docking(self,flight:FlightObservation,panel:PanelObservation,tail:Cursor,now:float):
        """One final Select token only. All HUD/OCR checks are delegated to the
        docking adapter; no movement or menu-selection instructions are emitted.
        """
        if self.phase!=Phase.WAIT_DOCK_EVIDENCE: return False
        if not self._time(now) or not self._valid(flight,now): return False
        if tail!=self.cursor: return self.fail("unread_journal_before_docking")
        if self.drop_market_id is None: return self.fail("unverified_market_id")
        if flight.ship.get("has_adv_dock_comp") is not True and flight.ship.get("has_std_dock_comp") is not True:
            return self.fail("native_docking_computer_not_confirmed")
        station=Station(self.target.system,self.target.station,self.drop_market_id)
        self.dock=DockingAdapter(station,self.target.address,self.locale)
        if self.dock.begin(flight.status,flight.ship,panel,tail,now):
            self.phase=Phase.DOCKING; self.deadline=None; return True
        return self.fail(self.dock.gate.reason)
