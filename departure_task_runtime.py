"""Pure bounded departure gate for Elite Dangerous only.
No UI access, flight input, throttle, FSD or restart. Caller supplies complete
journal, exact independent UI proof and durable CAS. A pending launch is never
retried. Native ADC performs the launch; the gate only audits it.
"""
from dataclasses import dataclass,asdict,replace
from enum import Enum
from math import isfinite,floor
import hashlib,json
from trade_snapshot_adapter import Batch,Cursor,Record,Rejected,timestamp
from jump_validation_lab import System,UNSAFE2
from elite_task_plan import Stage
from multi_jump_sequence import _contiguous
from EDAP_data import (FlagsDocked,FlagsInMainShip,FlagsLanded,FlagsLandingGearDown,
    FlagsSupercruise,FlagsFsdMassLocked,FlagsFsdCharging,FlagsFsdJump,FlagsFsdCooldown,
    FlagsFlightAssistOff,FlagsHardpointsDeployed,FlagsOverHeating,FlagsIsInDanger,
    FlagsBeingInterdicted,FlagsLowFuel,FlagsSilentRunning,FlagsCargoScoopDeployed,
    Flags2FsdHyperdriveCharging,Flags2FsdScoActive,Flags2SupercruiseAssistActive)

UNSAFE=(FlagsLanded|FlagsSupercruise|FlagsFsdCharging|FlagsFsdJump|FlagsFsdCooldown|
        FlagsFlightAssistOff|FlagsHardpointsDeployed|FlagsOverHeating|FlagsIsInDanger|
        FlagsBeingInterdicted|FlagsLowFuel|FlagsSilentRunning|FlagsCargoScoopDeployed)
UNSAFE_SECOND=UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive|Flags2SupercruiseAssistActive
CHANGES={'LoadGame','Shutdown','Died','Resurrect','Undocked','StartJump','FSDJump','SupercruiseEntry','SupercruiseExit','Docked','Location','ShipyardBuy','ShipyardNew','ShipyardSwap','ModuleBuy','ModuleSell','ModuleStore','ModuleRetrieve','ModuleSwap','Loadout','HeatDamage','MarketBuy','MarketSell'}
MODULE_CHANGES={'ModuleBuy','ModuleSell','ModuleStore','ModuleRetrieve','ModuleSwap','ModuleSellRemote','ModuleRetrieveRemote'}

class Phase(str,Enum):
    PREPARED='prepared'
    ISSUED='issued'
    NATIVE_ACTIVE='native_active'
    UNDOCKED='undocked'
    HANDOFF='native_handoff'
    COMPLETE='complete'
    BLOCKED='blocked'
    UNCERTAIN='uncertain'

@dataclass(frozen=True)
class DepartureTarget:
    current:System
    station:str
    market_id:int
    ship_id:int
    ship_type:str
    next_system:System
    ship_ident:str|None=None

@dataclass(frozen=True)
class Baseline:
    target:DepartureTarget
    cursor:Cursor
    location_event:str
    location_kind:str
    location_time:int
    loadout_event:str
    loadout_time:int
    adc_slot:str
    ship_id:int

@dataclass(frozen=True)
class View:
    captured_at:float          # monotonic local successful same-frame capture
    frame_id:str
    foreground_hwnd:int
    game_hwnd:int
    status:dict
    current:System
    ship_id:int
    cursor:Cursor

@dataclass(frozen=True)
class LaunchProof:
    frame_id:str
    captured_at:float
    label:str
    expected_label:str
    action:str                # native_auto_launch only
    exact_label_verified:bool
    selected:bool
    enabled:bool
    native_adc_verified:bool
    source:str

@dataclass(frozen=True)
class DepartureProof:
    frame_id:str
    captured_at:float
    mode:str                 # pending | active | handoff (not clear) | clear
    verified:bool
    source:str
    station_clear:bool=False
    settled:bool=False

@dataclass(frozen=True)
class Checkpoint:
    baseline:Baseline
    token:str
    phase:Phase
    revision:int
    prepared_at:float
    deadline:float
    cursor:Cursor
    last_now:float
    native_active_seen:bool=False
    undocked_event:str|None=None
    undocked_time:int|None=None
    clear_since:float|None=None
    clear_frame:str|None=None
    reason:str=''
    arm_wall:int|None=None
    last_event_time:int|None=None
    prepared_frame:str=''

    def to_dict(self):
        return {'schema_version':1,**asdict(self),'automatic_resume':False}

def require(ok,reason):
    if not ok:raise Rejected(reason)

