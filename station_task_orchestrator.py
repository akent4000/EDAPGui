"""Pure staged Elite Dangerous station task executor.
No IO, capture, input, persistence, network, or recovery steering. Each token
permits one caller-owned action only. Persist checkpoint before dispatch; never
resume or retry an uncertain token. Feed complete journal records in order.
"""
from dataclasses import dataclass,asdict
from enum import Enum
import math
from jump_validation_lab import System,UNSAFE2
from EDAP_data import (FlagsInMainShip,FlagsSupercruise,FlagsDocked,FlagsLanded,FlagsFsdCharging,FlagsFsdJump,FlagsIsInDanger,FlagsBeingInterdicted,FlagsOverHeating,FlagsFlightAssistOff,FlagsHardpointsDeployed,Flags2SupercruiseAssistActive,Flags2FsdHyperdriveCharging,Flags2FsdScoActive)
from docking_evidence_adapter import Cursor,LocaleEvidence,PanelObservation
from docking_validation_lab import State as DockState,Station
from station_service_validation import ServiceGate,ServiceEvidence,Phase as ServicePhase,ORDER,EVENT
from station_approach_sequence import StationApproach,ApproachTarget,FlightObservation,Phase as ApproachPhase
from station_align_evidence import StationProof
from occlusion_recovery_lab import RecoveryAudit,Observation as RecoveryObservation,Phase as RecoveryPhase

class Phase(str,Enum):
    READY_SELECT='ready_select';SELECT_PENDING='select_pending';SELECTED='selected'
    ARM_PENDING='arm_pending';SCA_ARMED='sca_armed';ALIGN_PENDING='align_pending';WAIT_SCA_ACTIVE='wait_sca_active'
    SCA_ACTIVE='sca_active';SCA_SHADED='sca_shaded';RECOVERY_SUPERVISED='recovery_supervised';RECOVERY_CLEAR='recovery_clear'
    WAIT_EXIT='wait_exit';WAIT_NORMAL='wait_normal';DOCK_READY='dock_ready';DOCK_REQUESTED='dock_requested';DOCK_GRANTED='dock_granted';DOCKED_EVENT='docked_event'
    SERVICING='servicing'
    COMPLETE='complete';BLOCKED='blocked';UNCERTAIN='uncertain'

TERMINAL={Phase.COMPLETE,Phase.BLOCKED,Phase.UNCERTAIN}
UNSAFE=(FlagsLanded|FlagsFsdCharging|FlagsFsdJump|FlagsIsInDanger|FlagsBeingInterdicted|FlagsOverHeating|FlagsFlightAssistOff|FlagsHardpointsDeployed)

@dataclass(frozen=True)
class TaskTarget:
    system:System
    station:str
    body:int|None=None
    market_id:int|None=None

@dataclass(frozen=True)
class StationSignal:
    system:System
    station:str
    event_identity:str
    event_time:int
    location_time:int
    signal_type:str
    is_station:bool

@dataclass(frozen=True)
class Observation:
    flight:FlightObservation
    current:System  # exact current journal Location/FSDJump, not inferred HUD
    station_proof:StationProof|None=None
    signal:StationSignal|None=None

@dataclass(frozen=True)
class MenuProof:
    captured_at:float
    recognition:dict  # output of nav_fixture_recognition.inspect
    enabled:bool
    foreground_hwnd:int|None
    game_hwnd:int|None
    # explicit menu state, not inferred from absence of SCA bit
    sca_control:str='unknown'  # not_armed | armed | shaded | unknown

@dataclass(frozen=True)
class NativeProof:
    captured_at:float
    system:System
    station:str
    body:int
    mode:str  # armed: independently verified UI; active: raw bit independently required
    verified:bool
    source:str

@dataclass(frozen=True)
class Token:
    id:int
    action:str
    cursor:Cursor
    system:System
    station:str
    body:int|None
    issued_at:float
    cost:int|None=None

@dataclass(frozen=True)
class Milestone:
    stage:str
    at:float
    evidence:str
    cursor:Cursor

