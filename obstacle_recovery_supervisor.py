"""Read-only bounded obstacle recovery supervision for Elite Dangerous.
No game capture, input, steering, thrust, heading recommendation or control
token. Record actual operator-supervised steps and exact observation evidence.
A dark sky, lost disk, missing warning, or single center-needed frame NEVER
certifies clearance. Even REVIEW_READY is not movement authorization.
"""
from dataclasses import dataclass,asdict
from enum import Enum
from math import isfinite,floor
import re
from trade_snapshot_adapter import Batch,Cursor,Record,Rejected,timestamp
from jump_validation_lab import System,PRE_BLOCK,UNSAFE2
from multi_jump_sequence import _contiguous
from station_align_evidence import StationProof
from EDAP_data import FlagsInMainShip,FlagsSupercruise,FlagsScoopingFuel,Flags2SupercruiseAssistActive,Flags2FsdHyperdriveCharging,Flags2FsdScoActive
from type6_warning_candidate import Warning,WARN_OCCLUDED,WARN_CENTER,UNKNOWN,LABELS,literal
from star_disk_candidate import Diagnostic

class Phase(str,Enum):
    OBSTRUCTED='obstructed'
    UNKNOWN='unknown_wait_for_evidence'
    CENTER_PENDING='center_warning_wait_for_settle'
    REVIEW_READY='recenter_review_ready'
    STOPPED='stopped_uncertain'

@dataclass(frozen=True)
class HUD:
    """Independent same-frame quantities; own speed, not SCA guidance speed."""
    target_name:str
    name_confidence:float
    target_name_verified:bool
    own_speed_km_s:float
    distance_ls:float
    heat_pct:float
    hull_pct:float
    quantities_verified:bool
    throttle_zero_verified:bool
    source:str

@dataclass(frozen=True)
class Observation:
    frame_id:str
    captured_at:float
    game_hwnd:int
    foreground_hwnd:int
    current:System
    station_proof:StationProof
    status:dict
    hud:HUD
    warning:Warning
    disk:Diagnostic
    # Positive independent operator/current-frame forward view assessment.
    # This cannot be derived from Diagnostic absence/darkness.
    forward_clear_verified:bool=False
    forward_source:str=''

@dataclass(frozen=True)
class Step:
    kind:str # observed_attitude | observed_translation
    duration:float # measured historical duration, NOT a command duration

@dataclass(frozen=True)
class Receipt:
    receipt_id:str
    before_frame:str
    after_frame:str
    started_at:float
    finished_at:float
    steps:tuple[Step,...]
    operator_supervised:bool
    heading_change_verified:bool
    displacement_verified:bool
    source:str

@dataclass(frozen=True)
class Decision:
    phase:Phase
    reason:str
    settled_samples:int
    supervised_steps:int
    # Always false. This gate cannot authorize steering/flight/SCA.
    recenter_authorized:bool=False
    autonomous_clearance_verified:bool=False

BAD_EVENTS={'LoadGame','Shutdown','Died','Resurrect','Location','FSDJump','CarrierJump','StartJump','SupercruiseEntry','SupercruiseExit','Docked','Undocked','Interdiction','Interdicted','EscapeInterdiction','HeatWarning','HeatDamage','HullDamage','ShipyardBuy','ShipyardSwap','ShipyardNew','Loadout','ModuleBuy','ModuleSell','FSDTarget','NavRoute','NavRouteClear','SupercruiseDestinationDrop','MarketBuy','MarketSell'}
def finite(x):return type(x) in (float,int) and isfinite(x)