def _same_station(d,t):
    return d.get('StationName')==t.station and type(d.get('MarketID')) is int and d['MarketID']==t.market_id and d.get('Taxi') is False and d.get('Multicrew') is False and d.get('OnFoot') is not True

def read_baseline(target,stage,session):
    """Derive exact currently-docked ship from *complete current journal*.
    Location(Docked:true) after reload is valid departure evidence, never
    fabricated Docked or a servicing checkpoint. A verified shipyard change
    chain updates ship identity while preserving exact dock.
    """
    t=target
    require(isinstance(t,DepartureTarget) and isinstance(t.current,System) and isinstance(t.next_system,System)
            and t.current!=t.next_system and type(t.market_id) is int and t.market_id>0
            and type(t.ship_id) is int and t.ship_id>0 and isinstance(t.station,str) and t.station
            and isinstance(t.ship_type,str) and t.ship_type and t.ship_type==t.ship_type.casefold(), 'invalid exact departure target')
    require(isinstance(stage,Stage) and stage.kind=='fly_to_system' and stage.system==t.next_system.name,'wrong task route stage')
    require(isinstance(session,Batch) and not session.pending_line and not session.capped and bool(session.records),'incomplete current-session journal')
    try:_contiguous(Cursor(session.cursor.file,0,0,''),session)
    except (ValueError,TypeError,AttributeError) as exc:raise Rejected('invalid session baseline') from exc
    require(session.records[0].offset==0 and all(r.file==session.cursor.file for r in session.records),'journal crossed session boundary or missing baseline prefix')
    dock=None;loadout=None;ship_id=None;ship_type=None;session_started=False;purchase=None;last=-1
    for rec in session.records:
        d=rec.data;k=d.get('event');stamp=rec.time
        require(stamp>=last,'journal timestamp reversed');last=stamp
        if k=='LoadGame':
            session_started=True;ship_id=d.get('ShipID');ship_type=str(d.get('Ship','')).casefold();dock=loadout=purchase=None
        elif k in ('Shutdown','Died','Resurrect'):
            session_started=False;dock=loadout=purchase=None
        elif not session_started:continue
        elif k in ('Location','Docked'):
            require(purchase is None,'location changed during pending ship purchase')
            dock=None
            # Track the exact contemporaneous dock for shipyard/module history,
            # even if it is not the final requested departure station.
            if (k=='Docked' or d.get('Docked') is True) and d.get('Taxi') is False and d.get('Multicrew') is False and d.get('OnFoot') is not True:
                name=d.get('StationName');mid=d.get('MarketID')
                if isinstance(name,str) and name and name.strip()==name and type(mid) is int and mid>0:
                    try:System.from_event(d)
                    except (ValueError,TypeError):pass
                    else:dock=rec
        elif k in ('Undocked','FSDJump','SupercruiseEntry','StartJump','SupercruiseExit','CarrierJump'):
            require(purchase is None,'travel during pending ship purchase')
            dock=None
        elif k=='ShipyardBuy':
            new_type=d.get('ShipType')
            require(purchase is None and dock is not None and type(d.get('MarketID')) is int and d['MarketID']==dock.data['MarketID']
                    and type(d.get('StoreShipID')) is int and d['StoreShipID']==ship_id and isinstance(new_type,str) and new_type,
                    'unverified docked ship purchase')
            purchase=(new_type.casefold(),dock.identity,dock.data['MarketID'],ship_id);loadout=None
        elif k=='ShipyardNew':
            require(dock is not None and purchase is not None and dock.identity==purchase[1] and dock.data['MarketID']==purchase[2]
                    and ship_id==purchase[3] and ('MarketID' not in d or (type(d['MarketID']) is int and d['MarketID']==purchase[2]))
                    and isinstance(d.get('ShipType'),str) and d['ShipType'].casefold()==purchase[0]
                    and type(d.get('NewShipID')) is int and d['NewShipID']>0 and d['NewShipID']!=ship_id,'unverified purchased ship identity')
            ship_id=d['NewShipID'];ship_type=purchase[0];purchase=None;loadout=None
        elif k=='ShipyardSwap':
            require(purchase is None and dock is not None and type(d.get('MarketID')) is int and d['MarketID']==dock.data['MarketID']
                    and type(d.get('ShipID')) is int and d['ShipID']>0 and isinstance(d.get('ShipType'),str) and d['ShipType'],'unverified ship swap')
            ship_id=d['ShipID'];ship_type=d['ShipType'].casefold();loadout=None
        elif k in MODULE_CHANGES:
            require(purchase is None and type(d.get('ShipID')) is int and d['ShipID']==ship_id and dock is not None
                    and type(d.get('MarketID')) is int and d['MarketID']==dock.data['MarketID'],'module change on unverified ship')
            loadout=None
        elif k=='Loadout':
            require(d.get('ShipID')==ship_id and str(d.get('Ship','')).casefold()==ship_type,'loadout/active ship disagreement')
            loadout=rec
    require(session_started and dock is not None and loadout is not None and purchase is None and ship_id==t.ship_id and ship_type==t.ship_type,'exact current dock/ship/loadout missing')
    require(_same_station(dock.data,t) and System.from_event(dock.data)==t.current,'exact final departure dock mismatch')
    ld=loadout.data
    require(t.ship_ident is None or ld.get('ShipIdent')==t.ship_ident,'ship ident changed')
    modules=ld.get('Modules')
    require(isinstance(modules,list),'module list missing')
    adc=[m for m in modules if isinstance(m,dict) and m.get('Item')=='int_dockingcomputer_advanced']
    require(len(adc)==1 and adc[0].get('On') is True and type(adc[0].get('Health')) in (int,float) and isfinite(adc[0]['Health']) and adc[0]['Health']==1 and isinstance(adc[0].get('Slot'),str) and adc[0]['Slot'],'healthy active advanced docking computer required')
    return Baseline(t,session.cursor,dock.identity,dock.data['event'],dock.time,loadout.identity,loadout.time,adc[0]['Slot'],ship_id)

