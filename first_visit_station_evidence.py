"""Independent first-visit SAME-SYSTEM station evidence for Elite Dangerous only.
No capture, network, input, task dispatch or changes to the ordinary FSS gate.
A public market ID is an expected identifier, never journal-confirmed evidence.
The caller must supply separately calibrated exact navigation observations; this
module cannot turn old screenshots or a human recollection into a live proof.
"""
from dataclasses import dataclass
import math,re,time
from pathlib import Path
from trade_snapshot_adapter import Batch,Cursor,Rejected,read_events,timestamp
from jump_runtime_adapter import _latest_session_cursor,_stable_json,MAX_TRANSIENT_FUTURE,TransientSnapshot
from jump_validation_lab import System,PRE_BLOCK,UNSAFE2
from EDAP_data import FlagsInMainShip,FlagsSupercruise,Flags2SupercruiseAssistActive,Flags2FsdHyperdriveCharging,Flags2FsdScoActive
from station_align_evidence import _identity
from historical_station_evidence import _journal_unchanged

FIXED={'Coriolis','Orbis','Ocellus','ONeilCylinder'}

@dataclass(frozen=True)
class LocalLeg:
    system:System
    source:str
    source_market:int
    target:str
    body:int
    expected_market:int
    ship_id:int
    ship_type:str

    @property
    def identity(self):return self.system.address,self.body,self.target

@dataclass(frozen=True)
class Departure:
    leg:LocalLeg
    session_time:int
    location_time:int
    docked:str
    loadout:str
    undocked:str
    sc_entry:str
    sc_time:int
    cursor:Cursor

@dataclass(frozen=True)
class PublicMarketHint:
    system:System
    name:str
    market_id:int
    station_type:str
    large_pad:bool
    provider:str
    observed_wall:float

@dataclass(frozen=True)
class PanelFrame:
    kind:str  # locked_row or station_dialog
    system:System
    target:str
    body:int
    hwnd:int
    foreground_hwnd:int
    frame_sha256:str
    captured_at:float
    checked_at:float
    layout:str
    confidence:float
    raw_status:dict
    cursor:Cursor
    exact_name:bool
    unique_selection:bool
    calibrated:bool
    locked:bool
    large_pad:bool=False
    # UI recognizes exact fixed orbital station class from same frame.
    station_type:str|None=None

@dataclass(frozen=True)
class FirstVisitProof:
    departure:Departure
    row:PanelFrame
    dialog:PanelFrame
    market_hint:PublicMarketHint
    source:str='first_visit_current_ui_and_same_system_departure'
    market_verified:bool=False

    @property
    def identity(self):return self.departure.leg.identity

@dataclass(frozen=True)
class ArrivalProof:
    leg:LocalLeg
    drop_event:str
    exit_event:str
    docking_granted:str
    docked_event:str
    market_id:int
    body:int
    station_type:str
    source:str='exact_local_drop_exit_grant_docked'
    market_verified:bool=True


def _must(ok,why):
    if not ok:raise Rejected(why)


def _human(d):return d.get('Taxi') is False and d.get('Multicrew') is False and d.get('OnFoot',False) is False

def _system(d,s):return d.get('StarSystem')==s.name and d.get('SystemAddress')==s.address

def _same_source(d,l):return d.get('StationName')==l.source and d.get('MarketID')==l.source_market and _human(d)

def _healthy_module(d,symbol):return sum(m.get('Item','').lower()==symbol and m.get('On') is True and type(m.get('Health')) in (int,float) and m['Health']>0 for m in d.get('Modules',[]) if isinstance(m,dict))==1


