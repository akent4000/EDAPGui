"""Pure evidence gate for at most two hyperspace jumps in Elite Dangerous.
No capture, game inputs, network or filesystem operations. Caller must obtain
fresh game observations and complete journal batches from the read-only adapter.
A failed/ambiguous gate is terminal; no retry or further input is authorized.
"""
from dataclasses import dataclass
from math import floor, isfinite
from EDAP_data import (FlagsDocked,FlagsLanded,FlagsLandingGearDown,FlagsFlightAssistOff,
    FlagsHardpointsDeployed,FlagsCargoScoopDeployed,FlagsSilentRunning,FlagsFsdMassLocked,
    FlagsFsdCharging,FlagsFsdCooldown,FlagsLowFuel,FlagsOverHeating,FlagsIsInDanger,
    FlagsBeingInterdicted,FlagsInMainShip,FlagsInFighter,FlagsInSRV,FlagsFsdJump,
    Flags2OnFoot,Flags2InTaxi,Flags2InMulticrew,Flags2GlideMode,
    Flags2TelepresenceMulticrew,Flags2PhysicalMulticrew,Flags2FsdHyperdriveCharging)

UNSAFE=(FlagsDocked|FlagsLanded|FlagsLandingGearDown|FlagsFlightAssistOff|FlagsHardpointsDeployed|
    FlagsCargoScoopDeployed|FlagsSilentRunning|FlagsLowFuel|FlagsOverHeating|FlagsIsInDanger|
    FlagsBeingInterdicted|FlagsInFighter|FlagsInSRV)
UNSAFE2=(Flags2OnFoot|Flags2InTaxi|Flags2InMulticrew|Flags2GlideMode|
    Flags2TelepresenceMulticrew|Flags2PhysicalMulticrew)
PRE_BLOCK=UNSAFE|FlagsFsdMassLocked|FlagsFsdCharging|FlagsFsdCooldown|FlagsFsdJump
DISRUPTING_EVENTS={'LoadGame','Shutdown','Died','Resurrect','Interdicted','Interdiction',
    'EscapeInterdiction','SupercruiseEntry','SupercruiseExit','Docked','Undocked','Touchdown','Liftoff','ShipyardSwap','ShipyardBuy','ShipyardNew'}

@dataclass(frozen=True)
class System:
    name: str
    address: int
    def __post_init__(self):
        if not isinstance(self.name,str) or not self.name or self.name.strip()!=self.name or type(self.address) is not int or self.address<=0:
            raise ValueError('invalid system identity')
    @classmethod
    def from_event(cls,data,name_field='StarSystem'):
        return cls(data.get(name_field),data.get('SystemAddress'))

@dataclass(frozen=True)
class Observation:
    current: System
    target: System | None
    route: tuple
    flags: int
    flags2: int
    gui_focus: int
    foreground: bool
    age: float
    fuel_main: float
    fuel_capacity: float
    aligned: bool = False
    unobstructed: bool = False

@dataclass(frozen=True)
class Decision:
    status: str
    reason: str = ''
    target: System | None = None

