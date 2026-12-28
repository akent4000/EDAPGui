"""Pure read-only orbital transit classification for Elite Dangerous.
No capture, input, throttle/heading commands, or claims of guaranteed clearance.
Classifies observed altitude trends only while the native SCA is still active.
Thresholds are conservative review bands, NOT game terrain/glide physics.
"""
from dataclasses import dataclass
from enum import Enum
import math,statistics
from EDAP_data import FlagsInMainShip,FlagsSupercruise,FlagsHasLatLong,FlagsAverageAltitude,Flags2SupercruiseAssistActive,Flags2GlideMode,Flags2FsdScoActive,Flags2FsdHyperdriveCharging
from jump_validation_lab import System,PRE_BLOCK,UNSAFE2
from trade_snapshot_adapter import timestamp,Rejected

class Phase(str,Enum):
    CLEAR_ALT_MISSING='no_orbital_altimeter_observed'
    APPROACHING='orbital_altitude_decreasing'
    MONITOR='orbital_trend_unverified'
    RECEDING='orbital_altitude_increasing'
    RECEDING_EXIT='altimeter_disappeared_after_receding'
    HAZARD='hazard_or_lower_review_band'
    UNKNOWN='unknown_or_unverified'

@dataclass(frozen=True)
class Observation:
    current:System
    raw_status:dict
    captured_at:float
    foreground:bool
    hull_pct:float
    hull_verified:bool

@dataclass(frozen=True)
class Point:
    stamp:int
    captured_at:float
    planet:str
    radius:float
    altitude:float
    hull_pct:float

@dataclass(frozen=True)
class Result:
    phase:Phase
    reason:str
    altitude_m:float|None=None
    radius_m:float|None=None
    minimum_m:float|None=None
    trend_m_s:float|None=None
    evidence_points:int=0
    # No classification authorizes motion, native assist toggle, or assumes
    # a clear path to station. Positive receding describes past trajectory.
    clearance_verified:bool=False
    input_authorized:bool=False


def finite(v):return type(v) in (float,int) and math.isfinite(v)