class RecoverySupervisor:
    def __init__(self,mode,proof,tail,now,wall_time,*,arrival=None,max_seconds=None,max_steps=None,
                 max_translation_steps=2,max_temperature=60,max_heat_rise=5):
        if mode not in ('post_jump_star','near_station_occlusion') or not isinstance(proof,StationProof) or not isinstance(tail,Cursor) or not tail.file or type(tail.sequence) is not int or tail.sequence<0 or not finite(now) or not finite(wall_time):raise ValueError('invalid recovery baseline')
        default_seconds=600 if mode=='post_jump_star' else 300
        max_seconds=default_seconds if max_seconds is None else max_seconds
        cap_steps=10 if mode=='post_jump_star' else 6
        max_steps=cap_steps if max_steps is None else max_steps
        if not finite(max_seconds) or not 1<=max_seconds<=default_seconds or type(max_steps) is not int or not 1<=max_steps<=cap_steps or type(max_translation_steps) is not int or not 1<=max_translation_steps<=2 or not finite(max_temperature) or not 0<max_temperature<=60 or not finite(max_heat_rise) or not 0<max_heat_rise<=5:raise ValueError('invalid recovery bounds')
        if mode=='post_jump_star':
            if (not isinstance(arrival,Record) or arrival.file!=tail.file or arrival.sequence>tail.sequence or arrival.data.get('event')!='FSDJump' or System.from_event(arrival.data)!=proof.system or arrival.time!=proof.location_time or arrival.data.get('Taxi') is True or arrival.data.get('Multicrew') is True):raise ValueError('exact current arrival journal required')
        self.mode=mode;self.proof=proof;self.arrival=arrival;self.cursor=tail;self.started=now;self.last_now=now;self.last_wall=wall_time
        self.last_event_time=proof.location_time;self.deadline=now+max_seconds
        self.max_steps=max_steps;self.max_translation_steps=max_translation_steps;self.max_temperature=max_temperature;self.max_heat_rise=max_heat_rise
        self.initial=None;self.last=None;self.frames=set();self.receipts=[];self.receipt_ids=set();self.steps=0;self.translation_steps=0;self.displacement_seen=False
        self.settle_samples=0;self.last_settled_time=None;self.phase=Phase.UNKNOWN;self.reason='not_started'
        self.max_distance_delta=None

    def checkpoint(self):
        return {'schema_version':1,'mode':self.mode,'target':asdict(self.proof.system),'station':self.proof.name,'body':self.proof.body,
            'station_proof':asdict(self.proof),'arrival_event':self.arrival.identity if self.arrival else None,
            'cursor':asdict(self.cursor),'phase':self.phase.value,'reason':self.reason,
            'started':self.started,'deadline':self.deadline,'supervised_steps':self.steps,'translation_steps':self.translation_steps,
            'receipts':[asdict(r) for r in self.receipts],'displacement_seen':self.displacement_seen,
            'initial_distance_ls':self.initial.hud.distance_ls if self.initial else None,
            'last_distance_ls':self.last.hud.distance_ls if self.last else None,
            'last_frame':self.last.frame_id if self.last else None,'settled_samples':self.settle_samples,
            'autonomous_clearance_verified':False,'recenter_authorized':False,'automatic_resume':False}

    def _result(self,phase,reason):
        self.phase=phase;self.reason=reason
        return Decision(phase,reason,self.settle_samples,self.steps)
    def _stop(self,reason):
        self.settle_samples=0;self.last_settled_time=None
        return self._result(Phase.STOPPED,str(reason))

    def _warning(self,w):
        return (isinstance(w,Warning) and w.verified is True and w.state in LABELS and w.template_candidate==w.state
                and finite(w.score) and w.score>=.60 and finite(w.margin) and w.margin>=.14
                and finite(w.confidence) and .75<=w.confidence<=1 and literal(w.text)==LABELS[w.state])
    def _disk(self,d):
        return (isinstance(d,Diagnostic) and d.clearance_proven is False and
                d.visual_state=='visible_disk_center_obstruction' and d.candidate_center_obstruction is True
                and any(c.kind in ('warm_brilliant_disk','magenta_disk_candidate') and c.center_percent>=50 for c in d.components))

    def _validate(self,o,now,wall_time):
        if not finite(now) or not self.last_now<=now<self.deadline or not finite(wall_time) or wall_time<self.last_wall:raise Rejected('recovery_deadline_or_clock')
        if not isinstance(o,Observation) or not isinstance(o.status,dict) or not isinstance(o.hud,HUD) or not isinstance(o.warning,Warning) or not isinstance(o.disk,Diagnostic):raise Rejected('observation_missing')
        if not isinstance(o.frame_id,str) or not re.fullmatch(r'[0-9a-f]{64}',o.frame_id) or o.frame_id in self.frames or not finite(o.captured_at) or not 0<=now-o.captured_at<=2 or self.last is not None and o.captured_at<=self.last.captured_at:raise Rejected('stale_duplicate_or_reordered_frame')
        if type(o.game_hwnd) is not int or o.game_hwnd<=0 or o.foreground_hwnd!=o.game_hwnd or self.initial is not None and o.game_hwnd!=self.initial.game_hwnd:raise Rejected('foreground_or_window_changed')
        if o.current!=self.proof.system or o.station_proof!=self.proof:raise Rejected('exact_station_or_visit_proof_changed')
        # Historical proof already verified by special fallback; preserve its
        # exact historical journal_time, do not pretend current FSS.
        ui=getattr(self.proof,'ui',None)
        if ui is not None and ui.game_hwnd!=o.game_hwnd:raise Rejected('historical_proof_window_changed')
        s=o.status;f=s.get('Flags');f2=s.get('Flags2');target=s.get('Destination')
        if (type(f) is not int or type(f2) is not int or min(f,f2)<0 or not f&FlagsInMainShip or not f&FlagsSupercruise or f&(PRE_BLOCK|FlagsScoopingFuel) or f2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive|Flags2SupercruiseAssistActive) or s.get('GuiFocus')!=0):
            raise Rejected('unsafe_or_native_control_active')
        if not isinstance(target,dict) or (target.get('System'),target.get('Body'),target.get('Name'))!=self.proof.identity:raise Rejected('exact_raw_station_target_changed')
        if s.get('event')!='Status' or not max(self.proof.session_time,self.proof.location_time)<=timestamp(s.get('timestamp'))<=floor(wall_time)+1:raise Rejected('status_current_visit_time_disagreement')
        h=o.hud
        if h.target_name!=self.proof.name or h.target_name_verified is not True or not finite(h.name_confidence) or not .85<=h.name_confidence<=1 or h.quantities_verified is not True or not h.source or not all(finite(x) for x in (h.own_speed_km_s,h.distance_ls,h.heat_pct,h.hull_pct)):
            raise Rejected('exact_HUD_target_or_quantities_unverified')
        if h.own_speed_km_s<0 or h.distance_ls<=0 or not 0<=h.heat_pct<=self.max_temperature or not 0<h.hull_pct<=100:raise Rejected('speed_distance_or_heat_hull_outside_bounds')
        if self.initial is not None:
            if h.hull_pct<self.initial.hud.hull_pct:raise Rejected('hull_loss')
            if h.heat_pct-self.last.hud.heat_pct>self.max_heat_rise:raise Rejected('heat_increased')
            if abs(h.distance_ls-self.initial.hud.distance_ls)>self.max_distance_delta:raise Rejected('total_displacement_budget_exceeded')
        if self.mode=='near_station_occlusion' and h.distance_ls>2:raise Rejected('near_station_distance_outside_scope')
        self.last_now=now;self.last_wall=wall_time

    def _batch(self,batch,wall_time):
        _contiguous(self.cursor,batch)
        if batch.cursor.file!=self.cursor.file or batch.pending_line or batch.capped:raise Rejected('journal_incomplete_or_rotated')
        for r in batch.records:
            if not self.last_event_time<=r.time<=floor(wall_time)+1:raise Rejected('journal_time_disagreement')
            if r.data.get('event') in BAD_EVENTS or 'Cost' in r.data:raise Rejected('unexpected_recovery_event:'+str(r.data.get('event')))
            self.last_event_time=r.time
        self.cursor=batch.cursor

    def begin(self,o,batch,now,*,wall_time,operator_confirmed):
        if self.initial is not None or self.phase==Phase.STOPPED:return self._stop('recovery_already_started_or_stopped')
        try:
            if operator_confirmed is not True:raise Rejected('explicit operator supervision required')
            self._validate(o,now,wall_time);self._batch(batch,wall_time)
            if o.hud.throttle_zero_verified is not True or o.hud.own_speed_km_s>32:raise Rejected('initial_zero_throttle_and_minimum_SC_speed_unverified')
            occ=self._warning(o.warning) and o.warning.state==WARN_OCCLUDED
            if not occ and not (self.mode=='post_jump_star' and self._disk(o.disk)):raise Rejected('positive_obstruction_not_verified')
            self.initial=self.last=o;self.frames.add(o.frame_id)
            self.max_distance_delta=min(75.,o.hud.distance_ls*.08) if self.mode=='post_jump_star' else .7
            return self._result(Phase.OBSTRUCTED,'positive obstruction, operator-supervised observation only')
        except (Rejected,ValueError,TypeError,AttributeError,KeyError) as exc:return self._stop(exc)

    def _receipt(self,r,o):
        if not isinstance(r,Receipt) or not isinstance(r.receipt_id,str) or not r.receipt_id or r.receipt_id in self.receipt_ids or r.before_frame!=self.last.frame_id or r.after_frame!=o.frame_id or r.operator_supervised is not True or not r.source:
            raise Rejected('supervised_step_receipt_unverified')
        if not finite(r.started_at) or not finite(r.finished_at) or not self.last.captured_at<=r.started_at<r.finished_at<=o.captured_at or not isinstance(r.steps,tuple) or not r.steps:
            raise Rejected('supervised_step_interval_invalid')
        if self.last.hud.throttle_zero_verified is not True or self.last.hud.own_speed_km_s>32:raise Rejected('new_supervised_step_before_settle')
        if o.hud.throttle_zero_verified is not True:raise Rejected('step_completion_zero_throttle_unverified')
        duration=0.;translations=0;attitudes=0
        for step in r.steps:
            if not isinstance(step,Step) or not finite(step.duration) or step.duration<=0:raise Rejected('invalid_observed_step')
            if step.kind=='observed_attitude' and step.duration<=8:attitudes+=1
            elif step.kind=='observed_translation' and step.duration<=25:translations+=1
            else:raise Rejected('observed_step_outside_audit_budget')
            duration+=step.duration
        if duration>r.finished_at-r.started_at+.1 or self.steps+len(r.steps)>self.max_steps or self.translation_steps+translations>self.max_translation_steps:raise Rejected('supervised_step_budget_exceeded')
        if attitudes and r.heading_change_verified is not True:raise Rejected('independent_heading_change_unverified')
        if translations:
            # Distance alone can change with orbital motion; require independent
            # operator-measured displacement plus a consistent distance change.
            delta=abs(o.hud.distance_ls-self.last.hud.distance_ls)
            if r.displacement_verified is not True or not (.2<=delta<=50 if self.mode=='post_jump_star' else .005<=delta<=.7):raise Rejected('independent_displacement_unverified_or_outside_budget')
            self.displacement_seen=True
        self.steps+=len(r.steps);self.translation_steps+=translations;self.receipts.append(r);self.receipt_ids.add(r.receipt_id)
        self.settle_samples=0;self.last_settled_time=None

    def observe(self,o,batch,now,*,wall_time,receipt=None):
        if self.phase==Phase.STOPPED:return Decision(self.phase,self.reason,0,self.steps)
        if self.initial is None:return self._stop('recovery_not_started')
        try:
            self._validate(o,now,wall_time);self._batch(batch,wall_time)
            if receipt is not None:self._receipt(receipt,o)
            elif abs(o.hud.distance_ls-self.last.hud.distance_ls)>(.5 if self.mode=='post_jump_star' else .05):
                raise Rejected('unreceipted_displacement')
            self.last=o;self.frames.add(o.frame_id)
            valid_warning=self._warning(o.warning)
            if (valid_warning and o.warning.state==WARN_OCCLUDED) or self._disk(o.disk):
                self.settle_samples=0;self.last_settled_time=None
                return self._result(Phase.OBSTRUCTED,'positive obstruction remains; no movement permission')
            if not valid_warning or o.warning.state!=WARN_CENTER:
                self.settle_samples=0;self.last_settled_time=None
                return self._result(Phase.UNKNOWN,'missing exact center warning; darkness/disk absence is not clearance')
            if not self.displacement_seen or o.forward_clear_verified is not True or not o.forward_source:
                self.settle_samples=0;self.last_settled_time=None
                return self._result(Phase.CENTER_PENDING,'center warning alone insufficient; independent displacement/forward proof required')
            h=o.hud
            if h.throttle_zero_verified is not True or h.own_speed_km_s>32:
                self.settle_samples=0;self.last_settled_time=None
                return self._result(Phase.CENTER_PENDING,'actual own speed not settled; no movement permission')
            gap=None if self.last_settled_time is None else o.captured_at-self.last_settled_time
            if gap is not None and gap<.25:return self._result(Phase.CENTER_PENDING,'settled sample too soon')
            self.settle_samples=self.settle_samples+1 if gap is None or gap<=3 else 1
            self.last_settled_time=o.captured_at
            if self.settle_samples<2:return self._result(Phase.CENTER_PENDING,'one settled sample; independent second sample required')
            return self._result(Phase.REVIEW_READY,'positive warning + supervised displacement + two settled forward observations; alignment REVIEW only')
        except (Rejected,ValueError,TypeError,AttributeError,KeyError) as exc:return self._stop(exc)
