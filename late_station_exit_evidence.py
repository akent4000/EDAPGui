"""Read-only delayed local station arrival receipts for Elite Dangerous.
No capture, waiting loops, input, or production control changes. A delayed
exit is a historical observation, never retrospective authority to steer.
"""
from dataclasses import dataclass
from trade_snapshot_adapter import Batch,Cursor,Rejected,read_events
from jump_runtime_adapter import _latest_session_cursor
from first_visit_station_evidence import LocalLeg,FIXED,_system,_human,_same_source,_healthy_module

MAX_LATE_EXIT=60
DISRUPT={'LoadGame','Shutdown','Died','Resurrect','FSDJump','CarrierJump','SupercruiseEntry','Undocked','StartJump','Interdicted','Interdiction','DockingCancelled','DockingDenied','ShipyardSwap','ShipyardBuy','ShipyardNew'}

@dataclass(frozen=True)
class ExitReceipt:
    leg:LocalLeg
    drop_id:str
    drop_time:int
    exit_id:str
    exit_time:int
    delay_seconds:int
    late:bool
    automatic_resume:bool=False

@dataclass(frozen=True)
class ExitScan:
    state:str  # pending_observation, ordinary_exit, late_exit_observed, timed_out
    receipt:ExitReceipt|None=None
    automatic_resume:bool=False
    input_authorized:bool=False

@dataclass(frozen=True)
class HistoricalReceipt:
    leg:LocalLeg
    source_docked:str
    loadout:str
    undocked:str
    sc_entry:str
    exit:ExitReceipt
    request:str
    grant:str
    docked:str
    market_id:int
    station_type:str
    body:int
    large_pads:int
    station_signal:str|None
    source:str='exact_local_journal_arrival'
    automatic_resume:bool=False
    input_authorized:bool=False


def require(ok,why):
    if not ok:raise Rejected(why)


def _contiguous(records,initial,cursor):
    require(isinstance(initial,Cursor) and isinstance(cursor,Cursor) and initial.file==cursor.file and cursor.sequence==initial.sequence+len(records),'journal sequence gap/rotation')
    prev=initial.offset
    for i,r in enumerate(records,1):
        require(r.file==initial.file and r.sequence==initial.sequence+i and r.offset>=prev,'journal record gap/rotation')
        prev=r.offset+1
    require(not records or cursor.offset>=prev,'invalid final cursor')


def reconcile_exit(leg,batch,*,start_cursor,wall_time,ordinary_limit=15):
    """Consume full exact batch from before the single expected Drop. Polling
    caller may read again from same original cursor up to 60s of Drop time;
    it must not authorize any action while waiting or after an ambiguous result.
    Exact positive late pair is recorded even if inspected well after arrival.
    """
    require(isinstance(batch,Batch) and not batch.capped and not batch.pending_line,'complete exit batch required')
    require(type(ordinary_limit) is int and 1<=ordinary_limit<MAX_LATE_EXIT,'invalid ordinary deadline')
    _contiguous(batch.records,start_cursor,batch.cursor)
    drop=exit=None
    for r in batch.records:
        d=r.data;k=d['event']
        require(k not in DISRUPT,'exit reconciliation disrupted: '+k)
        if k=='SupercruiseDestinationDrop':
            require(drop is None and d.get('Type')==leg.target and d.get('MarketID')==leg.expected_market and d.get('Threat')==0,'wrong or duplicate drop');drop=r
        elif k=='SupercruiseExit':
            require(drop is not None and exit is None and _system(d,leg.system) and _human(d) and d.get('Body')==leg.target and d.get('BodyID')==leg.body and d.get('BodyType')=='Station' and 0<=r.time-drop.time<=MAX_LATE_EXIT,'wrong, duplicate or unbounded late exit');exit=r
        elif k in ('DockingRequested','DockingGranted','Docked') and exit is None:raise Rejected('docking event before proven exit')
    require(drop is not None and drop.time<=wall_time+1,'exact drop not yet observed or timestamp ahead')
    if exit:
        require(exit.time<=wall_time+1,'exit timestamp ahead')
        delay=exit.time-drop.time;late=delay>ordinary_limit
        receipt=ExitReceipt(leg,drop.identity,drop.time,exit.identity,exit.time,delay,late)
        return ExitScan('late_exit_observed' if late else 'ordinary_exit',receipt)
    return ExitScan('timed_out' if wall_time-drop.time>MAX_LATE_EXIT else 'pending_observation')


