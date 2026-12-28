"""Explicit verified already-docked origin. Staged read-only evidence contract.

No game access/input, no default readers, no registry initialization/migration,
no route restore. Actual owner + checkpoint CAS admission for one trade only.
"""
from dataclasses import dataclass,asdict
from copy import deepcopy
from pathlib import Path
import math,hashlib,json,tempfile,os,re
from elite_task_plan import DockOriginTask,validate_dock_origin_task
from trade_snapshot_adapter import Batch,Cursor,JournalState,Record,update_context,state_from_snapshots,timestamp,Rejected
from jump_runtime_adapter import loadout_from_event
from jump_validation_lab import UNSAFE,UNSAFE2
from EDAP_data import FlagsDocked,FlagsLandingGearDown,FlagsInMainShip,FlagsSupercruise,FlagsFsdCharging,FlagsFsdJump,FlagsFsdCooldown,Flags2FsdHyperdriveCharging,Flags2FsdScoActive,Flags2SupercruiseAssistActive
from game_hud_diagnostic import Window,validate_window
from dedicated_route_fence import Scope,scope_ok
from route_registry_candidate import Registry,Owner,stable_bytes,require
from multi_jump_sequence import _contiguous

def digest_obj(obj):return hashlib.sha256(json.dumps(obj,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
def owner_digest(owner):
    require(type(owner) is Owner,'exact registry owner required')
    return digest_obj(asdict(owner))

@dataclass(frozen=True)
class TradeOrigin:
    system:str
    system_address:int
    station:str
    market:int
    dock_file:str
    dock_sequence:int
    dock_record:dict
    provenance:str
    dock_identity:str|None

@dataclass(frozen=True)
class DockAdmission:
    task_digest:str
    stage_index:int
    owner_digest:str
    admitted_revision:int
    scope:Scope
    cursor:Cursor
    origin:TradeOrigin
    loadout_identity:str
    state_digest:str
    capacity:int
    cargo_inventory:tuple
    balance:int
    fuel:float
    service_policy:str
    observed_at:float
    wall_time:float
    authorizes_input:bool=False

@dataclass(frozen=True)
class AdmissionEvidence:
    scope:Scope
    session:Batch
    tail:Batch
    latest_file_before:str
    latest_file_after:str
    before:Window
    after:Window
    status:tuple  # actual stable (dict,mtime) result
    cargo:tuple
    status_again:tuple
    cargo_again:tuple
    resources:object # actual RouteTask.Resources; lazy import avoids cycle
    observed_at:float
    wall_time:float
    other_assists:bool

ALLOWED_AFTER_DOCK={'Music','ReceiveText','Market','Cargo','NavRoute','NavRouteClear','FSDTarget','ShipTargeted','Friends'}
MAX_SESSION_RECORDS=50000
def finite(v):return type(v) in (float,int) and math.isfinite(v)

def validate(task,e,owner,revision,now,wall):
    from route_task_orchestrator import Resources
    validate_dock_origin_task(task)
    require(type(e) is AdmissionEvidence and scope_ok(e.scope) and e.other_assists is False
            and finite(now) and finite(wall) and finite(e.observed_at) and finite(e.wall_time)
            and 0<=now-e.observed_at<=min(.5,task.max_age) and 0<=wall-e.wall_time<=.5
            and abs((now-e.observed_at)-(wall-e.wall_time))<=.1,
            'fresh explicit dock admission evidence required')
    require(type(e.before) is Window and type(e.after) is Window and e.before==e.after
            and (e.before.hwnd,e.before.pid)==(e.scope.hwnd,e.scope.pid),'exact current window changed')
    validate_window(e.before);validate_window(e.after)
    b=e.session;tail=e.tail
    require(type(b) is Batch and type(tail) is Batch and type(b.records) is tuple
            and 0<len(b.records)<=MAX_SESSION_RECORDS and not b.pending_line and not b.capped
            and not tail.records and not tail.pending_line and not tail.capped
            and tail.cursor==b.cursor,'complete current session and empty verified tail required')
    file=b.cursor.file
    require(type(file) is str and re.fullmatch(r'Journal\..+\.01\.log',file) is not None
            and file==e.latest_file_before==e.latest_file_after
            and all(type(r) is Record and r.file==file for r in b.records)
            and Path(file).name==file
            and type(b.cursor.offset) is int and b.cursor.offset>0
            and type(b.cursor.sequence) is int and b.cursor.sequence==len(b.records)
            and type(b.cursor.anchor) is str and re.fullmatch(r'[0-9a-f]{64}',b.cursor.anchor) is not None
            and all(type(r.offset) is int and r.offset>=0 and type(r.sequence) is int and r.sequence>0
                    and type(r.data) is dict and type(r.data.get('event')) is str for r in b.records)
            and b.records[0].offset==0 and b.records[0].data['event']=='Fileheader',
            'single latest journal session required; no rollover')
    _contiguous(Cursor(file),b)
    require(all(b.records[i].time<=b.records[i+1].time for i in range(len(b.records)-1)),
            'journal event clock reversed')
    records=b.records
    loads=[r for r in records if r.data.get('event')=='LoadGame']
    require(len(loads)==1 and loads[0].identity==e.scope.session_identity,'unique current LoadGame required')
    load=loads[0]
    require(type(load.data.get('ShipID')) is int and load.data['ShipID']==task.origin.ship_id==e.scope.ship_id,
            'LoadGame ship not exact origin')
    docks=[r for r in records if r.data.get('event')=='Docked' and r.sequence>load.sequence]
    require(docks,'actual Docked event required; Location-only refused')
    dock=docks[-1];d=dock.data;o=task.origin
    require((d.get('StarSystem'),d.get('SystemAddress'),d.get('StationName'),d.get('MarketID'))==
            (o.system,o.system_address,o.station,o.market) and type(d.get('SystemAddress')) is int
            and type(d.get('MarketID')) is int and d.get('Taxi') is False and d.get('Multicrew') is False
            and type(d.get('StationServices')) is list and 'commodities' in d['StationServices'],
            'exact current Docked/market identity not verified')
    loadouts=[r for r in records if r.data.get('event')=='Loadout' and load.sequence<r.sequence<dock.sequence]
    require(loadouts,'current ship Loadout before Docked required')
    lo=loadouts[-1];loadout=loadout_from_event(lo.data)
    require(loadout.ship_id==o.ship_id and type(load.data.get('Ship')) is str
            and load.data['Ship'].casefold()==loadout.ship.casefold(),'Loadout/LoadGame ship mismatch')
    require(not any(r.data.get('event') in ('Shutdown','Died','Resurrect','ShipyardSwap','ShipyardBuy','ShipyardNew')
                    for r in records if load.sequence<r.sequence<=dock.sequence),'ship/session changed')
    require(all(r.data.get('event') in ALLOWED_AFTER_DOCK and 'Cost' not in r.data
                for r in records if r.sequence>dock.sequence),'unknown/intervening event after Docked')
    ctx=update_context(JournalState(),records)
    require(ctx.docked is True and ctx.market==o.market and ctx.ship_id==o.ship_id
            and ctx.sequence==b.cursor.sequence and type(ctx.capacity) is int and ctx.capacity>0,
            'replayed dock/current cargo capacity mismatch')
    for pair in (e.status,e.cargo,e.status_again,e.cargo_again):
        require(type(pair) is tuple and len(pair)==2 and type(pair[0]) is dict and finite(pair[1])
                and pair[1]<=wall,'snapshot pair malformed/future')
    require(e.status==e.status_again and e.cargo==e.cargo_again,'snapshot changed during admission read')
    status,sm=e.status;cargo,cm=e.cargo
    f=status.get('Flags');f2=status.get('Flags2');focus=status.get('GuiFocus')
    unsafe=(UNSAFE&~(FlagsDocked|FlagsLandingGearDown))|FlagsSupercruise|FlagsFsdCharging|FlagsFsdJump|FlagsFsdCooldown
    require(type(f) is int and type(f2) is int and type(focus) is int and min(f,f2,focus)>=0
            and f&FlagsDocked and f&FlagsInMainShip and not f&unsafe
            and not f2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive|Flags2SupercruiseAssistActive)
            and focus in (0,5),'current safe dock/main ship not verified')
    require(dock.time<=timestamp(status.get('timestamp'))<=wall and dock.time<=sm
            and 0<=wall-sm<=min(2,task.max_age)
            and load.time<=timestamp(cargo.get('timestamp'))<=wall and load.time<=cm,
            'current session snapshot age/order mismatch')
    state=state_from_snapshots(status,cargo,ctx,wall,max_age=min(2,task.max_age))
    fuel=status.get('Fuel') or {};r=e.resources
    require(type(r) is Resources and r.ship_id==o.ship_id and finite(r.captured_at)
            and 0<=now-r.captured_at<=min(.5,task.max_age)
            and type(r.balance) is int and r.balance==state.credits and r.balance>=task.credit_reserve
            and finite(r.fuel) and r.fuel==fuel.get('FuelMain') and task.min_fuel<=r.fuel<=loadout.fuel_capacity,
            'current account/fuel/cargo scope mismatch')
    stage=task.stage(0)
    if stage.kind=='buy':
        require(state.capacity-sum(state.cargo.values())>=stage.amount
                and state.credits-task.credit_reserve>=stage.amount*stage.unit_price,
                'dock-origin buy exceeds capacity/credit reserve')
    else:
        require(state.cargo.get(stage.commodity,0)>=stage.amount,'dock-origin sale inventory unavailable')
    origin=TradeOrigin(o.system,o.system_address,o.station,o.market,dock.file,dock.sequence,deepcopy(d),
                       'verified_dock_origin_trade_only_no_service_claim',dock.identity)
    proof=DockAdmission(task.digest,0,owner_digest(owner),revision+1,e.scope,b.cursor,origin,lo.identity,
                        digest_obj({'status':status,'cargo':cargo,'state':asdict(state)}),
                        state.capacity,tuple(sorted(state.cargo.items())),state.credits,r.fuel,
                        o.service_policy,e.observed_at,e.wall_time)
    return proof,loadout,r

def admit(route,registry,owner,revision,evidence,*,clock,wall_clock):
    """Actual existing route checkpoint+registry owner CAS. No new owner
    minted, no restore, no game input. Writes only explicitly supplied private
    registry directory (synthetic temporary directories in tests)."""
    from route_task_orchestrator import RouteTask,Phase
    from route_single_claim_candidate import checkpoint_bytes,digest
    require(type(route) is RouteTask and type(route.task) is DockOriginTask
            and route.phase==Phase.DOCK_ORIGIN_ADMISSION and route.started is None
            and route.station is None and route.dock_admission is None
            and route.trade_task is None and route.pending is None
            and type(registry) is Registry and type(owner) is Owner and type(revision) is int and revision>=0,
            'unadmitted dock-origin route and current owner required')
    path=registry.root/'route-checkpoint.json'
    old=checkpoint_bytes(route,revision);old_digest=digest(old)
    verified_owner=False
    try:
        with registry._lease():
            s=registry._read();registry._check(s);r=registry._owner(s,owner)
            require(s['active'] is None and s['review'] is None and r['last_reserved_revision']<revision
                    and (r['task_digest'],r['checkpoint_revision'],r['checkpoint_digest'])==
                    (route.task.digest,revision,old_digest) and stable_bytes(path)==old,
                    'dock admission route owner/checkpoint CAS mismatch')
            verified_owner=True
            # Consume this exact admission attempt BEFORE validating proof or
            # writing route file. Invalid/stale evidence is terminal too;
            # rebuilding the same Task object cannot silently try again.
            # Actual registry generation reservation blocks review/close/order
            # until explicit reconciliation. No fake trade ledger/permit.
            r['last_reserved_revision']=revision
            registry._save(s)
            now=clock();wall=wall_clock()
            proof,lo,resources=validate(route.task,evidence,owner,revision,now,wall)
            candidate=deepcopy(route)
            require(candidate._accept_dock_admission(proof,lo,resources,now,wall),
                    'route refused verified admission')
            new=checkpoint_bytes(candidate,revision+1)
            tmp=None
            try:
                with tempfile.NamedTemporaryFile(dir=registry.root,delete=False) as f:
                    tmp=Path(f.name);f.write(new);f.flush();os.fsync(f.fileno())
                require(stable_bytes(path)==old and checkpoint_bytes(route,revision)==old
                        and 0<=clock()-evidence.observed_at<=min(.5,route.task.max_age)
                        and 0<=wall_clock()-evidence.wall_time<=.5,
                        'admission evidence/route checkpoint changed before file CAS')
                os.replace(tmp,path)
            finally:
                if tmp is not None and tmp.exists():tmp.unlink()
        registry.advance_route(owner,revision,old_digest,revision+1,digest(new))
        route.__dict__.update(candidate.__dict__)
        return deepcopy(proof)
    except BaseException as exc:
        # Never construct a fresh proof or advance old in-memory route on error.
        if verified_owner and route.phase==Phase.DOCK_ORIGIN_ADMISSION:
            route.stop('dock-origin admission stopped: '+str(exc),uncertain=True)
        raise