def _view(b,v,now,wall,*,docked=None,focus=0,allow_danger=False):
    require(isinstance(v,View) and isinstance(v.status,dict) and v.current==b.target.current and v.ship_id==b.ship_id,'wrong current system/ship')
    require(type(now) in (int,float) and isfinite(now) and type(wall) in (int,float) and isfinite(wall) and type(v.captured_at) in (int,float) and isfinite(v.captured_at) and 0<=now-v.captured_at<=.5,'stale view')
    require(type(v.game_hwnd) is int and v.game_hwnd>0 and v.foreground_hwnd==v.game_hwnd and isinstance(v.frame_id,str) and v.frame_id,'game foreground missing')
    s=v.status;f=s.get('Flags');f2=s.get('Flags2')
    require(type(f) is int and type(f2) is int and min(f,f2)>=0 and f&FlagsInMainShip and not f&(UNSAFE&~FlagsIsInDanger if allow_danger else UNSAFE) and not f2&UNSAFE_SECOND and type(s.get('GuiFocus')) is int and s['GuiFocus']==focus,'unsafe raw status/focus')
    require(docked is None or bool(f&FlagsDocked)==docked,'docked flag mismatch')
    stamp=timestamp(s.get('timestamp'))
    require(max(b.location_time,b.loadout_time)<=stamp<=floor(wall)+1,'status session/time disagreement')
    return f,stamp

def _launch(b,v,p,now,wall):
    _view(b,v,now,wall,docked=True)
    require(v.cursor==b.cursor,'unconsumed journal records')
    require(isinstance(p,LaunchProof) and p.frame_id==v.frame_id and p.captured_at==v.captured_at and p.action=='native_auto_launch' and p.exact_label_verified is True and p.native_adc_verified is True and p.selected is True and p.enabled is True and p.label==p.expected_label and isinstance(p.source,str) and bool(p.source.strip()),'selected exact native auto-launch proof missing')
    # One verified locale fixture only rather than a generic Launch tile.
    require(p.label in ('\u0410\u0432\u0442\u043e\u0437\u0430\u043f\u0443\u0441\u043a','Auto Launch'),'unsupported or non-native launch action')

def _token(b,frame,at):
    payload=json.dumps({'baseline':asdict(b),'frame':frame,'at':at},sort_keys=True,separators=(',',':'))
    return hashlib.sha256(payload.encode()).hexdigest()

def prepare(b,v,p,now,*,wall_time,timeout=120):
    require(isinstance(b,Baseline) and type(timeout) in (int,float) and isfinite(timeout) and 5<=timeout<=180,'invalid departure bounds')
    _launch(b,v,p,now,wall_time)
    return Checkpoint(b,_token(b,v.frame_id,now),Phase.PREPARED,0,now,now+timeout,b.cursor,now,prepared_frame=v.frame_id)

def claim(cp,v,p,now,*,wall_time):
    require(cp.phase==Phase.PREPARED and cp.revision==0 and cp.prepared_at<=now<=cp.deadline,'launch already claimed/stopped or expired')
    require(cp.token==_token(cp.baseline,cp.prepared_frame,cp.prepared_at) and cp.cursor==cp.baseline.cursor,'prepared checkpoint integrity mismatch')
    _launch(cp.baseline,v,p,now,wall_time)
    require(now-cp.prepared_at<=2,'prepared launch preview expired')
    return replace(cp,phase=Phase.ISSUED,revision=1,last_now=now,arm_wall=floor(wall_time),last_event_time=floor(wall_time))

