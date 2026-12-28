"""Pure synthetic Elite Dangerous double-star thermal recovery review FSM.

No input, capture, game adapter, live authorization or automatic resume. The
simulator's complete hazard/path proof is not available from HUD disk pixels.
Only review requests are returned; an independent simulator receipt is required.
"""
from dataclasses import dataclass
from enum import Enum
from math import isfinite
from EDAP_data import (FlagsDocked,FlagsLanded,FlagsSupercruise,FlagsFlightAssistOff,
    FlagsInMainShip,FlagsFsdJump,FlagsFsdCharging,FlagsFsdCooldown,FlagsFsdMassLocked,FlagsOverHeating,FlagsLowFuel,
    FlagsIsInDanger,FlagsBeingInterdicted,FlagsSilentRunning,FlagsScoopingFuel,
    Flags2FsdHyperdriveCharging,Flags2FsdScoActive,Flags2SupercruiseAssistActive,
    Flags2OnFoot,Flags2InTaxi,Flags2InMulticrew,Flags2TelepresenceMulticrew,Flags2PhysicalMulticrew)
from star_disk_candidate import Diagnostic


class Phase(str,Enum):
    OBSERVE='observe_fresh_thermal_trend'
    SURVEY='survey_no_safe_exit_proof'
    REVIEW_TURN='synthetic_turn_review'
    REVIEW_MOVE='synthetic_displacement_review'
    REVIEW_SINK='synthetic_heat_sink_review'
    PENDING='wait_for_independent_receipt'
    COOLING='observe_cooling'
    READY='manual_route_revalidation_required'
    STOP='stopped_fail_closed'


@dataclass(frozen=True)
class Slot:
    name:str
    item:str
    on:bool
    health:float
    clip:int
    hopper:int

@dataclass(frozen=True)
class Ammo:
    ship_id:int
    time:float
    slots:tuple
    source:str='journal_loadout'

@dataclass(frozen=True)
class Event:
    sequence:int
    time:float
    kind:str
    ammo:Ammo|None=None

@dataclass(frozen=True)
class Batch:
    begin:int
    end:int
    events:tuple=()
    complete:bool=True
    rotated:bool=False

@dataclass(frozen=True)
class Exit:
    label:str
    clearances:tuple  # (hazard_id, positive modeled angular margin); synthetic only
    path_verified:bool
    source:str='synthetic_world_model'

@dataclass(frozen=True)
class Observation:
    frame_id:str
    time:float
    status_time:float
    arrival_id:str
    ship_id:int
    system:int
    flags:int
    flags2:int
    focus:int
    foreground:bool
    manual_takeover:bool
    hud_visible:bool
    heat:float|None
    heat_confidence:float
    heat_verified:bool
    hull:float
    disk:Diagnostic
    hazards:tuple=()
    hazards_complete:bool=False
    exits:tuple=()
    heading_aligned:bool=False
    settled:bool=False
    throttle_zero_verified:bool=False

@dataclass(frozen=True)
class Receipt:
    request_id:str
    kind:str
    before_frame:str
    after_frame:str
    time:float
    supervised:bool
    independent_verified:bool

@dataclass(frozen=True)
class Decision:
    phase:Phase
    reason:str
    request_id:str|None=None
    exit_label:str|None=None
    heat_rate:float|None=None
    live_authorized:bool=False
    automatic_resume:bool=False


def finite(x):return type(x) in (float,int) and isfinite(x)

def valid_ammo(a,ship,now):
    if not isinstance(a,Ammo) or a.source!='journal_loadout' or a.ship_id!=ship or not finite(a.time) or not 0<=now-a.time<=2 or not a.slots:return False
    if len({s.name for s in a.slots})!=len(a.slots):return False
    return all(isinstance(s,Slot) and s.name and 'heatsinklauncher' in s.item.casefold() and type(s.on) is bool and finite(s.health) and 0<=s.health<=1 and type(s.clip) is int and s.clip>=0 and type(s.hopper) is int and s.hopper>=0 for s in a.slots)

def ready_ammo(a):return sum(s.clip+s.hopper for s in a.slots if s.on and s.health>.5)
def loaded_ammo(a):return any(s.clip>0 for s in a.slots if s.on and s.health>.5)