def historical_receipt(directory,leg,*,max_records=10000):
    """Exact newest complete same-system Type9 source->destination chain in
    current journal session. Source docked, loadout, undead, SC entry, drop,
    exit, native request+grant and docked. No manufacturing current FSS,
    no claim of current target/ship; repeat still needs fresh UI/Status gate.
    """
    start=_latest_session_cursor(directory);b=read_events(directory,start,max_records=max_records)
    require(not b.capped and not b.pending_line,'history incomplete')
    _contiguous(b.records,start,b.cursor)
    sess=False;current=False;dock=load=undock=entry=None;matches=[];phase=[]
    for i,r in enumerate(b.records):
        d=r.data;k=d['event']
        if k=='LoadGame':sess=True;current=False;dock=load=undock=entry=None;phase=[];matches=[]
        elif k in ('Shutdown','Died','Resurrect'):sess=False;dock=load=undock=entry=None;phase=[]
        elif not sess:continue
        elif k in ('Location','FSDJump','CarrierJump'):
            current=_system(d,leg.system) and _human(d);dock=load=undock=entry=None;phase=[]
        elif k=='Docked' and entry is None:
            dock=r if current and _system(d,leg.system) and _same_source(d,leg) and d.get('StationType') in FIXED else None;load=undock=None
        elif k=='Loadout' and dock is not None and undock is None:
            load=r if d.get('ShipID')==leg.ship_id and d.get('Ship','').lower()==leg.ship_type and _healthy_module(d,'int_supercruiseassist') and _healthy_module(d,'int_dockingcomputer_advanced') else None
        elif k in ('ShipyardSwap','ShipyardBuy','ShipyardNew') and undock is None:load=None
        elif k=='Undocked' and entry is None:
            if dock is not None and load is not None and _same_source(d,leg) and dock.time<=load.time<=r.time:undock=r
            else:dock=load=undock=None
        elif k=='SupercruiseEntry' and entry is None:
            if undock is not None and current and _human(d) and _system(d,leg.system) and undock.time<=r.time:entry=r;phase=[]
            else:dock=load=undock=None
        elif entry is not None:
            if k in DISRUPT: dock=load=undock=entry=None;phase=[];continue
            phase.append(r)
            if k=='Docked':
                try:
                    # Scope receipt to the exact complete sequence ending at this Docked.
                    c=Cursor(entry.file,entry.offset+1,entry.sequence)
                    end=Cursor(r.file,r.offset+1,r.sequence)
                    part=Batch(tuple(phase),end)
                    result=reconcile_exit(leg,part,start_cursor=c,wall_time=r.time)
                    require(result.receipt is not None,'exit proof missing')
                    ex=result.receipt;requests=[x for x in phase if x.data['event']=='DockingRequested'];grants=[x for x in phase if x.data['event']=='DockingGranted']
                    require(len(requests)==len(grants)==1,'unique request/grant missing');req,grant=requests[0],grants[0]
                    rd,gd=req.data,grant.data;typ=d.get('StationType');pads=rd.get('LandingPads',{}).get('Large');
                    require(typ in FIXED and type(pads) is int and pads>0 and d.get('LandingPads',{}).get('Large')==pads,'fixed station large pad proof missing')
                    require(all(x.get('StationName')==leg.target and x.get('MarketID')==leg.expected_market and x.get('StationType')==typ for x in (rd,gd,d)) and _system(d,leg.system) and _human(d),'station/market conflict')
                    require(type(gd.get('LandingPad')) is int and gd['LandingPad']>0 and ex.exit_time<=req.time<=grant.time<=r.time and req.sequence<grant.sequence<r.sequence and grant.time-ex.exit_time<=600 and r.time-grant.time<=900,'request/grant chronology invalid')
                    sig=[x for x in phase if x.data['event']=='FSSSignalDiscovered' and x.data.get('SignalName')==leg.target and x.data.get('SystemAddress')==leg.system.address and x.data.get('IsStation') is True and str(x.data.get('SignalType','')).startswith('Station')]
                    require(len({x.data.get('SignalType') for x in sig})<=1,'conflicting station FSS types')
                    matches.append(HistoricalReceipt(leg,dock.identity,load.identity,undock.identity,entry.identity,ex,req.identity,grant.identity,r.identity,leg.expected_market,typ,leg.body,pads,sig[-1].identity if sig else None))
                except Rejected:pass
                dock=r if current and _same_source(d,leg) and _system(d,leg.system) else None;load=undock=entry=None;phase=[]
    require(matches,'no exact historical same-system receipt');return matches[-1]