class TransitClassifier:
    def __init__(self,current,target,*,max_age=2.,max_gap=5.,window=15.):
        if not isinstance(current,System) or not isinstance(target,tuple) or len(target)!=3 or target[0]!=current.address or type(target[1]) is not int or target[1]<=0 or not isinstance(target[2],str) or not target[2] or not 0<max_age<=2 or not 1<=max_gap<=5 or not 6<=window<=15:raise ValueError('invalid orbital observation context')
        self.current=current;self.target=target;self.max_age=max_age;self.max_gap=max_gap;self.window=window;self.points=[];self.last_stamp=None;self.last_capture=None;self.last_now=None;self.last_wall=None;self.last_hull=None;self.minimum=None;self.last_phase=Phase.UNKNOWN;self.exit_seen=False;self.receding_anchor=None

    def _result(self,phase,reason,trend=None):
        self.last_phase=phase;p=self.points[-1] if self.points else None
        return Result(phase,reason,p.altitude if p else None,p.radius if p else None,self.minimum,trend,len(self.points))

    def _clear(self):self.points=[];self.minimum=None;self.exit_seen=False;self.receding_anchor=None

    def observe(self,o,*,now,wall_time):
        if not isinstance(o,Observation) or not all(finite(x) for x in (now,wall_time,o.captured_at)) or not 0<=now-o.captured_at<=self.max_age or self.last_now is not None and now<self.last_now or self.last_wall is not None and wall_time<self.last_wall-.5 or self.last_capture is not None and o.captured_at<=self.last_capture:
            self._clear();return self._result(Phase.UNKNOWN,'stale or invalid observation clock')
        self.last_now=now;self.last_capture=o.captured_at;self.last_wall=wall_time
        raw=o.raw_status
        if o.foreground is not True or o.current!=self.current or not isinstance(raw,dict) or raw.get('event')!='Status' or raw.get('GuiFocus')!=0:
            self._clear();return self._result(Phase.UNKNOWN,'foreground/current system/focus not verified')
        dest=raw.get('Destination');identity=(dest.get('System'),dest.get('Body'),dest.get('Name')) if isinstance(dest,dict) else None
        if identity!=self.target:
            self._clear();return self._result(Phase.UNKNOWN,'exact local station changed')
        try:stamp=timestamp(raw.get('timestamp'))
        except Rejected:self._clear();return self._result(Phase.UNKNOWN,'invalid game Status timestamp')
        if stamp>wall_time+1 or self.last_stamp is not None and stamp<self.last_stamp:
            self._clear();return self._result(Phase.UNKNOWN,'Status clock invalid')
        f=raw.get('Flags');f2=raw.get('Flags2')
        if type(f) is not int or type(f2) is not int:
            self._clear();return self._result(Phase.UNKNOWN,'missing raw flight flags')
        if f2&Flags2GlideMode or f&PRE_BLOCK or f2&(UNSAFE2|Flags2FsdScoActive|Flags2FsdHyperdriveCharging):
            self._clear();return self._result(Phase.HAZARD,'explicit unsafe flight or glide flags')
        if not f&FlagsInMainShip or not f&FlagsSupercruise or not f2&Flags2SupercruiseAssistActive:
            self._clear();return self._result(Phase.UNKNOWN,'native supercruise assist not positively active')
        if o.hull_verified is not True or not finite(o.hull_pct) or not 0<o.hull_pct<=100:
            self._clear();return self._result(Phase.UNKNOWN,'hull evidence unavailable')
        if self.last_hull is not None and o.hull_pct<self.last_hull-0.01:
            self.last_hull=o.hull_pct;self._clear();return self._result(Phase.HAZARD,'verified hull decreased')
        self.last_hull=o.hull_pct
        if self.last_stamp==stamp:
            # Status timestamp may round to seconds; repeated reads do not add
            # trend evidence, even if a field changes within the same second.
            if self.points and now-self.points[-1].captured_at>self.max_gap:
                self._clear()
            return self._result(Phase.MONITOR,'no new distinct Status second; no trend advancement')
        self.last_stamp=stamp
        if not f&(FlagsHasLatLong|FlagsAverageAltitude):
            if self.receding_anchor is not None and 0<stamp-self.receding_anchor.stamp<=10 and 0<o.captured_at-self.receding_anchor.captured_at<=10:
                self.exit_seen=True;return self._result(Phase.RECEDING_EXIT,'orbital altimeter disappeared within 10s of verified rising trend; intervening path unverified, no clearance claim')
            if self.exit_seen:return self._result(Phase.RECEDING_EXIT,'previously observed receding-altimeter transition; not a clearance claim')
            self._clear();return self._result(Phase.CLEAR_ALT_MISSING,'orbital altimeter absent; no approach clearance claim')
        if not f&FlagsHasLatLong or not f&FlagsAverageAltitude:
            self._clear();return self._result(Phase.HAZARD,'altimeter not verified as average-radius orbital altitude')
        planet=raw.get('BodyName');radius=raw.get('PlanetRadius');alt=raw.get('Altitude')
        if not isinstance(planet,str) or not planet.strip() or not finite(radius) or radius<=0 or not finite(alt) or alt<0:
            self._clear();return self._result(Phase.UNKNOWN,'planet identity or altitude/radius missing')
        if wall_time-stamp>self.max_gap:
            self._clear();return self._result(Phase.UNKNOWN,'orbital telemetry stale despite local capture')
        if self.points and (self.points[-1].planet!=planet or self.points[-1].radius!=radius or stamp-self.points[-1].stamp>self.max_gap or o.captured_at-self.points[-1].captured_at>self.max_gap):self._clear()
        self.exit_seen=False
        p=Point(stamp,o.captured_at,planet,float(radius),float(alt),float(o.hull_pct));self.points.append(p)
        self.minimum=p.altitude if self.minimum is None else min(self.minimum,p.altitude)
        self.points=[x for x in self.points if stamp-x.stamp<=self.window]
        # Review-only lower band: cannot assert terrain clearance from average
        # radius. No claim that these are real glide transition thresholds.
        self.receding_anchor=None
        if p.altitude<=max(100_000.,.10*p.radius):return self._result(Phase.HAZARD,'conservative lower altitude review band; terrain/glide clearance unverified')
        if len(self.points)<2:return self._result(Phase.MONITOR,'need distinct same-planet orbital samples')
        # Only the newest consecutive trend counts; older approach samples
        # do not delay recognizing recession once a consistent turning point
        # has been observed. Tie/noise tolerance scales with body radius.
        tol=max(1000.,.0002*p.radius);min_gain=max(10000.,.002*p.radius)
        tail=self.points[-1:];direction=None
        for a,b in reversed(list(zip(self.points,self.points[1:]))):
            delta=b.altitude-a.altitude
            sign=1 if delta>tol else -1 if delta<-tol else 0
            if direction is None:
                if sign==0:break
                direction=sign
            if sign!=direction:break
            tail.insert(0,a)
        slopes=[(b.altitude-a.altitude)/(b.stamp-a.stamp) for a,b in zip(tail,tail[1:])]
        trend=statistics.median(slopes) if slopes else None
        if direction==-1:return self._result(Phase.APPROACHING,'distinct altitude readings decreasing; orbital crossing not yet receding',trend)
        if direction==1 and len(tail)>=3 and tail[-1].stamp-tail[0].stamp>=3 and tail[-1].altitude-tail[0].altitude>=min_gain:
            self.receding_anchor=p
            return self._result(Phase.RECEDING,'three or more distinct increasing orbital readings with native assist active and unchanged hull',trend)
        return self._result(Phase.MONITOR,'trend magnitude/duration insufficient or plateau',trend)