def exact_single_spend(before,after):
    if before.ship_id!=after.ship_id or len(before.slots)!=len(after.slots):return False
    b={s.name:s for s in before.slots};a={s.name:s for s in after.slots}
    if set(a)!=set(b):return False
    deltas=[]
    for k in b:
        x,y=b[k],a[k]
        if (x.item,x.on,x.health)!=(y.item,y.on,y.health):return False
        delta=x.clip+x.hopper-y.clip-y.hopper
        if delta not in (0,1) or delta and not(x.on and x.health>.5):return False
        deltas.append(delta)
    return sum(deltas)==1

def choose_exit(o):
    """Maximize *minimum* certified margin over all known hazards, never image darkness."""
    if o.hazards_complete is not True or not isinstance(o.hazards,tuple) or len(o.hazards)<2:return None
    if len(set(o.hazards))!=len(o.hazards) or not all(isinstance(x,str) and x for x in o.hazards):return None
    if not isinstance(o.disk,Diagnostic) or o.disk.clearance_proven is not False:return None
    # Disk component count is merely positive observation; it is not complete
    # hazard count (merged/clipped disks and cross-mask duplicates are possible).
    if not any(x.kind in ('warm_brilliant_disk','magenta_disk_candidate') for x in o.disk.components):return None
    candidates=[];names=set()
    for e in o.exits:
        if not isinstance(e,Exit) or not e.label or e.label in names:return None
        names.add(e.label)
        if e.path_verified is not True or e.source!='synthetic_world_model':continue
        ids=[x[0] for x in e.clearances]
        if len(set(ids))!=len(ids) or set(ids)!=set(o.hazards):continue
        if not all(finite(v) and v>=10 for _,v in e.clearances):continue
        candidates.append((min(v for _,v in e.clearances),e.label))
    candidates.sort(reverse=True)
    # Treat indistinguishable modeled alternatives as ambiguous.
    if not candidates or len(candidates)>1 and candidates[0][0]-candidates[1][0]<2:return None
    return candidates[0][1]


