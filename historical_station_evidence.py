"""Explicit previously-visited Elite Dangerous station evidence fallback.
Read-only game journals/Status; no live capture or input. This never fabricates
current-visit FSS. Requires a historical exact station drop+exit BodyID+grant+
Docked MarketID, plus fresh independently recognized locked navigation row.
Callers must explicitly opt in to this separate proof type and revalidate it;
the ordinary current-visit verifier remains unchanged.
"""
from dataclasses import dataclass
from pathlib import Path
import math,re,time
from trade_snapshot_adapter import Cursor,read_events,journal_files,timestamp,Rejected
from jump_runtime_adapter import _latest_session_cursor,_stable_json,TransientSnapshot,MAX_TRANSIENT_FUTURE
from station_align_evidence import StationProof,_identity,_read_status
from jump_validation_lab import System,PRE_BLOCK,UNSAFE2
from EDAP_data import FlagsInMainShip,FlagsSupercruise,Flags2FsdHyperdriveCharging,Flags2FsdScoActive
from docking_validation_lab import normalized

# Restrict historical fallback to fixed orbital station classes, never fleet
# carriers, moving megaships or settlements whose local identity can change.
FIXED_SIGNAL_TYPES={"StationCoriolis":"Coriolis","StationOrbis":"Orbis","StationOcellus":"Ocellus","StationOutpost":"Outpost","Outpost":"Outpost"}

@dataclass(frozen=True)
class HistoricalIdentity:
    system:System
    body:int
    name:str
    market_id:int
    signal_type:str
    signal_event:str
    drop_event:str
    exit_event:str
    grant_event:str
    docked_event:str
    docked_time:int
    exit_time:int

@dataclass(frozen=True)
class CurrentVisit:
    system:System
    session_time:int
    location_time:int
    current_signal:bool
    cursor:Cursor

@dataclass(frozen=True)
class LockedStationUI:
    identity:tuple[int,int,str]
    system:System
    session_time:int
    location_time:int
    game_hwnd:int
    frame_sha256:str
    captured_at:float
    confidence:float
    layout:str

@dataclass(frozen=True)
class HistoricalStationProof(StationProof):
    historical:HistoricalIdentity
    ui:LockedStationUI
    source:str='historical_exact_station_with_current_ui'


def current_visit(directory,identity,max_records=10000):
    address,body,name=identity;batch=read_events(directory,_latest_session_cursor(directory),max_records=max_records)
    if batch.pending_line or batch.capped:raise Rejected('current station journal baseline incomplete')
    session=None;current=None;loc=None;signals=[];pending=[]
    for r in batch.records:
        d=r.data;k=d['event']
        if k=='LoadGame':session=r.time;current=None;loc=None;signals=[];pending=[]
        elif k in ('Shutdown','Died','Resurrect'):
            session=None;current=None;loc=None;signals=[];pending=[]
        elif k in ('Location','FSDJump','CarrierJump'):
            if session is None:continue
            if d.get('Taxi') or d.get('Multicrew') or d.get('OnFoot'):
                current=None;loc=None;signals=[];pending=[];continue
            current=System.from_event(d);loc=r.time
            signals=[x for x in pending if x.time==loc and x.data['SystemAddress']==current.address];pending=[]
        elif k=='FSSSignalDiscovered' and session is not None and d.get('IsStation') is True and d.get('SystemAddress')==address and d.get('SignalName')==name:
            if current is not None and current.address==address:signals.append(r)
            else:pending=[x for x in pending if x.time==r.time]+[r]
    if session is None or current is None or loc is None or current.address!=address:raise Rejected('selected station not in verified current system')
    if signals:raise Rejected('current-visit station signal exists; use ordinary verifier')
    return CurrentVisit(current,session,loc,False,batch.cursor)


def _status_in_panel(directory,identity,visit,foreground):
    if foreground is not True:raise Rejected('game not foreground')
    raw,mtime=_stable_json(Path(directory)/'Status.json');wall=time.time()
    stamp=timestamp(raw.get('timestamp'))
    if raw.get('event')!='Status' or stamp<visit.session_time or stamp<visit.location_time:raise Rejected('station Status predates current arrival')
    future=max(stamp-wall,mtime-wall)
    if future>1:
        if future<=MAX_TRANSIENT_FUTURE:raise TransientSnapshot('local station Status time ahead')
        raise Rejected('local station Status time ahead')
    flags=raw.get('Flags');f2=raw.get('Flags2')
    if type(flags) is not int or type(f2) is not int or raw.get('GuiFocus')!=2 or not flags&FlagsInMainShip or not flags&FlagsSupercruise or flags&PRE_BLOCK or f2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive):
        raise Rejected('unsafe or wrong navigation panel state')
    if _identity(raw.get('Destination'))!=identity:raise Rejected('exact selected station missing in Status')
    return raw


def _journal_unchanged(directory,cursor,max_records):
    b=read_events(directory,cursor,max_records=max_records)
    if b.records or b.pending_line or b.capped or b.cursor!=cursor:raise Rejected('journal changed during station evidence verification')