class StationTask:
    def __init__(self,target:TaskTarget,locale:LocaleEvidence,*,max_seconds=1800,max_recoveries=2,max_age=1.5,service_budget=100_000,allow_verified_repair_rounding=False):
        if not isinstance(target.system,System) or not isinstance(target.station,str) or not target.station or target.station.strip()!=target.station:raise ValueError('exact station required')
        if target.body is not None and (type(target.body) is not int or target.body<=0):raise ValueError('invalid station BodyID')
        if target.market_id is not None and (type(target.market_id) is not int or target.market_id<=0):raise ValueError('invalid MarketID')
        if not 0<max_seconds<=3600 or type(max_recoveries) is not int or not 0<=max_recoveries<=3 or not 0<max_age<=2:raise ValueError('invalid task bounds')
        if type(service_budget) is not int or service_budget<0:raise ValueError('invalid station service budget')
        self.service_budget=service_budget;self.allow_verified_repair_rounding=allow_verified_repair_rounding is True
        self.service=None;self._service_event_ids={};self._docked_record=None;self._docked_cursor=None;self._post_dock_records=[]
        self.target=target;self.locale=locale;self.body=target.body;self.market=target.market_id
        self.max_seconds=max_seconds;self.max_recoveries=max_recoveries;self.max_age=max_age
        self.phase=Phase.READY_SELECT;self.reason='';self.cursor=None;self.start_time=None;self.last_now=None;self.deadline=None
        self.pending=None;self.token_count=0;self.milestones=[];self.approach=None;self.recovery=None;self.recovery_count=0;self.recovery_steps=0;self.aligned=False
        self.drop_event=None;self.exit_event=None;self.dock_request_event=None;self.dock_grant_event=None;self.docked_event=None

    def checkpoint(self):
        return {'schema_version':1,'phase':self.phase.value,'reason':self.reason,'target':asdict(self.target),'bound_body':self.body,'market_id':self.market,
                'cursor':asdict(self.cursor) if self.cursor else None,'pending':asdict(self.pending) if self.pending else None,
                'completed':[asdict(m) for m in self.milestones],'recovery_count':self.recovery_count,'recovery_steps':self.recovery_steps,
                'servicing':self._service_checkpoint(),'ready_for_next_stage':self.ready_for_next_stage,
                'drop':self.drop_event,'exit':self.exit_event,'dock_request':self.dock_request_event,'dock_grant':self.dock_grant_event,'docked':self.docked_event,'automatic_resume':False}

    @property
    def ready_for_next_stage(self):
        # Historical completion only; downstream trade/departure requires its own live preflight.
        return self.phase==Phase.COMPLETE and self.service is not None and self.service.phase==ServicePhase.COMPLETE and tuple(self.service.results)==ORDER and self.pending is None

    def _service_checkpoint(self):
        g=self.service
        if g is None:return None
        return {'phase':g.phase.value,'reason':g.reason,'docked_event':self.docked_event,'docked_cursor':asdict(self._docked_cursor),
                'cursor':asdict(g.cursor),'budget':g.budget,'initial_balance':g.initial_balance,'balance':g.balance,
                'quoted_total':g.total,'actual_total':g.actual_total,'expected_action':ORDER[g.index] if g.index<len(ORDER) else None,
                'current_cost':g.current_cost,'journal_events':dict(self._service_event_ids),'results':{k:dict(v) for k,v in g.results.items()}}

    def fail(self,reason):
        if self.phase not in TERMINAL:
            # Native assist/docking can continue after our evidence disappears.
            # Do not claim a stopped physical state just because monitoring stopped.
            ongoing=self.phase in (Phase.SCA_ACTIVE,Phase.SCA_SHADED,Phase.WAIT_EXIT,Phase.WAIT_NORMAL,Phase.DOCK_REQUESTED,Phase.DOCK_GRANTED,Phase.DOCKED_EVENT)
            self.phase=Phase.UNCERTAIN if self.pending or ongoing else Phase.BLOCKED;self.reason=reason
        return False

    def _time(self,now):
        if self.phase in TERMINAL:return False
        if type(now) not in (int,float) or not math.isfinite(now) or (self.last_now is not None and now<self.last_now):return self.fail('invalid_monotonic_clock')
        self.last_now=now
        if self.start_time is not None and now-self.start_time>=self.max_seconds:return self.fail('station_task_timeout')
        if self.deadline is not None and now>=self.deadline:return self.fail(self.phase.value+'_timeout')
        return True

    def _fresh(self,stamp,now):return type(stamp) in (int,float) and math.isfinite(stamp) and 0<=now-stamp<=self.max_age
    def _status(self,o):return o.flight.status
    def _sca(self,o):return bool(self._status(o).get('Flags2',0)&Flags2SupercruiseAssistActive)
    def _sc(self,o):return bool(self._status(o).get('Flags',0)&FlagsSupercruise)

    def _valid(self,o,now,*,selected=True,cockpit=False,allow_docked=False,sc=None):
        if not isinstance(o,Observation) or o.current!=self.target.system or o.flight.ship.get('cur_star_system')!=self.target.system.name:return self.fail('wrong_exact_current_system')
        if o.flight.foreground is not True or not self._fresh(o.flight.captured_at,now):return self.fail('foreground_or_freshness_lost')
        s=o.flight.status;f=s.get('Flags');f2=s.get('Flags2');focus=s.get('GuiFocus')
        if type(f) is not int or type(f2) is not int or type(focus) is not int or min(f,f2,focus)<0 or not f&FlagsInMainShip or f&UNSAFE or f2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive) or (not allow_docked and f&FlagsDocked):return self.fail('unsafe_flight_flags')
        if cockpit and focus!=0:return self.fail('cockpit_required')
        if sc is not None and bool(f&FlagsSupercruise)!=sc:return self.fail('wrong_flight_mode')
        if selected and (s.get('Destination_System')!=self.target.system.address or s.get('Destination_Name')!=self.target.station or type(s.get('Destination_Body')) is not int or s['Destination_Body']<=0 or (self.body is not None and s['Destination_Body']!=self.body)):
            return self.fail('selected_station_changed')
        return True

    def _proof(self,o,*,bind=False):
        p=o.station_proof;s=o.flight.status
        if not isinstance(p,StationProof) or p.system!=self.target.system or p.name!=self.target.station or p.body!=s.get('Destination_Body') or (self.body is not None and p.body!=self.body) or not p.journal_event or p.journal_time<p.location_time:return self.fail('exact_station_journal_proof_missing')
        if bind:self.body=p.body
        return True

    def _signal(self,o):
        p=o.signal
        return isinstance(p,StationSignal) and p.system==self.target.system and p.station==self.target.station and p.is_station is True and bool(p.event_identity) and type(p.event_time) is int and type(p.location_time) is int and p.event_time>=p.location_time and isinstance(p.signal_type,str) and (p.signal_type.startswith('Station') or p.signal_type=='Outpost')

    def _mark(self,stage,now,evidence):self.milestones.append(Milestone(stage,now,evidence,self.cursor))
    def _set(self,phase,now,seconds=None):
        self.phase=phase;self.deadline=None if seconds is None else now+seconds
    def _authorize(self,action,phase,now,seconds,cost=None):
        if self.start_time is None or self.cursor is None:raise ValueError('task must begin with verified journal tail')
        if self.pending is not None:raise ValueError('unconfirmed pending token')
        self.token_count+=1;self.pending=Token(self.token_count,action,self.cursor,self.target.system,self.target.station,self.body,now,cost);self._set(phase,now,seconds);return self.pending
    def _ack(self,token,action):
        if token!=self.pending or not isinstance(token,Token) or token.action!=action:return self.fail('pending_token_mismatch')
        self.pending=None;return True

    def begin(self,o,tail,now,*,baseline_complete):
        if self.start_time is not None or not self._time(now):return False
        if baseline_complete is not True or not isinstance(tail,Cursor) or not tail.generation or type(tail.sequence) is not int or tail.sequence<0:return self.fail('invalid_or_incomplete_journal_tail')
        if not self._valid(o,now,selected=False,sc=True):return False
        if o.flight.ship.get('has_supercruise_assist') is not True:return self.fail('native_sca_not_installed')
        self.cursor=tail;self.start_time=now
        if o.station_proof is not None:
            if not self._valid(o,now,sc=True) or not self._proof(o,bind=True):return False
            self._set(Phase.SELECTED,now,45);self._mark('station_selected',now,o.station_proof.journal_event)
            if self._sca(o):return self._activate(o,now)
        else:
            if self._sca(o):return self.fail('native_sca_active_without_exact_station')
            if not self._signal(o):return self.fail('current_visit_station_signal_required')
            self._set(Phase.READY_SELECT,now,45)
        return True

    def _menu(self,o,m,action,now):
        if not isinstance(m,MenuProof) or not self._fresh(m.captured_at,now) or m.enabled is not True or not m.game_hwnd or m.foreground_hwnd!=m.game_hwnd or o.flight.status.get('GuiFocus')!=2:return self.fail('menu_context_unverified')
        r=m.recognition
        if not isinstance(r,dict) or r.get('classification')!='station_dialog' or r.get('target')!=self.target.station or r.get('exact_target') is not True or r.get('action')!=action:return self.fail('station_menu_action_unverified')
        return True

    def authorize_selection(self,o,m,now):
        if self.phase!=Phase.READY_SELECT or not self._time(now):return None
        if self.start_time is None or self.cursor is None:self.fail('task_not_started');return None
        if not self._valid(o,now,selected=False,sc=True) or not self._signal(o) or self._sca(o) or not self._menu(o,m,'lock',now):return None
        return self._authorize('select_station_once',Phase.SELECT_PENDING,now,15)

    def confirm_selection(self,token,o,now):
        if self.phase!=Phase.SELECT_PENDING or not self._time(now) or not self._valid(o,now,sc=True) or not self._proof(o,bind=True):return False
        if not self._ack(token,'select_station_once'):return False
        self._mark('station_selected',now,o.station_proof.journal_event);self._set(Phase.SELECTED,now,45)
        return self._activate(o,now) if self._sca(o) else True

    def authorize_sca_arm(self,o,m,now):
        if self.phase not in (Phase.SELECTED,Phase.RECOVERY_CLEAR) or not self._time(now):return None
        if not self._valid(o,now,sc=True) or not self._proof(o) or self._sca(o):return None
        if not self._menu(o,m,'sca',now) or m.sca_control!='not_armed':self.fail('native_sca_arm_state_unverified');return None
        return self._authorize('arm_native_sca_once',Phase.ARM_PENDING,now,15)

    def _native_proof(self,o,p,now,mode):
        return isinstance(p,NativeProof) and p.mode==mode and p.system==self.target.system and p.station==self.target.station and p.body==self.body and p.verified is True and isinstance(p.source,str) and bool(p.source.strip()) and self._fresh(p.captured_at,now)

    def confirm_sca_armed(self,token,o,p,now):
        if self.phase!=Phase.ARM_PENDING or not self._time(now) or not self._valid(o,now,sc=True) or not self._proof(o):return False
        if not self._native_proof(o,p,now,'active' if self._sca(o) else 'armed'):return self.fail('native_sca_arm_not_confirmed')
        if not self._ack(token,'arm_native_sca_once'):return False
        self._mark('sca_armed',now,p.source)
        if self._sca(o):return self._activate(o,now)
        self._set(Phase.SCA_ARMED,now,90);return True

    def adopt_existing_armed(self,o,p,now):
        """Observe an already armed exact native assist; no new menu action."""
        if self.phase not in (Phase.SELECTED,Phase.RECOVERY_CLEAR) or not self._time(now) or not self._valid(o,now,sc=True) or not self._proof(o):return False
        if self._sca(o):return self._activate(o,now)
        if not self._native_proof(o,p,now,'armed'):return self.fail('existing_sca_arm_unverified')
        self._mark('sca_armed',now,p.source);self._set(Phase.SCA_ARMED,now,90);return True

    def authorize_alignment(self,o,now):
        if self.phase!=Phase.SCA_ARMED or not self._time(now) or not self._valid(o,now,cockpit=True,sc=True) or not self._proof(o):return None
        if self._sca(o):self._activate(o,now);return None
        return self._authorize('align_station_test_only',Phase.ALIGN_PENDING,now,75)

    def confirm_alignment(self,token,o,result,now):
        if self.phase!=Phase.ALIGN_PENDING or not self._time(now) or not self._valid(o,now,cockpit=True,sc=True) or not self._proof(o):return False
        if result not in ('alignment_confirmed','native_sca_handoff') or (result=='native_sca_handoff' and not self._sca(o)):return self.fail('station_alignment_unconfirmed')
        if not self._ack(token,'align_station_test_only'):return False
        self.aligned=True;self._mark('station_alignment',now,result)
        if self._sca(o):return self._activate(o,now)
        self._set(Phase.WAIT_SCA_ACTIVE,now,30);return True

    def _activate(self,o,now):
        if not self._sca(o) or not self._valid(o,now,cockpit=True,sc=True) or not self._proof(o):return self.fail('native_sca_active_unverified')
        self.approach=StationApproach(ApproachTarget(self.target.system.name,self.target.system.address,self.target.station,self.market),self.locale,dock_evidence_seconds=360,max_age=self.max_age)
        if not self.approach.begin(o.flight,self.cursor,now):return self.fail(self.approach.reason)
        self._mark('native_sca_active',now,'fresh exact target, Flags2 native SCA active');self._set(Phase.SCA_ACTIVE,now,None);return True

    def observe(self,o,now,warning=None):
        """Feed all journal events before fresh Status. No implicit actions."""
        if not self._time(now):return False
        if self.phase==Phase.DOCKED_EVENT:
            if not self._valid(o,now,selected=False,allow_docked=True):return False
            if o.flight.status['Flags']&FlagsDocked and o.flight.ship.get('status')=='docked':
                self._mark('docked_status',now,'fresh docked flag + exact current system')
                return self._begin_services(o,now)
            return True
        if self.phase==Phase.SERVICING:return self._observe_services(o,now)
        if self.phase in (Phase.DOCK_REQUESTED,Phase.DOCK_GRANTED):
            if not self._valid(o,now,selected=False,allow_docked=True):return False
            self.approach.observe(o.flight,now);return self._sync(now)
        if self.phase in (Phase.WAIT_EXIT,Phase.WAIT_NORMAL,Phase.DOCK_READY):
            if not self._valid(o,now):return False
            self.approach.observe(o.flight,now);return self._sync(now)
        selected=self.phase not in (Phase.READY_SELECT,Phase.SELECT_PENDING)
        if not self._valid(o,now,selected=selected,sc=True):return False
        if self.phase in (Phase.SCA_ARMED,Phase.WAIT_SCA_ACTIVE) and self._sca(o):return self._activate(o,now)
        if self.phase==Phase.SCA_ACTIVE:
            if isinstance(warning,RecoveryObservation) and warning.message=='occluded' and warning.message_verified is True and self._fresh(warning.captured_at,now) and warning.foreground is True and warning.gui_focus==0 and type(warning.flags) is int and warning.flags&FlagsSupercruise and warning.flags&FlagsInMainShip and warning.system_address==self.target.system.address and warning.system==self.target.system.name and warning.station==self.target.station:
                self._mark('sca_shaded',now,'fresh verified occlusion warning; no automatic recovery movement');self._set(Phase.SCA_SHADED,now,60);return True
            self.approach.observe(o.flight,now);return self._sync(now)
        return True

    def begin_recovery(self,o,warning,now):
        if self.phase!=Phase.SCA_SHADED or not self._time(now) or not self._valid(o,now,cockpit=True,sc=True):return False
        if self._sca(o):return False  # native still steering; no recovery permission
        if self.recovery_count>=self.max_recoveries:return self.fail('recovery_cycle_budget_exceeded')
        if not isinstance(warning,RecoveryObservation) or not self._fresh(warning.captured_at,now):return self.fail('recovery_evidence_missing_or_stale')
        audit=RecoveryAudit(self.target.system.name,self.target.system.address,self.target.station,max_steps=6,max_seconds=300)
        if not audit.begin(warning,now):
            if audit.reason=='not_settled_occluded_start':return False
            return self.fail(audit.reason)
        self.recovery=audit;self.recovery_count+=1;self._set(Phase.RECOVERY_SUPERVISED,now,300);self._mark('recovery_observation_started',now,'operator supervised; no steering token');return True

    def observe_recovery(self,o,warning,now,*,completed_supervised_step=False):
        if self.phase!=Phase.RECOVERY_SUPERVISED or not self._time(now) or not self._valid(o,now,cockpit=True,sc=True):return False
        if self._sca(o):return self.fail('native_sca_active_during_supervised_recovery')
        if not isinstance(warning,RecoveryObservation) or not self._fresh(warning.captured_at,now):return self.fail('recovery_evidence_missing_or_stale')
        before=self.recovery.steps
        ok=self.recovery.observe(warning,now,completed_supervised_step=completed_supervised_step)
        self.recovery_steps+=self.recovery.steps-before
        if not ok or self.recovery.phase==RecoveryPhase.FAILED:return self.fail(self.recovery.reason)
        if self.recovery.phase==RecoveryPhase.COMPLETE:
            self.aligned=False;self._mark('recovery_clear',now,'independent displacement+visible center+settled samples');self._set(Phase.RECOVERY_CLEAR,now,45)
        return True

    def _event_id(self,cur,data):return f'{cur.generation}:{cur.sequence}:{data.get("event")}:{data.get("timestamp","")}'
    def event(self,cur:Cursor,data:dict,now,foreground=True):
        if not self._time(now):return False
        if foreground is not True or not self.cursor or cur.generation!=self.cursor.generation or type(cur.sequence) is not int or cur.sequence!=self.cursor.sequence+1:return self.fail('journal_gap_rotation_or_focus')
        if not isinstance(data,dict) or not isinstance(data.get('event'),str):return self.fail('invalid_journal_event')
        self.cursor=cur;kind=data['event']
        if self.phase==Phase.SERVICING:
            if kind in ('LoadGame','Shutdown','Died','Resurrect','Interdicted','Interdiction','FSDJump','SupercruiseEntry','Undocked','StartJump','HeatDamage','Docked'):
                return self.fail('unexpected_'+kind)
            self.service.event(cur,data,now,foreground)
            if self.service.phase==ServicePhase.FAILED:return self.fail('service_'+self.service.reason)
            if kind in EVENT.values():self._service_event_ids[ORDER[self.service.index]]=self._event_id(cur,data)
            return True
        if self.phase==Phase.DOCKED_EVENT:
            # Buffer only benign records until verified fresh docked balance. Any transaction,
            # service or session change before our authorization invalidates the baseline.
            if (kind in EVENT.values() or 'Cost' in data or kind in
                ('MarketBuy','MarketSell','RestockVehicle','BuyDrones','ModuleBuy','ShipyardBuy','Docked','Undocked','LoadGame','Shutdown','Died','Resurrect','FSDJump','SupercruiseEntry','StartJump','HeatDamage')):
                return self.fail('unexpected_post_dock_'+kind)
            if len(self._post_dock_records)>=128:return self.fail('post_dock_journal_buffer_limit')
            self._post_dock_records.append((cur,dict(data)))
            return True
        if kind in ('LoadGame','Shutdown','Died','Resurrect','Interdicted','Interdiction','FSDJump','SupercruiseEntry','Undocked','StartJump','HeatDamage'):
            return self.fail('unexpected_'+kind)
        travel=kind in ('SupercruiseDestinationDrop','SupercruiseExit','DockingRequested','DockingGranted','DockingDenied','DockingCancelled','Docked')
        if self.phase not in (Phase.SCA_ACTIVE,Phase.WAIT_EXIT,Phase.WAIT_NORMAL,Phase.DOCK_READY,Phase.DOCK_REQUESTED,Phase.DOCK_GRANTED):
            return self.fail('unexpected_'+kind) if travel else True
        if kind=='SupercruiseDestinationDrop':
            if data.get('Type')!=self.target.station or (self.market is not None and data.get('MarketID')!=self.market):return self.fail('wrong_exact_destination_drop')
        elif kind=='SupercruiseExit':
            if data.get('Body')!=self.target.station or data.get('BodyID')!=self.body or data.get('SystemAddress')!=self.target.system.address or data.get('StarSystem')!=self.target.system.name:return self.fail('wrong_exact_supercruise_exit')
        elif kind in ('DockingRequested','DockingGranted','DockingDenied','DockingCancelled','Docked'):
            if data.get('StationName')!=self.target.station or data.get('MarketID')!=self.market:return self.fail('wrong_exact_docking_station')
            if kind=='Docked' and (data.get('SystemAddress')!=self.target.system.address or data.get('StarSystem')!=self.target.system.name or data.get('Taxi') is not False or data.get('Multicrew') is not False):return self.fail('wrong_exact_docked_system_or_mode')
        self.approach.event(cur,data,now,foreground)
        if self.approach.phase==ApproachPhase.FAILED:return self.fail(self.approach.reason)
        event_id=self._event_id(cur,data)
        if kind=='SupercruiseDestinationDrop':self.market=self.approach.drop_market_id;self.drop_event=event_id;self._mark('destination_drop',now,event_id)
        if kind=='SupercruiseExit':self.exit_event=event_id;self._mark('supercruise_exit',now,event_id)
        if kind=='DockingRequested':
            if self.pending is None or self.pending.action!='request_docking_once':return self.fail('uncommanded_dock_request')
            self.pending=None;self.dock_request_event=event_id;self._mark('dock_requested',now,event_id)
        if kind=='DockingGranted':self.dock_grant_event=event_id;self._mark('dock_granted',now,event_id+':pad='+str(data.get('LandingPad')))
        if kind=='Docked':
            self.docked_event=event_id;self._mark('docked_event',now,event_id)
            self._docked_record=dict(data);self._docked_cursor=cur
        return self._sync(now)

    def _sync(self,now):
        p=self.approach.phase
        if p==ApproachPhase.FAILED:return self.fail(self.approach.reason)
        if p==ApproachPhase.WAIT_EXIT:self._set(Phase.WAIT_EXIT,now,None)
        elif p==ApproachPhase.WAIT_NORMAL:self._set(Phase.WAIT_NORMAL,now,None)
        elif p==ApproachPhase.WAIT_DOCK_EVIDENCE:self._set(Phase.DOCK_READY,now,None)
        elif p==ApproachPhase.DOCKING:
            if self.approach.dock.gate.state==DockState.GRANTED:self._set(Phase.DOCK_GRANTED,now,None)
            else:self.phase=Phase.DOCK_REQUESTED
        elif p==ApproachPhase.COMPLETE:
            self._set(Phase.DOCKED_EVENT,now,15)
        return True

    def authorize_docking(self,o,panel,now):
        if self.phase!=Phase.DOCK_READY or not self._time(now) or not self._valid(o,now,sc=False):return None
        if not isinstance(panel,PanelObservation):self.fail('dock_panel_evidence_missing');return None
        if not self.approach.begin_docking(o.flight,panel,self.cursor,now):self.fail(self.approach.reason);return None
        return self._authorize('request_docking_once',Phase.DOCK_REQUESTED,now,12)

    def _service_observation(self,o,now):
        if not self._valid(o,now,selected=False,allow_docked=True,sc=False):return False
        status=o.flight.status
        if not status['Flags']&FlagsDocked or o.flight.ship.get('status')!='docked':
            return self.fail('service_dock_lost')
        if status.get('GuiFocus') not in (0,5):return self.fail('service_focus_lost')
        if type(status.get('Balance')) is not int or status['Balance']<0:
            return self.fail('service_balance_unverified')
        return True

    def _begin_services(self,o,now):
        if not self._service_observation(o,now):return False
        balance=o.flight.status['Balance']
        try:
            self.service=ServiceGate.after_docked(
                Station(self.target.system.name,self.target.station,self.market),
                self.target.system.address,self._docked_record,self._docked_cursor,balance,
                budget=min(self.service_budget,balance),allow_verified_repair_rounding=self.allow_verified_repair_rounding)
        except (ValueError,TypeError):return self.fail('service_exact_dock_or_advertised_services_unverified')
        for cursor,data in self._post_dock_records:
            self.service.event(cursor,data,now,True)
            if self.service.phase==ServicePhase.FAILED:return self.fail('service_'+self.service.reason)
        self._post_dock_records.clear()
        if self.service.cursor!=self.cursor:return self.fail('service_baseline_cursor_mismatch')
        self._set(Phase.SERVICING,now,None)
        self._mark('servicing_started',now,self.docked_event)
        return True

    def authorize_service(self,o,e,now):
        """One priced quick-service token; caller MUST persist before dispatch.
        Verified already-full is a no-op, recorded in checkpoint; no token."""
        if self.phase!=Phase.SERVICING or not self._time(now):return None
        if self.pending is not None or self.service.phase!=ServicePhase.READY:return None
        if not self._service_observation(o,now):return None
        if not isinstance(e,ServiceEvidence) or not self._fresh(e.captured_at,now) or e.balance!=o.flight.status['Balance'] or e.system!=self.target.system.name or e.station!=self.target.station or e.market_id!=self.market or e.docked is not True or e.foreground is not True or e.cockpit_service_focus is not True:
            self.fail('service_evidence_context_unverified');return None
        action=ORDER[self.service.index]
        send=self.service.begin(e,self.cursor,now)
        if self.service.phase==ServicePhase.FAILED:
            self.fail('service_'+self.service.reason);return None
        if not send:
            if action not in self.service.results or self.service.results[action]['already_full'] is not True:
                self.fail('service_noop_unverified');return None
            self._mark('service_'+action+'_already_full',now,'verified disabled full-state control, zero cost')
            self._finish_services(now)
            return None
        return self._authorize('service_'+action+'_once',Phase.SERVICING,now,self.service.timeout,cost=e.displayed_cost)

    def _observe_services(self,o,now):
        if not self._service_observation(o,now):return False
        g=self.service;balance=o.flight.status['Balance']
        if g.cursor!=self.cursor:return self.fail('service_cursor_mismatch')
        if g.phase==ServicePhase.READY:
            if balance!=g.balance:return self.fail('service_unexpected_balance_change')
            return True
        if g.phase not in (ServicePhase.WAIT_EVENT,ServicePhase.WAIT_BALANCE):
            return self.fail('service_unexpected_phase')
        action=ORDER[g.index]
        if self.pending is None or self.pending.action!='service_'+action+'_once' or self.pending.cost!=g.current_cost:
            return self.fail('service_pending_token_mismatch')
        consumed=g.balance_observed(balance,now,docked=True,foreground=True)
        if g.phase==ServicePhase.FAILED:return self.fail('service_'+g.reason)
        if consumed:
            self.pending=None;self.deadline=None
            self._mark('service_'+action+'_confirmed',now,self._service_event_ids[action]+' + verified balance debit')
            return self._finish_services(now)
        return True

    def _finish_services(self,now):
        if self.service.phase==ServicePhase.COMPLETE:
            if tuple(self.service.results)!=ORDER or self.pending is not None:return self.fail('service_completion_unverified')
            self._mark('services_complete',now,'refuel, repair, restock confirmed or verified already full')
            self._set(Phase.COMPLETE,now)
        return True