class DoubleStarFSM:
    """Synthetic review/receipt protocol; no callable movement or sink action."""
    def __init__(self,arrival_id,ship_id,system,started,cursor,*,deadline=20):
        if not arrival_id or type(ship_id) is not int or ship_id<=0 or type(system) is not int or system<=0 or not finite(started) or type(cursor) is not int or cursor<0 or not finite(deadline) or not 0<deadline<=30:raise ValueError('invalid synthetic baseline')
        self.arrival,self.ship,self.system,self.started,self.cursor=arrival_id,ship_id,system,started,cursor
        self.deadline=started+deadline;self.last_time=started;self.last_wall=started;self.last_event_time=started
        self.frames=set();self.samples=[];self.last_exit=None;self.exit_streak=0;self.last_hull=None
        self.ammo=None;self.pending=None;self.turns=0;self.moves=0;self.sinks=0;self.request_counter=0
        self.warning=False;self.stopped=False;self.ready=False;self.displacement=False;self.sink_confirmed=False;self.cooled=0

    def stop(self,reason):self.stopped=True;self.pending=None;return Decision(Phase.STOP,reason)

    def decision(self,phase,reason,rate=None):return Decision(phase,reason,heat_rate=rate)

    def request(self,kind,o,now,exit_label=None):
        self.request_counter+=1;rid=f'{self.arrival}:{self.request_counter}:{kind}'
        self.pending=(rid,kind,o.frame_id,now,exit_label,self.ammo if kind=='sink' else None)
        if kind=='turn':self.turns+=1
        elif kind=='move':self.moves+=1
        else:self.sinks+=1
        return Decision({'turn':Phase.REVIEW_TURN,'move':Phase.REVIEW_MOVE,'sink':Phase.REVIEW_SINK}[kind],'synthetic review only; independent receipt required',rid,exit_label)

    def _batch(self,batch,now):
        if not isinstance(batch,Batch) or batch.complete is not True or batch.rotated is not False or batch.begin!=self.cursor or batch.end!=batch.begin+len(batch.events):raise ValueError('journal_gap_rotation_or_incomplete')
        ammo_events=[]
        for i,event in enumerate(batch.events,1):
            if not isinstance(event,Event) or event.sequence!=self.cursor+i or not finite(event.time) or not self.last_event_time<=event.time<=now:raise ValueError('journal_order_or_time')
            self.last_event_time=event.time
            if event.kind in ('HeatDamage','HullDamage','Died','Shutdown','LoadGame','Location','FSDJump','StartJump','SupercruiseExit','Docked','Interdicted','Interdiction','ModuleBuy','ModuleSell','ModuleSwap','ShipyardSwap','Synthesis','RestockVehicle','Restock','BuyAmmo','Resupply','Repair','RepairAll','NavRouteClear','FSDTarget'):raise ValueError('unexpected_event:'+event.kind)
            if event.kind=='HeatWarning':self.warning=True
            if event.kind=='Loadout':
                if not valid_ammo(event.ammo,self.ship,now) or event.ammo.time!=event.time:raise ValueError('fresh_exact_loadout_unverified')
                ammo_events.append(event.ammo)
        self.cursor=batch.end
        if len(ammo_events)>1:raise ValueError('ambiguous_multiple_loadouts')
        return ammo_events[0] if ammo_events else None

    def evaluate(self,o,batch,now,receipt=None):
        if self.stopped:return Decision(Phase.STOP,'stop_latched')
        if self.ready:return Decision(Phase.READY,'manual_revalidation_latched')
        try:
            if not finite(now) or not self.last_wall<=now<=self.deadline:raise ValueError('deadline_or_clock')
            if not isinstance(o,Observation) or o.arrival_id!=self.arrival or o.ship_id!=self.ship or o.system!=self.system:raise ValueError('arrival_ship_system_changed')
            if o.foreground is not True or o.manual_takeover is not False or o.flags2&Flags2SupercruiseAssistActive:raise ValueError('manual_native_or_foreground_takeover')
            if not isinstance(o.frame_id,str) or not o.frame_id or o.frame_id in self.frames or not finite(o.time) or not self.last_time<o.time<=now or now-o.time>.5 or not finite(o.status_time) or not self.started<=o.status_time<=now or now-o.status_time>1.5:raise ValueError('stale_duplicate_or_reordered')
            if type(o.flags) is not int or type(o.flags2) is not int or min(o.flags,o.flags2)<0 or type(o.focus) is not int or o.focus!=0 or not o.flags&FlagsInMainShip or not o.flags&FlagsSupercruise or o.flags&(FlagsDocked|FlagsLanded|FlagsFlightAssistOff|FlagsFsdJump|FlagsFsdCharging|FlagsLowFuel|FlagsIsInDanger|FlagsBeingInterdicted|FlagsSilentRunning|FlagsScoopingFuel) or o.flags2&(Flags2FsdHyperdriveCharging|Flags2FsdScoActive|Flags2OnFoot|Flags2InTaxi|Flags2InMulticrew|Flags2TelepresenceMulticrew|Flags2PhysicalMulticrew):raise ValueError('unsafe_game_context')
            if o.hud_visible is not True or o.heat_verified is not True or not finite(o.heat) or not 0<=o.heat<=300 or not finite(o.heat_confidence) or not .9<=o.heat_confidence<=1 or not finite(o.hull) or not 0<o.hull<=100:raise ValueError('numeric_HUD_heat_or_hull_unverified')
            if self.last_hull is not None and o.hull<self.last_hull:raise ValueError('hull_loss')
            self.last_hull=o.hull;self.frames.add(o.frame_id);self.last_time=o.time;self.last_wall=now
            incoming=self._batch(batch,now)
            if self.samples and not .2<=o.time-self.samples[-1][0]<=1.5:self.samples=[];self.exit_streak=0
            self.samples=(self.samples+[(o.time,o.heat)])[-3:]
            rate=None if len(self.samples)<3 else (self.samples[-1][1]-self.samples[0][1])/(self.samples[-1][0]-self.samples[0][0])
            rising=rate is not None and rate>=1 and all(a[1]<=b[1] for a,b in zip(self.samples,self.samples[1:]))
            urgent=rising and (o.heat>=95 or o.heat>=85 and rate>=4 and o.heat+2*rate>=100)
            if self.pending:
                rid,kind,before,requested,label,ammo_before=self.pending
                if kind=='sink':
                    if incoming is not None:
                        if incoming.time<=requested or not exact_single_spend(ammo_before,incoming):raise ValueError('sink_spend_not_exactly_one')
                        self.ammo=incoming;self.sink_confirmed=True;self.pending=None;self.samples=[(o.time,o.heat)];self.exit_streak=0
                        return self.decision(Phase.COOLING,'exact fresh journal ammo decrement; verify heat response')
                    if receipt is not None:raise ValueError('generic_receipt_cannot_confirm_sink')
                elif urgent or o.flags&(FlagsOverHeating|FlagsFsdCooldown|FlagsFsdMassLocked) or self.warning:raise ValueError('heat_or_fsd_emergency_during_pending_motion_manual_takeover')
                elif incoming is not None:raise ValueError('unexpected_loadout_during_motion_review')
                elif receipt is not None:
                    if not isinstance(receipt,Receipt) or receipt.request_id!=rid or receipt.kind!=kind or receipt.before_frame!=before or receipt.after_frame!=o.frame_id or receipt.supervised is not True or receipt.independent_verified is not True or not finite(receipt.time) or not requested<receipt.time<=o.time or o.settled is not True or o.throttle_zero_verified is not True:raise ValueError('motion_receipt_unverified')
                    if kind=='move':self.displacement=True
                    self.pending=None;self.exit_streak=0
                    return self.decision(Phase.COOLING if kind=='move' else Phase.OBSERVE,'simulated motion receipt verified; reacquire fresh exit')
                if now-requested>2:raise ValueError('receipt_timeout_no_retry')
                return self.decision(Phase.PENDING,'no repeated action while awaiting exact receipt',rate)
            if receipt is not None:raise ValueError('unexpected_receipt')
            if incoming is not None:self.ammo=incoming
            if urgent:
                if self.sinks or not valid_ammo(self.ammo,self.ship,now) or not loaded_ammo(self.ammo) or ready_ammo(self.ammo)<2:raise ValueError('no_fresh_loaded_sink_inventory_or_reserve_or_budget')
                return self.request('sink',o,now)
            if self.sink_confirmed:
                # After verified use, do not automatically steer or spend again.
                # Only observe cooling; any fresh acute rise requires manual takeover.
                if o.flags&FlagsOverHeating or o.heat>=95:raise ValueError('ongoing_acute_heat_after_spend_manual_takeover')
                if rate is not None and o.heat<=60 and rate<=0:
                    self.cooled+=1
                    if self.cooled>=2:self.ready=True;return self.decision(Phase.READY,'verified cooling after journal-confirmed sink; manual revalidation',rate)
                else:self.cooled=0
                return self.decision(Phase.COOLING,'monitor sink thermal response; no movement or repeat',rate)
            if o.flags&FlagsOverHeating or self.warning or o.heat>=95:raise ValueError('heat_emergency_without_verified_sink_need_manual')
            if self.displacement and rate is not None and o.heat<=60 and rate<=0:
                self.cooled+=1
                if self.cooled>=2:self.ready=True;return self.decision(Phase.READY,'verified cooling after supervised displacement; no automatic resume',rate)
                return self.decision(Phase.COOLING,'need second cooled observation',rate)
            self.cooled=0
            if self.displacement:return self.decision(Phase.COOLING,'observe thermal response; no repeated acceleration',rate)
            if len(self.samples)<3:return self.decision(Phase.OBSERVE,'gather independent numeric heat trend',rate)
            if o.flags&(FlagsFsdCooldown|FlagsFsdMassLocked):return self.decision(Phase.SURVEY,'FSD cooldown/masslock: no movement review',rate)
            if o.heat>=85:return self.decision(Phase.SURVEY,'hot but sink necessity unconfirmed; no motion review',rate)
            option=choose_exit(o)
            if option is None:self.exit_streak=0;self.last_exit=None;return self.decision(Phase.SURVEY,'darkness or disk absence is not certified exit',rate)
            key=(option,tuple(sorted(o.hazards)));self.exit_streak=self.exit_streak+1 if self.last_exit==key else 1;self.last_exit=key
            if self.exit_streak<2 or o.settled is not True or o.throttle_zero_verified is not True:return self.decision(Phase.SURVEY,'need fresh matching path and settled zero-throttle evidence',rate)
            if o.heading_aligned is True:
                if self.moves>=1:raise ValueError('move_budget')
                return self.request('move',o,now,option)
            if self.turns>=2:raise ValueError('turn_budget')
            return self.request('turn',o,now,option)
        except (ValueError,TypeError,AttributeError,KeyError,IndexError) as exc:return self.stop(str(exc))