def build_locked_ui(directory,destination,recognition,*,captured_at,game_hwnd,foreground_hwnd,
                    now=None,max_age=2,max_records=10000,layout="type6_2560x1600_ru"):
    """Use actual freshly captured, calibrated Type6 navigation OCR proof.
    Caller supplies capture's monotonic clock and verified exact foreground HWND.
    Do not use a screenshot merely displaying an unselected station.
    """
    identity=_identity(destination);now=time.monotonic() if now is None else now
    if not 0<max_age<=2 or not math.isfinite(captured_at) or not math.isfinite(now) or not 0<=now-captured_at<=max_age:raise Rejected('locked station UI frame stale')
    if type(game_hwnd) is not int or game_hwnd<=0 or foreground_hwnd!=game_hwnd:raise Rejected('locked station UI foreground unverified')
    if (not isinstance(recognition,dict) or recognition.get('classification')!='navigation_row'
            or recognition.get('exact_target') is not True or recognition.get('locked') is not True
            or recognition.get('calibrated_layout') is not True):
        raise Rejected('exact locked station UI marker unverified')
    if recognition.get('target')!=identity[2]:raise Rejected('UI target name mismatch')
    dig=recognition.get('frame_id')
    if not isinstance(dig,str) or not re.fullmatch(r'[0-9a-f]{64}',dig) or layout!='type6_2560x1600_ru':
        raise Rejected('UI frame/layout identity unverified')
    r=recognition.get('row',{})
    confidence=r.get('confidence');text=r.get('text')
    if type(confidence) not in (int,float) or not math.isfinite(confidence) or confidence<.85 or confidence>1 or not isinstance(text,str):raise Rejected('locked station OCR confidence unverified')
    s=normalized(text)
    exact_marked=s.startswith('<') and s.endswith('>') and s[1:-1].strip()==normalized(identity[2])
    if not exact_marked:
        # The real Type6 Hennepin row OCR omitted the right bracket. This
        # narrowly calibrated alternative never guesses it: BOTH glyph masks
        # from the same frame and independent marker-free exact OCR must pass.
        markers=recognition.get('locked_marker_evidence');name_ocr=recognition.get('name_ocr')
        def glyph(x):
            return (isinstance(x,dict) and x.get('verified') is True
                    and type(x.get('xor')) is int and 0<=x['xor']<=5
                    and type(x.get('core_miss')) is int and x['core_miss']==0
                    and type(x.get('outside_1px')) is int and x['outside_1px']==0)
        nconf=name_ocr.get('confidence') if isinstance(name_ocr,dict) else None
        if (identity!=(5581209342674,13,'Hennepin Terminal') or recognition.get('selected_row')!=1
                or s!=normalized('< '+identity[2]) or not isinstance(markers,dict)
                or markers.get('method')!='calibrated Hennepin Type6 independent left/right glyph masks'
                or not glyph(markers.get('left')) or not glyph(markers.get('right'))
                or not isinstance(name_ocr,dict) or normalized(name_ocr.get('text',''))!=normalized(identity[2])
                or type(nconf) not in (int,float) or not math.isfinite(nconf) or not .85<=nconf<=1):
            raise Rejected('locked station OCR text or independent brackets unverified')
        confidence=min(confidence,nconf)
    visit=current_visit(directory,identity,max_records)
    _status_in_panel(directory,identity,visit,True)
    _journal_unchanged(directory,visit.cursor,max_records)
    return LockedStationUI(identity,visit.system,visit.session_time,visit.location_time,game_hwnd,dig,captured_at,float(confidence),layout)