def read_departure(directory,leg,max_records=10000):
    """Current complete session: same-system source Docked -> Loadout ->
    exact Undocked -> SupercruiseEntry. No manufactured Location-as-Docked.
    Any later jump, exit, death, ship change, or target FSS forbids this branch.
    """
    _must(isinstance(leg,LocalLeg) and isinstance(leg.system,System) and leg.ship_type=='type9' and leg.ship_id>0 and leg.source!=leg.target and all(type(x) is int and x>0 for x in (leg.body,leg.source_market,leg.expected_market)) and leg.source_market!=leg.expected_market,'invalid Type9 local leg')
    b=read_events(directory,_latest_session_cursor(directory),max_records=max_records)
    _must(not b.pending_line and not b.capped,'journal incomplete')
    sess=loc=dock=load=undock=entry=None;current=None;ship_id=None;signal=False;pending_signal=None;bad=False
    for r in b.records:
        d=r.data;k=d['event']
        if k=='LoadGame':
            sess=r;loc=dock=load=undock=entry=None;current=None;ship_id=d.get('ShipID');signal=False;pending_signal=None;bad=False
        elif k in ('Shutdown','Died','Resurrect'):
            sess=None
        elif sess is None:continue
        elif k in ('Location','FSDJump','CarrierJump'):
            current=System.from_event(d);loc=r;dock=load=undock=entry=None;signal=pending_signal==r.time and current==leg.system;pending_signal=None;bad=not _human(d)
        elif k=='FSSSignalDiscovered' and d.get('SystemAddress')==leg.system.address and d.get('SignalName')==leg.target:
            # Even a contradictory signal blocks fallback, not just a valid FSS.
            if current==leg.system:signal=True
            else:pending_signal=r.time
        elif k=='Docked':
            dock=r if _system(d,leg.system) and _same_source(d,leg) and d.get('StationType') in FIXED else None
            load=undock=entry=None;bad=False
        elif k in ('ShipyardSwap','ShipyardBuy','ShipyardNew'):
            if undock is not None:bad=True
            ship_id=d.get('ShipID');load=None
        elif k=='Loadout':
            if undock is not None and (d.get('ShipID')!=leg.ship_id or d.get('Ship','').lower()!=leg.ship_type or not _healthy_module(d,'int_supercruiseassist') or not _healthy_module(d,'int_dockingcomputer_advanced')):bad=True
            if dock is not None and undock is None:
                ship_id=d.get('ShipID');load=r if ship_id==leg.ship_id and d.get('Ship','').lower()==leg.ship_type and _healthy_module(d,'int_supercruiseassist') and _healthy_module(d,'int_dockingcomputer_advanced') else None
        elif k=='Undocked':
            if dock and load and _same_source(d,leg) and ship_id==leg.ship_id and undock is None:undock=r
            else:bad=True
        elif k=='SupercruiseEntry':
            if undock and entry is None and _human(d) and _system(d,leg.system):entry=r
            else:bad=True
        elif k in ('SupercruiseExit','SupercruiseDestinationDrop','StartJump','Interdiction','Interdicted','HeatDamage','HullDamage') and entry is not None:
            bad=True
    _must(sess and loc and dock and load and undock and entry and current==leg.system and not bad,'same-system departure chain unverified or disrupted')
    _must(not signal,'target journal signal exists; use ordinary verifier')
    _must(sess.time<=loc.time<=dock.time<=load.time<=undock.time<=entry.time,'departure chronology invalid')
    return Departure(leg,sess.time,loc.time,dock.identity,load.identity,undock.identity,entry.identity,entry.time,b.cursor)


def _status(raw,d,focus,wall,mtime=None):
    _must(isinstance(raw,dict) and raw.get('event')=='Status' and raw.get('GuiFocus')==focus,'wrong status/focus')
    stamp=timestamp(raw.get('timestamp'));_must(d.sc_time<=stamp<=wall+1,'status predates SC entry or ahead of clock')
    if mtime is not None and mtime>wall+1:raise Rejected('status file timestamp ahead')
    f,f2=raw.get('Flags'),raw.get('Flags2')
    _must(type(f) is int and type(f2) is int and bool(f&FlagsInMainShip) and bool(f&FlagsSupercruise) and not f&PRE_BLOCK and not f2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive),'unsafe or wrong flight state')
    _must(_identity(raw.get('Destination'))==d.leg.identity,'wrong exact target')
    return bool(f2&Flags2SupercruiseAssistActive)


def _frame(frame,d,kind,wall):
    _must(isinstance(frame,PanelFrame) and frame.kind==kind and frame.system==d.leg.system and (frame.body,frame.target)==(d.leg.body,d.leg.target),'wrong UI station')
    _must(type(frame.hwnd) is int and frame.hwnd>0 and frame.hwnd==frame.foreground_hwnd and frame.layout=='type9_2560x1600_ru' and isinstance(frame.frame_sha256,str) and re.fullmatch('[a-f0-9]{64}',frame.frame_sha256) is not None,'uncalibrated UI or foreground')
    _must(type(frame.confidence) in (int,float) and .90<=frame.confidence<=1 and all(x is True for x in (frame.exact_name,frame.unique_selection,frame.calibrated,frame.locked)),'unverified exact UI lock')
    _must(all(type(x) in (float,int) and math.isfinite(x) for x in (frame.captured_at,frame.checked_at)) and 0<=frame.checked_at-frame.captured_at<=2 and frame.cursor==d.cursor,'stale UI or changed cursor')
    _status(frame.raw_status,d,2,wall)
    if kind=='station_dialog':_must(frame.large_pad is True and frame.station_type in FIXED,'fixed orbital station and large pad unverified')


