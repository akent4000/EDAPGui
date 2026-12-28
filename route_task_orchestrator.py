"""Event-driven, offline Elite Dangerous route planning/audit composition.

No IO/keys/game process, generic action dispatch, or restore/resume API.
Only a 1-2-hop preplotted route followed by exact station+dock+services
is currently supported. Trade and departure remain explicit blockers.
Caller persists every pending checkpoint before external supervised/runtime action.
"""
from dataclasses import dataclass,asdict,replace
from enum import Enum
from math import isfinite
from copy import deepcopy
import trade_task_orchestrator as trade
from elite_task_plan import Task
from jump_validation_lab import System,JumpGate,DISRUPTING_EVENTS
from jump_runtime_adapter import Evidence,resolve_fuel_bound
from multi_jump_sequence import (AlignmentProof,ClearanceProof,select_remaining_route,
    normalize_route_evidence,validate_unarmed_batch,_contiguous)
from trade_snapshot_adapter import Cursor,Batch,Rejected
from docking_evidence_adapter import Cursor as DockCursor
from departure_task_runtime import Checkpoint as DepartureCheckpoint
from station_task_orchestrator import StationTask,TaskTarget,Phase as StationPhase
from station_task_orchestrator import Observation as StationObservation
from EDAP_data import FlagsInMainShip,FlagsDocked,FlagsSupercruise,FlagsOverHeating,FlagsIsInDanger,FlagsFsdCharging,FlagsFsdJump,FlagsFsdCooldown,Flags2FsdHyperdriveCharging

class Phase(str,Enum):
    JUMP_READY='jump_ready'
    JUMP_PENDING='jump_pending'
    ARRIVAL_CLEARANCE='arrival_clearance'
    STATION_READY='station_ready'
    STATION='station'
    TRADE_READY='trade_ready'
    TRADE_PENDING='trade_pending'
    DEPARTURE_READY='departure_ready'
    DEPARTURE_PREPARED='departure_prepared'
    COMPLETE='complete'
    BLOCKED='blocked'
    UNCERTAIN='uncertain'

TERMINAL={Phase.COMPLETE,Phase.BLOCKED,Phase.UNCERTAIN}

@dataclass(frozen=True)
class Resources:
    captured_at:float
    balance:int
    fuel:float
    ship_id:int

@dataclass(frozen=True)
class JumpToken:
    id:int
    origin:System
    target:System
    cursor:Cursor
    at:float
    mode:str # guarded_runtime or supervised_operator; never executable input

@dataclass(frozen=True)
class Arrival:
    origin:System
    target:System
    event_identity:str
    event_time:int
    mode:str
    clearance:str|None=None

@dataclass(frozen=True)
class DepartureHandoff:
    task_digest:str
    stage_index:int
    committed_trade_event:str
    route_event:str
    target_event:str
    exact_route:tuple
    checkpoint:DepartureCheckpoint
    dispatch_available:bool=False
    automatic_resume:bool=False