def historical_identity(directory,system,body,name,*,before,max_files=8,max_records=30000,max_history_age=30*86400):
    """Match one complete historical visit in bounded authorized local logs.
    Require prior exact drop (MarketID), station exit (BodyID), grant (MarketID),
    Docked (exact system and MarketID) and an actual historical FSS station type.
    Never accept name-only, station type inferred from text, or conflicting IDs.
    """
    if type(body) is not int or body<=0 or not 1<=max_files<=16 or not 1<=max_records<=50000 or not 0<max_history_age<=90*86400:raise Rejected('invalid historical station bounds')
    paths=journal_files(directory);batch=read_events(directory,Cursor(paths[-min(max_files,len(paths))].name),max_records=max_records)
    if batch.pending_line or batch.capped:raise Rejected('historical journal baseline incomplete')
    session=False;current=None;drop=None;exit=None;grant=None;signals=[];matches=[];ids=set();bodies=set()
    for r in batch.records:
        d=r.data;k=d['event'];stamp=r.time
        if stamp>=before:continue
        if k=='LoadGame':session=True;current=None;drop=exit=grant=None;signals=[]
        elif k in ('Shutdown','Died','Resurrect'):session=False;current=None;drop=exit=grant=None;signals=[]
        elif k in ('Location','FSDJump','CarrierJump'):
            if not session:continue
            drop=exit=grant=None;signals=[]
            if d.get('Taxi') or d.get('Multicrew') or d.get('OnFoot'):current=None;continue
            try:current=System.from_event(d)
            except ValueError:current=None
        elif k=='FSSSignalDiscovered' and session and current==system and d.get('SystemAddress')==system.address and d.get('SignalName')==name and d.get('IsStation') is True:
            typ=d.get('SignalType')
            if isinstance(typ,str) and (typ.startswith('Station') or typ=='Outpost'):
                if 'BodyID' in d and type(d['BodyID']) is int:bodies.add(d['BodyID'])
                signals.append(r)
        elif k=='SupercruiseDestinationDrop' and session:
            drop=exit=grant=None
            mid=d.get('MarketID')
            if current==system and d.get('Type')==name and d.get('Threat')==0 and type(mid) is int and mid>0:
                drop=r;ids.add(mid)
        elif k=='SupercruiseExit' and session:
            if current==system and d.get('StarSystem')==system.name and d.get('SystemAddress')==system.address and d.get('Body')==name and d.get('BodyType')=='Station' and d.get('Taxi') is False and d.get('Multicrew') is False:
                bid=d.get('BodyID')
                if type(bid) is int and bid>0:bodies.add(bid)
                if drop is not None and bid==body and 0<=stamp-drop.time<=30:exit=r
                else:drop=exit=grant=None
            else:drop=exit=grant=None
        elif k=='DockingGranted' and session and drop is not None and exit is not None:
            if d.get('StationName')==name and d.get('MarketID')==drop.data['MarketID'] and type(d.get('LandingPad')) is int and d['LandingPad']>0 and 0<=stamp-exit.time<=600:grant=r
        elif k in ('DockingCancelled','Undocked','SupercruiseEntry'):
            drop=exit=grant=None
        elif k=='Docked' and session and current==system and d.get('StationName')==name and d.get('StarSystem')==system.name and d.get('SystemAddress')==system.address and d.get('Taxi') is False and d.get('Multicrew') is False:
            mid=d.get('MarketID')
            if type(mid) is int and mid>0:ids.add(mid)
            if (drop is not None and exit is not None and grant is not None and mid==drop.data['MarketID'] and 0<=stamp-grant.time<=900 and 0<=before-stamp<=max_history_age and signals):
                types={x.data['SignalType'] for x in signals};
                if len(types)!=1:raise Rejected('ambiguous historical station signal types')
                sig=signals[-1];typ=sig.data['SignalType']
                if FIXED_SIGNAL_TYPES.get(typ)!=d.get('StationType') or typ not in FIXED_SIGNAL_TYPES:raise Rejected('historical fallback only supports exact fixed orbital station class')
                matches.append(HistoricalIdentity(system,body,name,mid,typ,sig.identity,drop.identity,exit.identity,grant.identity,r.identity,stamp,exit.time))
            drop=exit=grant=None
    if bodies!={body} or len(ids)!=1:raise Rejected('historical station BodyID or MarketID missing/ambiguous')
    if not matches:raise Rejected('complete historical station visit proof missing')
    return matches[-1]


def verify_historical_station_target(directory,destination,*,foreground,ui,game_hwnd,foreground_hwnd,
                                     now=None,max_ui_age=15,max_records=10000,max_history_records=30000):
    """Explicit alternative verifier; the returned proof is visibly historical.
    Caller invokes only after closing the navigation panel and exact lock.
    """
    identity=_identity(destination);address,body,name=identity;now=time.monotonic() if now is None else now
    if not isinstance(ui,LockedStationUI) or ui.identity!=identity or game_hwnd!=ui.game_hwnd or foreground_hwnd!=game_hwnd or foreground is not True:
        raise Rejected('fresh verified locked station UI required')
    if not 0<max_ui_age<=30 or not math.isfinite(now) or not 0<=now-ui.captured_at<=max_ui_age:raise Rejected('locked station UI proof expired')
    visit=current_visit(directory,identity,max_records)
    if (visit.system,visit.session_time,visit.location_time)!=(ui.system,ui.session_time,ui.location_time):raise Rejected('station UI proof belongs to different current visit')
    h=historical_identity(directory,visit.system,body,name,before=visit.location_time,max_records=max_history_records)
    _read_status(directory,identity,foreground,session_time=visit.session_time,location_time=visit.location_time)
    _journal_unchanged(directory,visit.cursor,max_records)
    # journal_time remains ACTUAL prior event time; never stamp it as current.
    return HistoricalStationProof(visit.system,body,name,h.signal_type,h.exit_event,h.exit_time,visit.session_time,visit.location_time,h,ui)


def revalidate_historical_station_target(directory,destination,prior,*,foreground,game_hwnd,foreground_hwnd,now=None):
    if not isinstance(prior,HistoricalStationProof):raise Rejected('explicit historical proof missing')
    proof=verify_historical_station_target(directory,destination,foreground=foreground,ui=prior.ui,game_hwnd=game_hwnd,foreground_hwnd=foreground_hwnd,now=now)
    if proof!=prior:raise Rejected('historical station evidence changed')
    return proof
