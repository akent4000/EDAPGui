"""Fail-closed docking controller. No OS, UI, or journal I/O.
The live adapter must supply independently verified fresh observations,
exact target identity and an exact CONTACTS action; no legacy fallback.
"""
from dataclasses import dataclass
import math
from docking_validation_lab import Station, normalized

class DockingStop(RuntimeError):
    pass

@dataclass(frozen=True)
class RangeSample:
    station: Station
    captured_at: float
    frame_seq: int
    distance_km: float
    speed_mps: float
    verified: bool
    foreground: bool

def finite_number(n):
    return type(n) in (float,int) and math.isfinite(n)

def same_station(a,b):
    return (normalized(a.name)==normalized(b.name)
            and normalized(a.system)==normalized(b.system)
            and type(a.market_id) is int and a.market_id==b.market_id)

class RangeGate:
    def __init__(self, station, max_age=2.0):
        self.station=station
        self.max_age=max_age
        self.previous=None
        self.last_now=None
        self.used=False

    def observe(self, sample, now):
        if self.used:
            return False
        if not finite_number(now) or (self.last_now is not None and now<self.last_now):
            raise DockingStop("docking_clock_invalid")
        self.last_now=now
        if (not isinstance(sample,RangeSample) or sample.verified is not True
                or sample.foreground is not True or not same_station(sample.station,self.station)
                or not finite_number(sample.captured_at) or not 0<=now-sample.captured_at<=self.max_age
                or type(sample.frame_seq) is not int or sample.frame_seq<0
                or not finite_number(sample.distance_km) or not 0<sample.distance_km<=7.5
                or not finite_number(sample.speed_mps) or not 0<=sample.speed_mps<=1):
            self.previous=None
            return False
        prior,self.previous=self.previous,sample
        return bool(prior and sample.frame_seq>prior.frame_seq
                    and prior.captured_at<sample.captured_at
                    and now-prior.captured_at<=self.max_age
                    and abs(sample.distance_km-prior.distance_km)<=0.01)

    def consume(self, sample, now):
        """One token, only immediately after the second settled observation."""
        if self.observe(sample,now):
            self.used=True
            return True
        return False

def bounded_queue_wait(observe, now, sleep, *, timeout, phase, log, poll=1.0,
                       expected=None):
    """Observe only: no menu, retry, reset, throttle or recovery action.
    observe returns dict with status, current station, body type and market.
    All exceptions propagate with caller retaining ownership.
    """
    if not finite_number(timeout) or timeout<=0 or not finite_number(poll) or poll<=0:
        raise DockingStop("invalid_queue_timeout")
    started=now()
    if not finite_number(started):
        raise DockingStop("invalid_queue_clock")
    deadline=started+timeout
    previous=None
    last=started
    while True:
        t=now()
        if not finite_number(t) or t<last:
            raise DockingStop("invalid_queue_clock")
        last=t
        if t>=deadline:
            log(f"{phase} timeout after {timeout:g}s; last={previous}; no retry or input")
            raise DockingStop(f"{phase}_timeout")
        state=observe()
        status=state.get("status")
        if status!=previous:
            log(f"{phase}: state={status}, elapsed={t-started:.1f}s")
            previous=status
        if phase=="undock":
            if status=="in_space":
                return state
            if status not in ("in_station","starting_undocking","in_undocking"):
                raise DockingStop("unexpected_undock_state:"+str(status))
        elif phase=="dock":
            if status=="in_station":
                if expected is None or normalized(state.get("cur_station",""))!=normalized(expected.name) or normalized(state.get("cur_star_system",""))!=normalized(expected.system) or state.get("MarketID")!=expected.market_id:
                    raise DockingStop("wrong_docked_station")
                return state
            if status not in ("dockinggranted","in_docking","starting_docking"):
                reason=state.get("no_dock_reason")
                raise DockingStop("unexpected_dock_state:"+str(status)+":"+str(reason))
        else:
            raise DockingStop("invalid_queue_phase")
        sleep(min(poll,max(0,deadline-now())))

def wait_request_receipt(read, cursor, station, now, sleep, log, *, timeout=12.0, return_records=False):
    """Require ordered, exact, fresh journal evidence; no blind retries."""
    start=now(); last=start
    requested=None
    while now()-start<timeout:
        t=now()
        if not finite_number(t) or t<last:
            raise DockingStop("invalid_receipt_clock")
        last=t
        batch=read(cursor)
        if batch.capped or batch.pending_line or batch.cursor.file!=cursor.file:
            raise DockingStop("journal_unsettled_or_rotated")
        for record in batch.records:
            event=record.data
            kind=event.get("event")
            if kind in ("FSDJump","SupercruiseEntry","SupercruiseExit","Died","Shutdown","Undocked"):
                raise DockingStop("unexpected_receipt_event:"+kind)
            if kind not in ("DockingRequested","DockingDenied","DockingGranted","DockingCancelled","Docked"):
                continue
            if normalized(event.get("StationName",""))!=normalized(station.name) or event.get("MarketID")!=station.market_id:
                raise DockingStop("wrong_docking_receipt")
            if "StarSystem" in event and normalized(event["StarSystem"])!=normalized(station.system):
                raise DockingStop("wrong_docking_system")
            if kind=="DockingRequested" and requested is None:
                requested=record
            elif kind in ("DockingDenied","DockingCancelled"):
                log(f"{kind}: {event.get('Reason','unknown')}; no retry")
                raise DockingStop(kind+":"+str(event.get("Reason","unknown")))
            elif kind=="DockingGranted" and requested is not None and type(event.get("LandingPad")) is int and event["LandingPad"]>0:
                log("Confirmed fresh docking grant at pad "+str(event["LandingPad"]))
                if return_records:
                    return requested, record
                return event
            else:
                raise DockingStop("unexpected_docking_receipt:"+kind)
        cursor=batch.cursor
        sleep(min(.25,max(0,timeout-(now()-start))))
    log("Docking receipt timeout; request uncertain, no retry")
    raise DockingStop("docking_receipt_timeout")
