"""Read-only reconciliation of one already-issued Elite Dangerous game FSD request.
Never issues input or grants continuation, even on a confirmed arrival."""
from dataclasses import dataclass,asdict
from math import floor,isfinite
import hashlib,json,time
from pathlib import Path
from trade_snapshot_adapter import Batch,Cursor,read_events,Rejected
from jump_validation_lab import System,Observation,DISRUPTING_EVENTS,PRE_BLOCK,UNSAFE2
from EDAP_data import FlagsInMainShip,Flags2FsdHyperdriveCharging

CONFLICT_EVENTS=set(DISRUPTING_EVENTS)|{'Location','CarrierJump','Loadout','ModuleBuy','ModuleSell',
    'ModuleSwap','EngineerCraft','ModuleStore','ModuleRetrieve','MassModuleStore','RefuelAll','RefuelPartial','FuelScoop',
    'ModuleSellRemote','ModuleRetrieveRemote','MarketBuy','MarketSell','HeatDamage','HullDamage','ShipTargeted','DockingRequested','DockingGranted'}
MAX_AFTER_ISSUE=100
FUEL_BURN_TOL=.25

@dataclass(frozen=True)
class Reconciliation:
    status: str
    reason: str
    target: System
    start_identity: str | None=None
    arrival_identity: str | None=None
    fuel_used: float | None=None
    arrival_fuel: float | None=None
    postarrival_safe: bool=False
    automatic_resume: bool=False

class IssuedJumpObserver:
    def __init__(self,origin,target,route,cursor,arm_wall,fuel_initial,fuel_capacity,max_fuel,reserve):
        self.origin=origin;self.target=target;self.route=tuple(route);self.cursor=cursor
        self.arm_wall=floor(arm_wall);self.last_stamp=self.arm_wall
        self.fuel_initial=fuel_initial;self.capacity=fuel_capacity;self.max_fuel=max_fuel;self.reserve=reserve
        self.start=None;self.arrival=None;self.used=None;self.level=None
        self.clear_seen=False;self.conflict=None;self.pending=False;self.safe=False

    def _fail(self,reason):
        self.conflict=reason;self.safe=False

    def ingest_journal(self,batch,wall):
        """Independent ordered evidence only; never relies on Status availability."""
        if self.conflict:return
        if batch.capped or len(batch.records)>10000:return self._fail('journal_capped')
        sequence=self.cursor.sequence;file=self.cursor.file;offset=self.cursor.offset
        try:
            for r in batch.records:
                if r.sequence!=sequence+1 or r.file<file or (r.file==file and r.offset<offset):
                    return self._fail('journal_discontinuity')
                sequence=r.sequence;file=r.file;offset=r.offset+1
                d=r.data;event=d['event'];stamp=r.time
                if stamp<self.last_stamp or stamp>floor(wall)+1 or stamp>self.arm_wall+MAX_AFTER_ISSUE:
                    return self._fail('journal_timestamp_disagreement')
                self.last_stamp=stamp
                if event in CONFLICT_EVENTS:return self._fail('unexpected_event:'+event)
                if event=='NavRoute':return self._fail('route_replotted_after_issue')
                if event=='FSSSignalDiscovered' and (type(d.get('SystemAddress')) is not int or d['SystemAddress'] not in (self.origin.address,self.target.address)):
                    return self._fail('unexpected_discovery_system')
                if event=='NavRouteClear':
                    if self.clear_seen or self.start is None or self.target!=self.route[-1]:
                        return self._fail('unexpected_route_clear')
                    self.clear_seen=True
                elif event=='FSDTarget':
                    if System.from_event(d,'Name')!=self.target:return self._fail('target_changed')
                elif event=='StartJump':
                    if self.start is not None or d.get('JumpType')!='Hyperspace' or d.get('Taxi') or d.get('Multicrew') or System.from_event(d)!=self.target:
                        return self._fail('unexpected_start')
                    self.start=r
                elif event=='FSDJump':
                    if self.start is None or self.arrival is not None or d.get('Taxi') or d.get('Multicrew') or System.from_event(d)!=self.target:
                        return self._fail('unexpected_arrival')
                    used=d.get('FuelUsed');level=d.get('FuelLevel')
                    if (type(used) not in (int,float) or type(level) not in (int,float)
                        or not 0<used<=self.max_fuel or not 0<=level<=self.capacity
                        or not isfinite(used) or not isfinite(level)
                        or not -1e-4<=self.fuel_initial-used-level<=FUEL_BURN_TOL):
                        return self._fail('arrival_fuel_delta_unverified')
                    self.arrival=r;self.used=used;self.level=level
            if (batch.cursor.sequence!=sequence or batch.cursor.file<file
                    or (batch.cursor.file==file and batch.cursor.offset<offset)
                    or (not batch.records and batch.cursor.file==self.cursor.file and batch.cursor!=self.cursor)):
                return self._fail('journal_cursor_mismatch')
            self.cursor=batch.cursor;self.pending=batch.pending_line;self.safe=False
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
            self._fail('invalid_reconciliation_evidence')

    def observe_snapshot(self,obs):
        """Optional independent snapshot check; no snapshot means never safe."""
        if self.conflict:return
        try:
            if not isinstance(obs,Observation):return self._fail('observation_missing')
            if obs.current not in (self.origin,self.target) or (obs.current==self.target and self.arrival is None):
                return self._fail('unexpected_current_system')
            allowed_target=(self.target,None) if self.start is not None else (self.target,)
            if obs.target not in allowed_target:return self._fail('status_target_changed')
            allowed_routes=(self.route,self.route[self.route.index(self.origin):])
            if self.start is not None:
                allowed_routes+=(self.route[self.route.index(self.target):],)
                if self.target==self.route[-1]:allowed_routes+=((),)
            if tuple(obs.route) not in allowed_routes:return self._fail('status_route_changed')
            if obs.fuel_capacity!=self.capacity:return self._fail('fuel_capacity_changed')
            # This flag never authorizes a follow-up command. It only records
            # that the most recent postarrival snapshot is not in an unsafe state.
            self.safe=bool(self.arrival is not None and not self.pending
                      and obs.current==self.target and obs.foreground is True and obs.gui_focus==0
                      and type(obs.age) in (int,float) and 0<=obs.age<=.5
                      and type(obs.flags) is int and type(obs.flags2) is int
                      and obs.flags&FlagsInMainShip and not obs.flags&PRE_BLOCK
                      and not obs.flags2&(UNSAFE2|Flags2FsdHyperdriveCharging)
                      and type(obs.fuel_main) in (int,float) and isfinite(obs.fuel_main)
                      and abs(obs.fuel_main-self.level)<=.5
                      and self.capacity*self.reserve<=obs.fuel_main<=self.capacity)
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
            self._fail('invalid_reconciliation_evidence')

    def ingest(self,batch,obs,wall):
        self.ingest_journal(batch,wall)
        self.observe_snapshot(obs)

    def result(self,reason):
        arrived=self.arrival is not None and not self.conflict and not self.pending
        return Reconciliation('arrived_but_safety_stop' if arrived else 'uncertain_after_safety_stop',
              self.conflict or reason,self.target,self.start.identity if self.start else None,
              self.arrival.identity if arrived else None,self.used if arrived else None,
              self.level if arrived else None,self.safe if arrived else False)