def build_first_visit(departure,row,dialog,hint,*,now,wall_time):
    """Review-only proof. Two independent exact UI frames with fresh local
    status and identical unchanged journal cursor, then separate cockpit check.
    Public provider data is corroborative, not a local ID receipt.
    """
    _must(type(departure) is Departure and type(now) in (int,float) and math.isfinite(now) and type(wall_time) in (int,float) and math.isfinite(wall_time),'invalid proof context')
    d=departure;l=d.leg
    _frame(row,d,'locked_row',wall_time);_frame(dialog,d,'station_dialog',wall_time)
    _must(row.hwnd==dialog.hwnd and row.frame_sha256!=dialog.frame_sha256 and 0<abs(row.captured_at-dialog.captured_at)<=15 and 0<=now-max(row.checked_at,dialog.checked_at)<=2,'UI frames not independent/recent')
    _must(isinstance(hint,PublicMarketHint) and hint.system==l.system and hint.name==l.target and hint.market_id==l.expected_market and hint.station_type==dialog.station_type and hint.large_pad is True and isinstance(hint.provider,str) and bool(hint.provider.strip()) and 0<=wall_time-hint.observed_wall<=86400,'public market expectation unverified or stale')
    return FirstVisitProof(d,row,dialog,hint)


def verify_cockpit(directory,proof,*,hwnd,foreground_hwnd,now=None,require_active=False):
    """Strict observational revalidation; exposes no StationProof or input token."""
    _must(type(proof) is FirstVisitProof and not proof.market_verified,'explicit provisional proof required')
    now=time.monotonic() if now is None else now
    _must(hwnd==foreground_hwnd==proof.row.hwnd and 0<=now-max(proof.row.checked_at,proof.dialog.checked_at)<=15,'UI proof expired or foreground lost')
    d=read_departure(directory,proof.departure.leg)
    _must(d==proof.departure,'departure context/journal changed')
    raw,mtime=_stable_json(Path(directory)/'Status.json');active=_status(raw,d,0,time.time(),mtime)
    _must(not require_active or active,'native SCA not active')
    _journal_unchanged(directory,d.cursor,10000)
    return 'native_sca_active' if active else 'exact_local_target_provisional'


def confirm_arrival(leg,batch,*,start_cursor):
    """Exact local game events from one complete post-departure batch. This
    can establish repeat-visit identity without inventing a missing FSS record.
    Still no operational permission: subsequent visit needs fresh UI/status.
    """
    _must(isinstance(batch,Batch) and isinstance(start_cursor,Cursor) and not batch.capped and not batch.pending_line,'complete arrival batch required')
    _must(batch.cursor.file==start_cursor.file and batch.cursor.sequence==start_cursor.sequence+len(batch.records),'arrival cursor gap/rotation')
    drop=exit=grant=dock=None
    for i,r in enumerate(batch.records,start=1):
        _must(r.file==start_cursor.file and r.sequence==start_cursor.sequence+i,'arrival record gap/rotation')
        d=r.data;k=d['event']
        if k in ('LoadGame','Shutdown','Died','FSDJump','CarrierJump','SupercruiseEntry','Undocked','DockingCancelled','DockingDenied','Interdicted','Interdiction'):raise Rejected('arrival chain disrupted')
        if k=='SupercruiseDestinationDrop':
            _must(drop is None and d.get('Type')==leg.target and d.get('MarketID')==leg.expected_market and d.get('Threat')==0,'wrong or duplicate drop');drop=r
        elif k=='SupercruiseExit':
            _must(drop is not None and exit is None and 0<=r.time-drop.time<=30 and _system(d,leg.system) and _human(d) and d.get('Body')==leg.target and d.get('BodyID')==leg.body and d.get('BodyType')=='Station','wrong exit or chronology');exit=r
        elif k=='DockingGranted':
            _must(exit is not None and grant is None and 0<=r.time-exit.time<=600 and d.get('StationName')==leg.target and d.get('MarketID')==leg.expected_market and type(d.get('LandingPad')) is int and d['LandingPad']>0,'wrong docking grant');grant=r
        elif k=='Docked':
            _must(grant is not None and dock is None and 0<=r.time-grant.time<=900 and _system(d,leg.system) and _human(d) and d.get('StationName')==leg.target and d.get('MarketID')==leg.expected_market and d.get('StationType') in FIXED,'wrong docked event');dock=r
    _must(drop and exit and grant and dock,'arrival proof incomplete')
    return ArrivalProof(leg,drop.identity,exit.identity,grant.identity,dock.identity,leg.expected_market,leg.body,dock.data['StationType'])