def dispatch_once(cp,v,p,now,*,wall_time,cas,launch_once):
    """Only explicit injected action path. CAS(expected, replacement)->True
    MUST durably persist exact issued checkpoint before callback. One caller
    action, no key mapping or retry. Calling on old prepared copy fails CAS.
    Never pass a game callback during tests/preview.
    """
    issued=claim(cp,v,p,now,wall_time=wall_time)
    if cas(cp,issued) is not True:raise Rejected('departure checkpoint CAS failed; no launch')
    try:launch_once(issued.token)
    except Exception as exc:
        failed=replace(issued,phase=Phase.UNCERTAIN,revision=issued.revision+1,reason='launch callback outcome uncertain: '+type(exc).__name__)
        # Even if this second save fails, durable ISSUED state forbids retry.
        try:cas(issued,failed)
        except Exception:pass
        return failed
    return issued

def observe(cp,v,batch,p,now,*,wall_time):
    """Read-only reconcile after ISSUED. No further action.
    Exact Undocked + independent native-active and station-clear/settled HUD
    proof are needed; Undocked alone is not safe departure completion.
    """
    if cp.phase not in (Phase.ISSUED,Phase.NATIVE_ACTIVE,Phase.UNDOCKED):return cp
    try:
        require(type(now) in (float,int) and isfinite(now) and cp.last_now<=now<cp.deadline,'departure timeout')
        flags,stamp=_view(cp.baseline,v,now,wall_time)
        _contiguous(cp.cursor,batch)
        require(not batch.capped and not batch.pending_line and batch.cursor.file==cp.cursor.file and v.cursor==batch.cursor,'incomplete departure journal')
        require(stamp>=cp.arm_wall,'status predates launch')
        seen=cp.undocked_event;undock_time=cp.undocked_time;last=cp.last_event_time
        for rec in batch.records:
            d=rec.data;kind=d.get('event')
            require(last<=rec.time<=floor(wall_time)+1,'departure journal timestamp disagreement');last=rec.time
            if kind=='Undocked':
                require(seen is None and _same_station(d,cp.baseline.target),'duplicate or wrong undocked event')
                seen=rec.identity;undock_time=rec.time
            elif kind in CHANGES or 'Cost' in d:raise Rejected('unexpected departure event:'+str(kind))
        require(seen is not None or bool(flags&FlagsDocked),'raw undocked without exact journal')
        if seen is not None and (flags&FlagsDocked):
            require(stamp<=undock_time,'docked status contradicts Undocked')
        require(isinstance(p,DepartureProof) and p.captured_at==v.captured_at and p.frame_id==v.frame_id and p.verified is True and isinstance(p.source,str) and bool(p.source.strip()) and p.mode in ('pending','active','handoff','clear'),'native departure proof unverified')
        if p.mode=='pending':
            require(cp.phase==Phase.ISSUED and not cp.native_active_seen and seen is None and bool(flags&FlagsDocked) and now-cp.last_now<=10 and now-cp.prepared_at<=10,'native launch not confirmed promptly')
            return replace(cp,revision=cp.revision+1,cursor=batch.cursor,last_now=now,last_event_time=last)
        active=cp.native_active_seen or p.mode=='active'
        phase=Phase.UNDOCKED if seen else Phase.NATIVE_ACTIVE if active else Phase.ISSUED
        since=None;frame=None
        if p.mode=='handoff':
            require(active and seen is not None and not flags&(FlagsDocked|FlagsLandingGearDown) and flags&FlagsFsdMassLocked and p.station_clear is False,'native handoff not exactly verified')
            phase=Phase.HANDOFF
        if p.mode=='clear':
            require(active and seen is not None and not flags&(FlagsDocked|FlagsLandingGearDown|FlagsFsdMassLocked) and p.station_clear is True and p.settled is True,'native departure clearance unverified')
            since=cp.clear_since if cp.clear_since is not None else now
            frame=v.frame_id
            if cp.clear_frame is not None and frame!=cp.clear_frame and now-since>=.5:phase=Phase.COMPLETE
        return replace(cp,phase=phase,revision=cp.revision+1,cursor=batch.cursor,last_now=now,native_active_seen=active,undocked_event=seen,undocked_time=undock_time,clear_since=since,clear_frame=frame,last_event_time=last)
    except (Rejected,ValueError,TypeError,AttributeError,KeyError) as exc:
        return replace(cp,phase=Phase.UNCERTAIN,revision=cp.revision+1,reason=str(exc))