class JumpGate:
    def __init__(self,route,*,max_fuel_per_jump,reserve_fraction=.25,start_timeout=25,arrival_timeout=45,confirm_timeout=20):
        self.route=tuple(route)
        if not 2<=len(self.route)<=3 or any(not isinstance(s,System) for s in self.route) or len({s.address for s in self.route})!=len(self.route):
            raise ValueError('route must contain two or three distinct exact systems')
        if not isfinite(max_fuel_per_jump) or max_fuel_per_jump<=0 or not .25<=reserve_fraction<1:
            raise ValueError('explicit finite jump fuel bound and reserve >=25% required')
        if not 0<start_timeout<=30 or not 0<arrival_timeout<=60 or not 0<confirm_timeout<=30:
            raise ValueError('invalid timeout')
        self.max_fuel=max_fuel_per_jump;self.reserve=reserve_fraction
        self.start_timeout=start_timeout;self.arrival_timeout=arrival_timeout;self.confirm_timeout=confirm_timeout
        self.index=0;self.state='ready';self.reason='';self.cursor=None;self.deadline=None
        self.arm_wall=None;self.last_event_time=None;self.journal_pending=False;self.arrival_fuel=None

    @property
    def expected(self):return self.route[self.index+1] if self.index+1<len(self.route) else None

    def fail(self,reason):
        self.state='failed';self.reason=reason
        return Decision('failed',reason)

    def _result(self):return Decision(self.state,self.reason,self.expected)

    def _route_ok(self,route,*,arrival=False):
        try:route=tuple(route)
        except TypeError:return False
        # NavRoute can preserve full initial route or trim already traversed prefix.
        if arrival and self.index==len(self.route)-2 and not route:return True
        n=self.index+(1 if arrival else 0)
        return route in (self.route,self.route[self.index:],self.route[n:])

    def _basic(self,obs,*,pre=False):
        if not isinstance(obs,Observation):return 'observation_missing'
        if obs.foreground is not True or type(obs.gui_focus) is not int or obs.gui_focus!=0:return 'focus_lost'
        if type(obs.age) not in (int,float) or not isfinite(obs.age) or not 0<=obs.age<=.5:return 'stale_observation'
        if type(obs.flags) is not int or type(obs.flags2) is not int or min(obs.flags,obs.flags2)<0:return 'status_flags_unknown'
        if not obs.flags&FlagsInMainShip or obs.flags&(PRE_BLOCK if pre else UNSAFE) or obs.flags2&(UNSAFE2|(Flags2FsdHyperdriveCharging if pre else 0)):
            return 'unsafe_game_state'
        if not all(type(x) in (int,float) and isfinite(x) for x in (obs.fuel_main,obs.fuel_capacity)) or not 0<=obs.fuel_main<=obs.fuel_capacity or obs.fuel_capacity<=0:
            return 'fuel_unknown'
        if obs.fuel_main<obs.fuel_capacity*self.reserve:return 'fuel_reserve'
        if pre and obs.fuel_main<obs.fuel_capacity*self.reserve+self.max_fuel:return 'fuel_budget'
        return ''

    def arm(self,obs,cursor,*,now,wall_time):
        """One single use only. Call immediately before one FSD key request."""
        if self.state=='failed' or self.state=='complete':return self._result()
        if self.state!='ready':return self.fail('duplicate_arm')
        fault=self._basic(obs,pre=True)
        if fault:return self.fail(fault)
        if obs.current!=self.route[self.index] or obs.target!=self.expected or not self._route_ok(obs.route):
            return self.fail('wrong_route_or_target')
        if obs.aligned is not True or obs.unobstructed is not True:return self.fail('alignment_unverified_or_obstructed')
        if not isfinite(now) or not isfinite(wall_time) or cursor is None or type(cursor.sequence) is not int or cursor.sequence<0:
            return self.fail('invalid_baseline')
        if self.cursor is not None and cursor!=self.cursor:return self.fail('unconsumed_journal_before_arm')
        if self.journal_pending:return self.fail('journal_pending_before_arm')
        self.arrival_fuel=None
        self.cursor=cursor; self.arm_wall=floor(wall_time); self.last_event_time=self.arm_wall
        self.state='armed';self.deadline=now+self.start_timeout
        return Decision('authorize_once',target=self.expected)

    def tick(self,obs,*,now):
        if self.state in ('failed','complete','ready'):return self._result()
        if not isfinite(now) or now>self.deadline:return self.fail('evidence_timeout')
        fault=self._basic(obs)
        if fault:return self.fail(fault)
        if self.state in ('armed','started'):
            if not self._route_ok(obs.route,arrival=self.state=='started'):
                return self.fail('route_changed')
            if self.state=='armed':
                if obs.current!=self.route[self.index] or obs.target!=self.expected:return self.fail('wrong_route_or_target')
            else:
                next_target=self.route[self.index+2] if self.index+2<len(self.route) else None
                if obs.target not in (self.expected,next_target):return self.fail('target_changed')
                if obs.current not in (self.route[self.index],self.expected):return self.fail('wrong_current_system')
        return self._result()

    def ingest(self,batch,*,now,wall_time):
        """Process exact chronological complete journal events from baseline cursor."""
        if self.state in ('failed','complete'):return self._result()
        if self.cursor is None:return self.fail('missing_baseline')
        if not isfinite(now) or not isfinite(wall_time) or (self.deadline is not None and now>self.deadline):return self.fail('evidence_timeout')
        if batch.capped:return self.fail('journal_capped')
        sequence=self.cursor.sequence;file=self.cursor.file;offset=self.cursor.offset
        for record in batch.records:
            if record.sequence!=sequence+1 or record.file<file or (record.file==file and record.offset<offset):return self.fail('journal_discontinuity')
            sequence=record.sequence;file=record.file;offset=record.offset+1
            try:
                event=record.data['event'];stamp=record.time
                if stamp<self.last_event_time or stamp>floor(wall_time)+1:return self.fail('journal_timestamp_disagreement')
                self.last_event_time=stamp
                if event in DISRUPTING_EVENTS:return self.fail('unexpected_event:'+event)
                if event=='NavRouteClear':
                    if not (self.state in ('started','arrived') and self.index==len(self.route)-2):return self.fail('route_cleared')
                elif event=='NavRoute':
                    route=tuple(System.from_event(x) for x in record.data.get('Route',()))
                    if not route or not self._route_ok(route,arrival=self.state in ('started','arrived')):return self.fail('route_changed')
                elif event=='FSDTarget':
                    target=System.from_event(record.data,'Name')
                    permitted=(self.expected,)
                    next_target=self.route[self.index+2] if self.index+2<len(self.route) else None
                    if self.state in ('started','arrived'):permitted+=(next_target,)
                    if self.state=='ready':permitted=(self.expected,)
                    if target not in permitted:return self.fail('target_changed')
                elif event=='StartJump':
                    if self.state!='armed' or record.data.get('JumpType')!='Hyperspace' or record.data.get('Taxi') or record.data.get('Multicrew') or System.from_event(record.data)!=self.expected:
                        return self.fail('unexpected_start_jump')
                    self.state='started'; self.deadline=now+self.arrival_timeout
                elif event=='FSDJump':
                    if self.state!='started' or record.data.get('Taxi') or record.data.get('Multicrew') or System.from_event(record.data)!=self.expected:
                        return self.fail('unexpected_arrival')
                    used=record.data.get('FuelUsed'); fuel=record.data.get('FuelLevel')
                    if type(used) not in (int,float) or type(fuel) not in (int,float) or not isfinite(used) or not isfinite(fuel) or not 0<used<=self.max_fuel or fuel<0:
                        return self.fail('arrival_fuel_unverified')
                    self.arrival_fuel=fuel
                    self.state='arrived';self.deadline=now+self.confirm_timeout
            except (ValueError,TypeError,KeyError,AttributeError):return self.fail('invalid_journal_event')
        if batch.cursor.sequence!=sequence or batch.cursor.file<file or (batch.cursor.file==file and batch.cursor.offset<offset):return self.fail('journal_cursor_mismatch')
        self.cursor=batch.cursor;self.journal_pending=batch.pending_line
        return self._result()

    def confirm_arrival(self,obs,*,now):
        """A further leg is ready only after exact event plus fresh live evidence."""
        if self.state in ('failed','complete'):return self._result()
        if self.state!='arrived':return Decision('waiting','no_exact_arrival_event')
        gate=self.tick(obs,now=now)
        if gate.status=='failed':return gate
        if obs.current not in (self.route[self.index],self.expected):return self.fail('wrong_arrival_system')
        if obs.current!=self.expected:return Decision('waiting','arrival_snapshot_not_updated')
        if self.journal_pending:return Decision('waiting','unfinished_journal_line')
        if self.arrival_fuel is None or obs.fuel_main>self.arrival_fuel+.5:return Decision('waiting','arrival_fuel_snapshot_not_updated')
        if not self._route_ok(obs.route,arrival=True):return self.fail('route_changed')
        next_target=self.route[self.index+2] if self.index+2<len(self.route) else None
        if next_target is not None and obs.target!=next_target:
            if obs.target in (None,self.expected):return Decision('waiting','next_target_not_updated')
            return self.fail('target_changed')
        if next_target is None and obs.target not in (None,self.expected):return self.fail('unexpected_final_target')
        if obs.flags&(FlagsFsdCharging|FlagsFsdJump|FlagsFsdCooldown) or obs.flags2&Flags2FsdHyperdriveCharging:return Decision('waiting','fsd_not_ready')
        self.index+=1;self.deadline=None
        if self.index==len(self.route)-1:
            self.state='complete';return Decision('complete')
        self.state='ready';return Decision('ready',target=self.expected)