@dataclass(frozen=True)
class DeferredJumpReceipt:
    """Diagnostic-only exact attempt receipt, not a resumption/action token."""
    origin: System
    target: System
    route: tuple
    baseline: Cursor
    arm_wall: int
    stopped_wall: int
    expires_wall: int
    fuel_initial: float
    fuel_capacity: float
    max_fuel: float
    reserve: float
    original_stop: str
    zero_throttle_requested: bool
    automatic_resume: bool=False

    def to_dict(self):
        out={'version':1,**asdict(self),'authority':'read_only_reconciliation_only'}
        # JSON lists/dicts canonicalize tuple representation.
        out['receipt_digest']=hashlib.sha256(json.dumps(out,sort_keys=True,allow_nan=False).encode()).hexdigest()
        return out

    @classmethod
    def from_dict(cls,value):
        if not isinstance(value,dict):raise Rejected('invalid deferred receipt')
        d=dict(value);given=d.pop('receipt_digest',None)
        if given!=hashlib.sha256(json.dumps(d,sort_keys=True,allow_nan=False).encode()).hexdigest():
            raise Rejected('deferred receipt integrity mismatch')
        if type(d.pop('version',None)) is not int or value['version']!=1 or d.pop('authority',None)!='read_only_reconciliation_only':
            raise Rejected('unknown deferred receipt version/authority')
        try:
            d['origin']=System(**d['origin']);d['target']=System(**d['target'])
            d['route']=tuple(System(**x) for x in d['route']);d['baseline']=Cursor(**d['baseline'])
            receipt=cls(**d)
        except (ValueError,TypeError,KeyError) as exc:raise Rejected('invalid deferred receipt fields') from exc
        _validate_receipt(receipt)
        return receipt