class RouteTask:
    def __init__(self,task:Task,locale,*,service_budget=100_000,allow_verified_repair_rounding=False,enable_trade=False,enable_departure=False):
        if not isinstance(task,Task) or task.total<3:raise ValueError('parsed route task required')
        first,station,dock=tuple(task.stage(i) for i in range(3))
        if (first.kind,station.kind,dock.kind)!=('fly_to_system','fly_to_station','dock') or not (first.system==station.system==dock.system and station.station==dock.station and station.market==dock.market):
            raise ValueError('supported segment: fly_to_system, fly_to_station, dock')
        self.task=task;self.locale=locale;self.service_budget=service_budget
        self.allow_verified_repair_rounding=allow_verified_repair_rounding
        self.enable_trade=enable_trade is True;self.trade_task=None;self.trade_commits=[];self._trade_tokens=set();self._trade_event_ids=set()
        self.enable_departure=enable_departure is True;self.departure_handoff=None
        self.phase=Phase.JUMP_READY;self.reason='';self.started=None;self.last_now=None;self.last_wall=None
        self.cursor=None;self.plan=None;self.gate=None;self.loadout=None;self.station=None;self.pending=None
        self.arrivals=[];self._arrival=None;self._ids=set();self.index=0;self.serial=0
        self._clearance_deadline=None;self._last_resources=None;self.supervised_recovery=False
        self._station_cursor_stamp=None

    def checkpoint(self):
        return {'schema_version':1,'task_digest':self.task.digest,'phase':self.phase.value,
            'reason':self.reason,'index':self.index,'total':self.task.total,
            'started':self.started,'cursor':asdict(self.cursor) if self.cursor else None,
            'route':asdict(self.plan) if self.plan else None,
            'pending_jump':asdict(self.pending) if self.pending else None,
            'arrivals':[asdict(a) for a in self.arrivals],
            'unconfirmed_arrival':self._arrival.identity if self._arrival else None,
            'station':self.station.checkpoint() if self.station else None,
            'pending_trade':asdict(self.trade_task) if self.trade_task else None,
            'trade_commits':deepcopy(self.trade_commits),
            'departure_handoff':asdict(self.departure_handoff) if self.departure_handoff else None,
            'supervised_recovery':self.supervised_recovery,
            'all_jumps_guarded_mode':bool(self.arrivals) and all(a.mode=='guarded_runtime' for a in self.arrivals),
            'autonomous_route_verified':False,
            'pending_stages':[asdict(self.task.stage(i)) for i in range(self.index,self.task.total)],
            'automatic_resume':False}

    def stop(self,reason,*,uncertain=False):
        if self.phase not in TERMINAL:
            station_uncertain=self.station is not None and (self.station.pending is not None or self.station.phase in (StationPhase.UNCERTAIN,StationPhase.SCA_ACTIVE,StationPhase.SCA_SHADED,StationPhase.WAIT_EXIT,StationPhase.WAIT_NORMAL,StationPhase.DOCK_REQUESTED,StationPhase.DOCK_GRANTED))
            self.phase=Phase.UNCERTAIN if uncertain or self.pending is not None or self.trade_task is not None or station_uncertain else Phase.BLOCKED
            self.reason=str(reason)
        return False

    def _time(self,now):
        if self.phase in TERMINAL:return False
        if type(now) not in (int,float) or not isfinite(now) or self.last_now is not None and now<self.last_now:return self.stop('invalid_monotonic_clock')
        self.last_now=now
        if self.started is not None and now-self.started>=self.task.max_seconds:return self.stop('route_timeout')
        if self._clearance_deadline is not None and now>=self._clearance_deadline:return self.stop('clearance_timeout')
        return True

    def _resources(self,r,now,*,fuel=None):
        if not isinstance(r,Resources) or type(r.captured_at) not in (float,int) or not isfinite(r.captured_at) or not 0<=now-r.captured_at<=min(.5,self.task.max_age):return self.stop('resource_evidence_stale')
        if type(r.balance) is not int or r.balance<self.task.credit_reserve or type(r.fuel) not in (int,float) or not isfinite(r.fuel) or r.fuel<self.task.min_fuel or r.fuel>self.loadout.fuel_capacity or type(r.ship_id) is not int or r.ship_id!=self.loadout.ship_id:return self.stop('resource_limit_or_ship_changed')
        if fuel is not None and abs(r.fuel-fuel)>.001:return self.stop('resource_fuel_snapshot_disagreement')
        self._last_resources=r
        return True

    def _jump_evidence(self,e,r,now):
        if not isinstance(e,Evidence) or e.loadout!=self.loadout or type(e.observed_at) not in (int,float) or not isfinite(e.observed_at) or not 0<=now-e.observed_at<=min(.5,self.task.max_age):return self.stop('jump_evidence_stale_or_ship_changed')
        if type(e.wall_time) not in (int,float) or not isfinite(e.wall_time) or self.last_wall is not None and e.wall_time<self.last_wall:return self.stop('invalid_wall_clock')
        if not self._resources(r,now,fuel=e.observation.fuel_main):return False
        self.last_wall=e.wall_time
        return True

    def begin(self,e,r,now):
        if self.started is not None or not self._time(now):return False
        try:
            self.plan=select_remaining_route(e,1)
            hops=len(self.plan.remaining)-1
            self.plan=select_remaining_route(e,hops)
            if self.plan.remaining[-1].name!=self.task.stage(0).system:return self.stop('plotted_route_not_exact_task_destination')
            self.loadout=e.loadout;bound=resolve_fuel_bound(e.loadout)
            if not self._jump_evidence(e,r,now):return False
            self.gate=JumpGate(self.plan.remaining,max_fuel_per_jump=bound.value)
            self.cursor=e.cursor;self.started=now
            normalized=normalize_route_evidence(self.plan,e,self.gate)
            fault=self.gate._basic(normalized.observation,pre=True)
            if fault:return self.stop(fault)
            return True
        except (Rejected,ValueError,TypeError,AttributeError) as exc:return self.stop(exc)

    def _untouched(self,e):
        validate_unarmed_batch(self.cursor,e,self.gate.expected)
        if e.cursor.file!=self.cursor.file:raise Rejected('journal_rotated')
        if self.gate.cursor is not None and self.gate.state=='ready':
            decision=self.gate.ingest(e.batch,now=self.last_now,wall_time=e.wall_time)
            if decision.status=='failed':raise Rejected(decision.reason)
        self.cursor=e.cursor

    def authorize_jump(self,e,r,proof,now,*,mode='guarded_runtime'):
        """One bounded jump operation, NOT a key/throttle command.
        Runtime must independently validate and stop its own input. A supervised
        token is observational only; operator acts, not this controller."""
        if self.phase!=Phase.JUMP_READY or not self._time(now) or self.gate is None:return None
        if mode not in ('guarded_runtime','supervised_operator'):self.stop('unknown_jump_mode');return None
        if not self._jump_evidence(e,r,now):return None
        try:
            e=normalize_route_evidence(self.plan,e,self.gate)
            self._untouched(e)
            if not isinstance(proof,AlignmentProof) or proof.target!=self.gate.expected or proof.aligned is not True or proof.unobstructed is not True or not proof.source or not 0<=now-proof.observed_at<=.5:raise Rejected('alignment_or_visibility_unverified')
            obs=replace(e.observation,aligned=True,unobstructed=True)
            if obs.fuel_main-self.gate.max_fuel<self.task.min_fuel:raise Rejected('task_fuel_reserve')
            d=self.gate.arm(obs,self.cursor,now=now,wall_time=e.wall_time)
            if d.status!='authorize_once':raise Rejected(d.reason)
            self.serial+=1;self.pending=JumpToken(self.serial,obs.current,d.target,self.cursor,now,mode)
            self.phase=Phase.JUMP_PENDING
            return self.pending
        except (Rejected,ValueError,TypeError,AttributeError) as exc:self.stop(exc);return None

    def observe_jump(self,token,e,r,now):
        if self.phase!=Phase.JUMP_PENDING or not self._time(now):return False
        if token!=self.pending:return self.stop('jump_token_mismatch')
        if not self._jump_evidence(e,r,now):return False
        try:
            _contiguous(self.cursor,e.batch)
            if e.cursor.file!=self.cursor.file:raise Rejected('journal_rotated')
            e=normalize_route_evidence(self.plan,e,self.gate)
            for record in e.batch.records:
                if record.identity in self._ids:raise Rejected('duplicate_event')
                self._ids.add(record.identity)
                if record.data.get('event') in ('HeatDamage','MarketBuy','MarketSell','ModuleBuy','ShipyardBuy'):raise Rejected('unexpected_'+record.data['event'])
                if record.data.get('event')=='FSDJump':
                    if self._arrival is not None:raise Rejected('duplicate_arrival')
                    self._arrival=record
            self.cursor=e.cursor
            d=self.gate.ingest(e.batch,now=now,wall_time=e.wall_time)
            if d.status=='failed':raise Rejected(d.reason)
            d=self.gate.tick(e.observation,now=now)
            if d.status=='failed':raise Rejected(d.reason)
            if self.gate.state=='arrived':
                d=self.gate.confirm_arrival(e.observation,now=now)
                if d.status=='failed':raise Rejected(d.reason)
                if d.status in ('ready','complete'):
                    if self._arrival is None or System.from_event(self._arrival.data)!=token.target:raise Rejected('arrival_record_not_exact')
                    self.arrivals.append(Arrival(token.origin,token.target,self._arrival.identity,self._arrival.time,token.mode))
                    self.pending=None;self._arrival=None
                    self.phase=Phase.ARRIVAL_CLEARANCE;self._clearance_deadline=now+120
            return True
        except (Rejected,ValueError,TypeError,AttributeError) as exc:return self.stop(exc)

    def confirm_clearance(self,e,r,proof,now):
        """Independent safe/settled forward view, no blind maneuver."""
        if self.phase!=Phase.ARRIVAL_CLEARANCE or not self._time(now):return False
        if not self._jump_evidence(e,r,now):return False
        try:
            e=normalize_route_evidence(self.plan,e,self.gate);_contiguous(self.cursor,e.batch)
            if e.cursor.file!=self.cursor.file or e.batch.pending_line:raise Rejected('journal_discontinuity')
            for record in e.batch.records:
                kind=record.data.get('event')
                if kind in DISRUPTING_EVENTS or kind in ('StartJump','FSDJump','HeatDamage','NavRoute','MarketBuy','MarketSell') or kind=='NavRouteClear' and self.gate.state!='complete':raise Rejected('unexpected_post_arrival_'+kind)
                if kind=='FSDTarget' and System.from_event(record.data,'Name')!=self.gate.expected:raise Rejected('post_arrival_target_changed')
            if self.gate.state=='ready':
                d=self.gate.ingest(e.batch,now=now,wall_time=e.wall_time)
                if d.status=='failed':raise Rejected(d.reason)
            self.cursor=e.cursor;obs=e.observation
            if (not isinstance(proof,ClearanceProof) or proof.current!=self.arrivals[-1].target or proof.safe is not True or proof.obstructed is not False or not proof.source or not 0<=now-proof.observed_at<=.5 or obs.current!=proof.current):raise Rejected('clearance_unverified')
            fault=self.gate._basic(obs,pre=False)
            if fault or obs.flags&(FlagsFsdCharging|FlagsFsdJump|FlagsFsdCooldown) or obs.flags2&Flags2FsdHyperdriveCharging:raise Rejected(fault or 'fsd_not_settled')
            if self.gate.state=='ready' and (obs.target!=self.gate.expected or not e.ready_baseline):raise Rejected('next_target_unverified')
            self.arrivals[-1]=replace(self.arrivals[-1],clearance=proof.source)
            self._clearance_deadline=None
            if self.gate.state=='complete':
                self.index=1;self.phase=Phase.STATION_READY
            else:self.phase=Phase.JUMP_READY
            return True
        except (Rejected,ValueError,TypeError,AttributeError) as exc:return self.stop(exc)

    def _station_resources(self,o,r,now):
        if not isinstance(r,Resources) or not isinstance(o,StationObservation) or o.current!=self.plan.remaining[-1] or o.flight.foreground is not True or not 0<=now-o.flight.captured_at<=min(.5,self.task.max_age):return self.stop('station_evidence_stale_or_wrong_system')
        s=o.flight.status
        # Caller must independently supply raw Balance + normalized FuelMain
        # from a single Status read, not cached StatusParser.balance.
        if r.balance!=s.get('Balance') or r.fuel!=s.get('FuelMain'):return self.stop('station_resource_snapshot_disagreement')
        return self._resources(r,now)

    def enter_station(self,o,r,batch,now):
        if self.phase!=Phase.STATION_READY or not self._time(now) or not self._station_resources(o,r,now):return False
        try:
            _contiguous(self.cursor,batch)
            if batch.cursor.file!=self.cursor.file or batch.pending_line:raise Rejected('journal_discontinuity')
            # No intervening flight or trading; expected local target selection
            # may occur through native UI and is independently proven by StationTask.
            for rec in batch.records:
                if rec.data.get('event') in DISRUPTING_EVENTS|{'StartJump','FSDJump','HeatDamage','MarketBuy','MarketSell'}:raise Rejected('unexpected_station_baseline_event')
            self.cursor=batch.cursor
            stage=self.task.stage(1)
            self.station=StationTask(TaskTarget(o.current,stage.station,None,stage.market),self.locale,
                max_seconds=min(3600,self.task.max_seconds-(now-self.started)),
                service_budget=min(self.service_budget,r.balance-self.task.credit_reserve),
                allow_verified_repair_rounding=self.allow_verified_repair_rounding)
            if not self.station.begin(o,DockCursor(self.cursor.file,self.cursor.sequence),now,baseline_complete=True):raise Rejected(self.station.reason)
            self.phase=Phase.STATION
            return True
        except (Rejected,ValueError,TypeError,AttributeError) as exc:return self.stop(exc)

    def _station_batch(self,batch,now,foreground):
        """Require complete fresh journal-tail poll before every stage authorization."""
        if not isinstance(batch,Batch):return self.stop('station_journal_poll_required')
        try:
            _contiguous(self.cursor,batch)
            if batch.cursor.file!=self.cursor.file or batch.pending_line:raise Rejected('journal_discontinuity')
            for rec in batch.records:
                if rec.identity in self._ids:raise Rejected('duplicate_event')
                if self._station_cursor_stamp is not None and rec.time<self._station_cursor_stamp:raise Rejected('station_event_time_reversed')
                self._station_cursor_stamp=rec.time;self._ids.add(rec.identity)
                if not self.station.event(DockCursor(rec.file,rec.sequence),rec.data,now,foreground):raise Rejected(self.station.reason)
            self.cursor=batch.cursor
            return True
        except (Rejected,ValueError,TypeError,AttributeError) as exc:return self.stop(exc)

    def observe_station(self,o,r,batch,now,warning=None):
        if self.phase!=Phase.STATION or not self._time(now) or not self._station_resources(o,r,now):return False
        if not self._station_batch(batch,now,o.flight.foreground):return False
        try:
            if not self.station.observe(o,now,warning):raise Rejected(self.station.reason)
            self._sync_station()
            return self.phase not in (Phase.BLOCKED,Phase.UNCERTAIN)
        except (Rejected,ValueError,TypeError,AttributeError) as exc:return self.stop(exc)

    def _sync_station(self):
        if self.station.recovery_count:self.supervised_recovery=True
        if self.station.phase in (StationPhase.BLOCKED,StationPhase.UNCERTAIN):
            self.stop(self.station.reason,uncertain=self.station.phase==StationPhase.UNCERTAIN)
        if self.phase!=Phase.STATION:return
        if self.station.drop_event and self.station.exit_event:self.index=max(self.index,2)
        if self.station.ready_for_next_stage:
            self.index=3
            if self.index==self.task.total:self.phase=Phase.COMPLETE
            else:self._next_stage()

    def _station_action(self,fn,o,r,now,*args,batch=None):
        if self.phase!=Phase.STATION or not self._time(now) or not self._station_resources(o,r,now):return None
        if not self._station_batch(batch,now,o.flight.foreground):return None
        try:
            result=fn(o,*args,now)
            self._sync_station();return result
        except (Rejected,ValueError,TypeError,AttributeError) as exc:self.stop(exc);return None

    # Explicit, typed forwarding only; no generic command names or dispatcher.
    def authorize_selection(self,o,r,menu,now,*,batch=None):return self._station_action(self.station.authorize_selection,o,r,now,menu,batch=batch) if self.station else None
    def authorize_sca_arm(self,o,r,menu,now,*,batch=None):return self._station_action(self.station.authorize_sca_arm,o,r,now,menu,batch=batch) if self.station else None
    def adopt_existing_armed(self,o,r,proof,now,*,batch=None):return self._station_action(self.station.adopt_existing_armed,o,r,now,proof,batch=batch) if self.station else None
    def authorize_alignment(self,o,r,now,*,batch=None):return self._station_action(self.station.authorize_alignment,o,r,now,batch=batch) if self.station else None
    def authorize_docking(self,o,r,panel,now,*,batch=None):return self._station_action(self.station.authorize_docking,o,r,now,panel,batch=batch) if self.station else None
    def authorize_service(self,o,r,e,now,*,batch=None):
        if type(getattr(e,'displayed_cost',None)) is int and isinstance(r,Resources) and e.displayed_cost>r.balance-self.task.credit_reserve:
            self.stop('service_credit_reserve');return None
        return self._station_action(self.station.authorize_service,o,r,now,e,batch=batch) if self.station else None
    def begin_recovery(self,o,r,warning,now,*,batch=None):return self._station_action(self.station.begin_recovery,o,r,now,warning,batch=batch) if self.station else None
    def observe_recovery(self,o,r,warning,now,*,completed_supervised_step=False,batch=None):
        if self.phase!=Phase.STATION or not self._time(now) or not self._station_resources(o,r,now):return False
        if not self._station_batch(batch,now,o.flight.foreground):return False
        result=self.station.observe_recovery(o,warning,now,completed_supervised_step=completed_supervised_step)
        self._sync_station();return result
    def confirm_selection(self,token,o,r,now,*,batch=None):return self._station_action(lambda x,t:self.station.confirm_selection(token,x,t),o,r,now,batch=batch)
    def confirm_sca_armed(self,token,o,r,proof,now,*,batch=None):return self._station_action(lambda x,p,t:self.station.confirm_sca_armed(token,x,p,t),o,r,now,proof,batch=batch)
    def confirm_alignment(self,token,o,r,result,now,*,batch=None):return self._station_action(lambda x,q,t:self.station.confirm_alignment(token,x,q,t),o,r,now,result,batch=batch)


    def _next_stage(self):
        if self.index==self.task.total:self.phase=Phase.COMPLETE;return
        stage=self.task.stage(self.index)
        if self.enable_trade and stage.kind in ('buy','sell') and (stage.system,stage.station,stage.market)==(
                self.station.target.system.name,self.station.target.station,self.station.market):
            self.phase=Phase.TRADE_READY
        elif (self.enable_departure and stage.kind=='fly_to_system' and self.station is not None
              and self.station.ready_for_next_stage and self.trade_commits
              and self.trade_commits[-1]['index']==self.index-1 and self.index+2<self.task.total):
            nxt,stn,dock=(self.task.stage(self.index+i) for i in range(3))
            if ((nxt.kind,stn.kind,dock.kind)==('fly_to_system','fly_to_station','dock')
                    and nxt.system!=self.station.target.system.name and nxt.system==stn.system==dock.system
                    and stn.station==dock.station and stn.market==dock.market):
                self.phase=Phase.DEPARTURE_READY
            else:self.stop('unsupported_next_departure_segment')
        else:self.stop('trade_or_departure_runtime_not_integrated')

    def prepare_departure(self,session,tail,map_result,raw_route,view,launch_proof,r,now,*,wall_time):
        """Prepared-only continuation contract. Never claim, dispatch or resume a
        launch. External durable CAS and a dedicated runtime remain required.
        Only an exact committed trade and completed servicing can reach here."""
        from departure_task_runtime import DepartureTarget, View,prepare,read_baseline
        from map_text_route_adapter import RouteResult,Phase as MapPhase
        from trade_snapshot_adapter import timestamp
        if self.phase!=Phase.DEPARTURE_READY or not self._time(now):return None
        try:
            if self.station is None or not self.station.ready_for_next_stage or self.trade_task is not None or not self.trade_commits:raise Rejected('departure requires completed station/trade')
            commit=self.trade_commits[-1];done=commit['task'];event=done['event_id']
            if (commit['index']!=self.index-1 or done['phase']!=trade.Phase.COMMITTED or not event
                    or event not in self._trade_event_ids or done['actual_quantity']!=self.task.stage(self.index-1).amount
                    or commit['cursor']!=asdict(self.cursor)):raise Rejected('exact completed trade receipt missing')
            if type(wall_time) not in (int,float) or not isfinite(wall_time) or wall_time<self.last_wall:raise Rejected('departure wall clock invalid')
            _contiguous(self.cursor,tail)
            if (tail.pending_line or tail.capped or tail.cursor.file!=self.cursor.file or session.cursor!=tail.cursor
                    or session.pending_line or session.capped or tuple(rec for rec in session.records if rec.sequence>self.cursor.sequence)!=tail.records):
                raise Rejected('departure journal tail/session mismatch')
            forbidden=DISRUPTING_EVENTS|{'StartJump','FSDJump','HeatDamage','MarketBuy','MarketSell','RefuelAll','RepairAll','BuyAmmo','ModuleBuy','RestockVehicle','BuyDrones','Loadout'}
            if any(rec.data.get('event') in forbidden or 'Cost' in rec.data for rec in tail.records):raise Rejected('intervening transaction/flight before departure')
            previous=self.task.stage(self.index-1)
            commits=[rec for rec in session.records if rec.identity==event]
            if len(commits)!=1 or commits[0].data.get('event')!=('MarketBuy' if previous.kind=='buy' else 'MarketSell') or commits[0].data.get('Type')!=previous.commodity or commits[0].data.get('Count')!=previous.amount or commits[0].data.get('MarketID')!=previous.market:
                raise Rejected('trade journal receipt changed')
            stage=self.task.stage(self.index);current=self.station.target.system
            if (not isinstance(map_result,RouteResult) or map_result.phase!=MapPhase.READY
                    or map_result.cursor!=tail.cursor or len(map_result.route)!=2
                    or map_result.route[0]!=current or map_result.route[-1]!=map_result.next_system
                    or map_result.next_system.name!=stage.system or map_result.next_system==current):
                raise Rejected('exact direct map route confirmation missing')
            target=map_result.next_system
            route_records=[rec for rec in tail.records if rec.identity==map_result.route_event and rec.data.get('event')=='NavRoute']
            target_records=[rec for rec in tail.records if rec.identity==map_result.target_event and rec.data.get('event')=='FSDTarget']
            if len(route_records)!=1 or len(target_records)!=1 or System.from_event(target_records[0].data,'Name')!=target:
                raise Rejected('exact route/target event receipts missing')
            if any(rec.sequence>route_records[0].sequence and rec.data.get('event') in ('NavRoute','NavRouteClear') for rec in tail.records):raise Rejected('route changed after confirmation')
            if any(rec.sequence>target_records[0].sequence and rec.data.get('event')=='FSDTarget' for rec in tail.records):raise Rejected('target changed after confirmation')
            if raw_route.get('event')!='NavRoute' or tuple(System.from_event(x) for x in raw_route.get('Route',()))!=(current,target) or timestamp(raw_route.get('timestamp'))!=route_records[0].time:
                raise Rejected('independent exact raw route mismatch')
            if not isinstance(view,View) or view.cursor!=tail.cursor or view.current!=current or view.ship_id!=self.loadout.ship_id:raise Rejected('departure view identity mismatch')
            s=view.status;dst=s.get('Destination') or {};fuel=s.get('Fuel') or {}
            if (type(dst.get('Body')) is not int or dst['Body']!=0 or dst.get('System')!=target.address or dst.get('Name')!=target.name
                    or timestamp(s.get('timestamp'))<max(route_records[0].time,target_records[0].time)):
                raise Rejected('current exact selected departure target missing')
            prior=self._last_resources
            if not isinstance(r,Resources) or r.balance!=s.get('Balance') or r.fuel!=fuel.get('FuelMain') or prior is None or r.balance!=prior.balance or abs(r.fuel-prior.fuel)>.001:
                raise Rejected('departure resource snapshot changed')
            if not self._resources(r,now):return None
            b=read_baseline(DepartureTarget(current,self.station.target.station,self.station.market,self.loadout.ship_id,self.loadout.ship.casefold(),target),stage,session)
            docks=[rec for rec in session.records if rec.file==self.station._docked_cursor.generation and rec.sequence==self.station._docked_cursor.sequence]
            if len(docks)!=1 or docks[0].data!=self.station._docked_record or b.location_event!=docks[0].identity:
                raise Rejected('departure dock does not match completed station receipt')
            prepared=prepare(b,view,launch_proof,now,wall_time=wall_time)
            self.departure_handoff=DepartureHandoff(self.task.digest,self.index,event,map_result.route_event,map_result.target_event,(current,target),prepared)
            self.cursor=tail.cursor;self.last_wall=wall_time;self.phase=Phase.DEPARTURE_PREPARED
            self.reason='prepared-only departure; durable runtime dispatch not integrated'
            return self.departure_handoff
        except (Rejected,ValueError,TypeError,AttributeError,KeyError) as exc:self.stop(exc);return None

    def _trade_context(self,status,r,now,foreground):
        if foreground is not True or not isinstance(status,dict):return self.stop('trade_foreground_unverified')
        flags=status.get('Flags');flags2=status.get('Flags2');fuel=status.get('Fuel')
        if type(flags) is not int or type(flags2) is not int or min(flags,flags2)<0 or not flags&FlagsDocked or not flags&FlagsInMainShip or flags&(FlagsSupercruise|FlagsOverHeating|FlagsIsInDanger|FlagsFsdCharging|FlagsFsdJump) or flags2&Flags2FsdHyperdriveCharging or status.get('GuiFocus')!=5:return self.stop('trade_dock_or_market_focus_unverified')
        if not isinstance(fuel,dict) or not isinstance(r,Resources) or r.balance!=status.get('Balance') or r.fuel!=fuel.get('FuelMain'):return self.stop('trade_resource_snapshot_disagreement')
        return self._resources(r,now)

    def authorize_trade(self,e,r,batch,now,*,wall_time,foreground):
        """Opt-in immutable trade claim. Caller must CAS-persist entire route
        checkpoint BEFORE a single independently verified UI submission.
        No actual trade runtime provided. Wall time is epoch for market/journal;
        now is monotonic for route bounds, proof capture resources."""
        if self.phase!=Phase.TRADE_READY or not self._time(now):return None
        before_balance=self._last_resources.balance if self._last_resources else None
        if not self.station.ready_for_next_stage or not isinstance(e,trade.Evidence) or not self._trade_context(e.status_json,r,now,foreground):
            self.stop('trade_service_or_context_unverified');return None
        try:
            if type(wall_time) not in (int,float) or not isfinite(wall_time) or wall_time<self.last_wall:raise Rejected('trade_wall_clock_invalid')
            _contiguous(self.cursor,batch)
            if batch.pending_line or batch.cursor.file!=self.cursor.file or batch.cursor!=e.cursor:raise Rejected('trade_journal_baseline_incomplete')
            if r.balance!=before_balance:raise Rejected('unexpected_balance_change_before_trade')
            if e.market_record not in batch.records:raise Rejected('fresh_market_open_record_required')
            # Only benign UI/menu/market observations between completed stages.
            forbidden=DISRUPTING_EVENTS|{'StartJump','FSDJump','HeatDamage','MarketBuy','MarketSell','RefuelAll','RepairAll','BuyAmmo','ModuleBuy','RestockVehicle','BuyDrones'}
            if any(rec.data.get('event') in forbidden or 'Cost' in rec.data for rec in batch.records):raise Rejected('unexpected_transaction_or_departure_before_trade')
            d=e.dock_record
            if (d.file,d.sequence)!=(self.station._docked_cursor.generation,self.station._docked_cursor.sequence) or d.data!=self.station._docked_record:raise Rejected('trade_dock_checkpoint_mismatch')
            if e.context.ship_id!=self.loadout.ship_id:raise Rejected('trade_ship_changed')
            stage=self.task.stage(self.index)
            order=trade.Order(self.task.digest[:32]+':'+str(self.index),stage.system,stage.station,stage.market,stage.kind,stage.commodity,stage.amount,stage.unit_price,stage.budget if stage.kind=='buy' else 0,self.task.credit_reserve)
            prepared=trade.prepare(order,e,wall_time,max_age=self.task.max_age)
            claimed=trade.claim(prepared,e,wall_time,consumed_tokens=frozenset(self._trade_tokens))
            self.cursor=batch.cursor;self.last_wall=wall_time
            self.trade_task=deepcopy(claimed);self._trade_tokens.add(claimed.token);self.phase=Phase.TRADE_PENDING
            return deepcopy(claimed)
        except (Rejected,ValueError,TypeError,AttributeError) as exc:self.stop(exc);return None

    def observe_trade(self,token,r,batch,status,cargo,now,*,wall_time,foreground):
        """Read repeatedly from ORIGINAL claimed baseline; no retry on WAIT.
        Advance index only after exact committed trade plus balance/cargo."""
        if self.phase!=Phase.TRADE_PENDING or not self._time(now):return False
        if self.trade_task is None or token!=self.trade_task.token:return self.stop('trade_token_mismatch')
        if not self._trade_context(status,r,now,foreground):return False
        try:
            if type(wall_time) not in (int,float) or not isfinite(wall_time) or wall_time<self.last_wall:raise Rejected('trade_wall_clock_invalid')
            self.last_wall=wall_time
            _contiguous(self.trade_task.baseline,batch)
            if any(rec.data.get('event') in ('RefuelAll','RepairAll','BuyAmmo','HeatDamage','ModuleBuy','RestockVehicle','BuyDrones','StartJump','Interdicted') or 'Cost' in rec.data for rec in batch.records):raise Rejected('unexpected_trade_concurrent_transaction')
            result=trade.observe(self.trade_task,batch,status,cargo,wall_time,seen_events=frozenset(self._trade_event_ids))
            self.trade_task=result
            if result.phase==trade.Phase.BLOCKED:return self.stop(result.detail)
            if result.phase!=trade.Phase.COMMITTED:return True
            if result.actual_quantity!=self.task.stage(self.index).amount or not result.event_id or result.event_id in self._trade_event_ids:raise Rejected('trade_commit_not_exact')
            self.trade_commits.append({'index':self.index,'task':asdict(result),'cursor':asdict(batch.cursor)})
            self._trade_event_ids.add(result.event_id);self.cursor=batch.cursor
            self.trade_task=None;self.index+=1;self._next_stage()
            return self.phase not in (Phase.BLOCKED,Phase.UNCERTAIN)
        except (Rejected,ValueError,TypeError,AttributeError) as exc:return self.stop(exc)