def _validate_receipt(r):
    if (not isinstance(r,DeferredJumpReceipt) or r.automatic_resume is not False
            or r.zero_throttle_requested is not True or r.original_stop!='unsafe_game_state'
            or not isinstance(r.origin,System) or not isinstance(r.target,System)
            or not 2<=len(r.route)<=3 or any(not isinstance(s,System) for s in r.route)
            or len({s.address for s in r.route})!=len(r.route) or r.origin not in r.route
            or r.route.index(r.origin)+1>=len(r.route) or r.route[r.route.index(r.origin)+1]!=r.target
            or not isinstance(r.baseline,Cursor) or type(r.baseline.sequence) is not int or r.baseline.sequence<0
            or type(r.baseline.offset) is not int or r.baseline.offset<0 or not isinstance(r.baseline.file,str)
            or not r.baseline.file or Path(r.baseline.file).name!=r.baseline.file or not isinstance(r.baseline.anchor,str)
            or any(type(x) is not int for x in (r.arm_wall,r.stopped_wall,r.expires_wall))
            or not 0<r.arm_wall<=r.stopped_wall<=r.expires_wall==r.arm_wall+MAX_AFTER_ISSUE
            or not all(type(x) in (int,float) and abs(x)<=10000 and isfinite(x) for x in (r.fuel_initial,r.fuel_capacity,r.max_fuel,r.reserve))
            or not 0<r.max_fuel<=r.fuel_initial<=r.fuel_capacity or not .25<=r.reserve<1
            or r.fuel_initial<r.fuel_capacity*r.reserve+r.max_fuel):
        raise Rejected('invalid or unsafe deferred receipt')


def make_deferred_receipt(origin,target,route,cursor,arm_wall,stopped_wall,
                          fuel_initial,fuel_capacity,max_fuel,reserve,*,zero_throttle_requested):
    receipt=DeferredJumpReceipt(origin,target,tuple(route),cursor,arm_wall,floor(stopped_wall),
        arm_wall+MAX_AFTER_ISSUE,fuel_initial,fuel_capacity,max_fuel,reserve,
        'unsafe_game_state',zero_throttle_requested)
    _validate_receipt(receipt)
    return receipt


def reconcile_deferred(receipt,batch,*,wall_time):
    """Single bounded pure journal replay from the ORIGINAL issued cursor.
    No game control. Does not require a live snapshot, and never claims safe
    postarrival state; even a proven arrival is a terminal safety stop.
    """
    _validate_receipt(receipt)
    if type(wall_time) not in (int,float) or not isfinite(wall_time) or not receipt.stopped_wall<=wall_time<=receipt.expires_wall+1:
        return Reconciliation('uncertain_after_safety_stop','deferred_window_expired_or_invalid',receipt.target)
    observer=IssuedJumpObserver(receipt.origin,receipt.target,receipt.route,
        receipt.baseline,receipt.arm_wall,receipt.fuel_initial,receipt.fuel_capacity,
        receipt.max_fuel,receipt.reserve)
    # A rotated journal can introduce a new game session or damaged evidence.
    # This narrow deferred path accepts only the original file.
    if batch.cursor.file!=receipt.baseline.file or any(r.file!=receipt.baseline.file for r in batch.records):
        observer._fail('deferred_journal_rotated')
    else:
        observer.ingest_journal(batch,wall_time)
    result=observer.result('exact_deferred_journal_reconciliation' if observer.arrival else 'await_bounded_journal_arrival')
    if not observer.conflict and result.status!='arrived_but_safety_stop' and wall_time<receipt.expires_wall:
        return Reconciliation('pending_read_only_reconciliation',result.reason,receipt.target,
            result.start_identity,None,None,None,False,False)
    return result


def read_deferred_once(receipt,directory,*,wall_time=None):
    """Optional independent local read; caller can poll it, with no GUI access.
    The original anchor is checked by read_events; no automatic retry or re-arm.
    """
    now=time.time() if wall_time is None else wall_time
    _validate_receipt(receipt)
    if not receipt.stopped_wall<=now<=receipt.expires_wall+1:
        return Reconciliation('uncertain_after_safety_stop','deferred_window_expired_or_invalid',receipt.target)
    try:batch=read_events(Path(directory),receipt.baseline,max_records=10000)
    except (OSError,ValueError,TypeError):
        return Reconciliation('uncertain_after_safety_stop','deferred_journal_unavailable_or_invalid',receipt.target)
    return reconcile_deferred(receipt,batch,wall_time=now)
