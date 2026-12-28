"""Read-only evidence adapter for Elite Dangerous game hyperspace validation.
No capture, control, network, or writes. Uses complete journal records and stable
local Status/NavRoute snapshots. Never infers an unknown FSD maximum fuel value.
"""
from dataclasses import dataclass,replace
import hashlib,json,math,os,re,time
from pathlib import Path
from jump_validation_lab import System,Observation
from trade_snapshot_adapter import Cursor,Batch,read_events,journal_files,timestamp,Rejected,MAX_SNAPSHOT

class TransientSnapshot(Rejected):
    """Retryable local read race only; never authorizes or repeats game input."""

MAX_SNAPSHOT_RETRIES=3
MAX_REREAD_WAIT=.35
MAX_TRANSIENT_FUTURE=2.5

# Pinned public EDCD source: d0f20ca17805588d77c1978fff99a01280dc2d22
# modules/standard/frame_shift_drive.json: stock 4A SCO edID129030588,
# catalog cost 1932096, maxfuel 3.2. The Type-6's actual receipt was
# 1883794, whereas its Loadout Value remained the old 19381; that value
# is NOT a catalog cost and is not sufficient proof by itself.
STOCK_4A_ITEM='int_hyperdrive_overcharge_size4_class5'
STOCK_4A_SOURCE='EDCD/coriolis-data@d0f20ca17805588d77c1978fff99a01280dc2d22 stock 4A SCO edID129030588; exact Type-6 ModuleBuy followed by unengineered Loadout'

@dataclass(frozen=True)
class StockPurchaseProof:
    sequence: int
    stamp: int
    ship_id: int
    item: str
    price: int
    loadout_sequence: int=0
    fingerprint: str=''

@dataclass(frozen=True)
class LoadoutInfo:
    ship: str
    ship_id: int
    fuel_capacity: float
    fsd_item: str
    fsd_fingerprint: str
    journal_max_fuel: float | None = None
    fsd_value: int | None = None
    fsd_engineered: bool = False
    stock_purchase: StockPurchaseProof | None = None

@dataclass(frozen=True)
class FuelBound:
    value: float
    source: str
    fsd_item: str
    fsd_fingerprint: str

@dataclass(frozen=True)
class DirectTargetRetention:
    """One same-system direct-target clear/replot chain; never a new FSDTarget."""
    current: System
    target: System
    loadout: LoadoutInfo
    target_sequence: int
    target_stamp: int
    clear_sequence: int=0
    clear_stamp: int=0
    replot_sequence: int=0
    replot_stamp: int=0

@dataclass(frozen=True)
class JournalContext:
    current: System | None=None
    current_stamp: int | None=None
    loadout: LoadoutInfo | None=None
    ship_id: int | None=None
    load_game_stamp: int | None=None
    route_status: str='unknown'
    route_stamp: int | None=None
    journal_target: System | None=None
    session_active: bool=False
    sequence: int=0
    pending_stock_purchase: StockPurchaseProof | None=None
    direct_retention: DirectTargetRetention | None=None

@dataclass(frozen=True)
class Evidence:
    observation: Observation
    batch: Batch
    loadout: LoadoutInfo
    status_event_age: float
    status_mtime_age: float
    route_event_age: float | None
    location_event_age: float
    status_after_location: bool
    status_matches_journal_target: bool
    wall_time: float
    observed_at: float
    snapshot_retries: int=0
    snapshot_retry_reason: str=""
    target_evidence_source: str="none"
    invalidate_direct_retention: bool=False

    @property
    def cursor(self):return self.batch.cursor
    @property
    def ready_baseline(self):
        return not self.batch.pending_line and not self.batch.capped and self.status_after_location and self.status_matches_journal_target


def _number(value,label,*,positive=False):
    if type(value) not in (int,float) or not math.isfinite(value) or value<0 or (positive and value<=0):raise Rejected(f'invalid {label}')
    return float(value)

def _integer(value,label):
    if type(value) is not int or value<0:raise Rejected(f'invalid {label}')
    return value


def loadout_from_event(d):
    ship=d.get('Ship');sid=_integer(d.get('ShipID'),'ShipID')
    if not isinstance(ship,str) or not ship:raise Rejected('invalid ship')
    cap=d.get('FuelCapacity')
    if isinstance(cap,dict):cap=cap.get('Main')
    cap=_number(cap,'main fuel capacity',positive=True)
    modules=d.get('Modules')
    if not isinstance(modules,list):raise Rejected('missing Loadout modules')
    fsds=[m for m in modules if isinstance(m,dict) and str(m.get('Slot','')).casefold()=='frameshiftdrive']
    if len(fsds)!=1:raise Rejected('missing or duplicate FSD module')
    fsd=fsds[0];item=fsd.get('Item')
    if not isinstance(item,str) or not item or not item.casefold().startswith('int_hyperdrive'):raise Rejected('unknown FSD module')
    engineering=fsd.get('Engineering')
    if engineering is not None and not isinstance(engineering,dict):raise Rejected('malformed FSD engineering')
    try:fingerprint=hashlib.sha256(json.dumps({'item':item,'engineering':engineering},sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    except (TypeError,ValueError) as exc:raise Rejected('invalid FSD engineering data') from exc
    values=[]
    # The field/modifier is used only when actually present in trusted journal.
    if 'MaxFuelPerJump' in fsd:values.append(_number(fsd['MaxFuelPerJump'],'FSD max fuel',positive=True))
    if engineering:
        modifiers=engineering.get('Modifiers',[])
        if not isinstance(modifiers,list):raise Rejected('malformed FSD modifiers')
        for m in modifiers:
            if isinstance(m,dict) and m.get('Label')=='FSDMaxFuelPerJump':values.append(_number(m.get('Value'),'FSD max fuel modifier',positive=True))
    if values and (max(values)-min(values)>1e-6 or max(values)>cap):raise Rejected('conflicting FSD max fuel evidence')
    value=fsd.get('Value')
    if value is not None:value=_integer(value,'FSD module value')
    return LoadoutInfo(ship,sid,cap,item,fingerprint,values[0] if values else None,value,bool(engineering))


def _exact_type6_stock_loadout(info):
    stock_fp=hashlib.sha256(json.dumps({'item':info.fsd_item,'engineering':None},sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    return (info.ship.casefold()=='type6' and info.ship_id==12
            and info.fsd_item.casefold()==STOCK_4A_ITEM and info.fsd_value==19381
            and info.fuel_capacity==16 and not info.fsd_engineered
            and info.fsd_fingerprint==stock_fp)

def _exact_type6_purchase(d,context,record):
    if (context.session_active and context.ship_id==12
            and d.get('Ship')=='type6' and type(d.get('ShipID')) is int and d['ShipID']==12
            and d.get('Slot')=='FrameShiftDrive'
            and d.get('BuyItem')=='$int_hyperdrive_overcharge_size4_class5_name;'
            and type(d.get('BuyPrice')) is int and d['BuyPrice']==1883794
            and d.get('StoredItem')=='$int_hyperdrive_size4_class1_name;'):
        return StockPurchaseProof(record.sequence,record.time,12,STOCK_4A_ITEM,1883794)
    return None

def resolve_fuel_bound(loadout,verified=None):
    """Use explicit journal maximum or a caller-verified matching module bound."""
    if loadout.journal_max_fuel is not None:
        return FuelBound(loadout.journal_max_fuel,'Loadout explicit FSD max fuel evidence',loadout.fsd_item,loadout.fsd_fingerprint)
    # Exact stock 6A SCO match verified by the parent against EDCD's
    # Coriolis data (module edID 129030596, value 19415437, maxfuel 8.3).
    # Never infer other modules or engineered maximums from size/class alone.
    if verified is None and loadout.fsd_item.casefold()=='int_hyperdrive_overcharge_size6_class5' and loadout.fsd_value==19415437 and not loadout.fsd_engineered and loadout.fuel_capacity>=8.3:
        return FuelBound(8.3,'EDCD/coriolis-data modules/standard/frame_shift_drive.json (stock 6A SCO, edID 129030596, value 19415437)',loadout.fsd_item,loadout.fsd_fingerprint)
    p=loadout.stock_purchase
    if (verified is None and _exact_type6_stock_loadout(loadout)
            and isinstance(p,StockPurchaseProof) and p.ship_id==loadout.ship_id
            and p.item==STOCK_4A_ITEM and p.price==1883794
            and 0<p.sequence<p.loadout_sequence and p.fingerprint==loadout.fsd_fingerprint):
        return FuelBound(3.2,STOCK_4A_SOURCE,loadout.fsd_item,loadout.fsd_fingerprint)
    if not isinstance(verified,FuelBound) or verified.fsd_item!=loadout.fsd_item or verified.fsd_fingerprint!=loadout.fsd_fingerprint or not isinstance(verified.source,str) or not verified.source.strip():
        raise Rejected('FSD max fuel not verified for exact module/engineering')
    value=_number(verified.value,'verified FSD fuel bound',positive=True)
    if value>loadout.fuel_capacity:raise Rejected('FSD fuel bound exceeds main tank capacity')
    return replace(verified,value=value)


def apply_records(context,records):
    for record in records:
        if record.sequence!=context.sequence+1:raise Rejected('journal context discontinuity')
        d=record.data;e=d.get('event');stamp=record.time
        # The retained candidate belongs to a single unchanged session/location/
        # loadout, even if a replacement Loadout happens to have the same item.
        if e in ('Shutdown','Died','Resurrect','Location','FSDJump','CarrierJump',
                 'Loadout','ShipyardSwap','ShipyardBuy','ShipyardNew','ModuleBuy','ModuleSell',
                 'ModuleSwap','EngineerCraft','ModuleStore','ModuleRetrieve','MassModuleStore'):
            context=replace(context,direct_retention=None)
        if e=='LoadGame':
            sid=_integer(d.get('ShipID'),'LoadGame ShipID')
            context=JournalContext(ship_id=sid,load_game_stamp=stamp,session_active=True,sequence=context.sequence)
        elif e in ('Shutdown','Died','Resurrect'):
            context=replace(context,current=None,current_stamp=None,loadout=None,session_active=False,journal_target=None,route_status='unknown',route_stamp=None,pending_stock_purchase=None)
        elif e in ('Location','FSDJump','CarrierJump'):
            if d.get('Taxi') or d.get('Multicrew') or d.get('OnFoot'):
                context=replace(context,current=None,current_stamp=None)
            else:
                try:system=System.from_event(d)
                except ValueError as exc:raise Rejected('invalid journal current system') from exc
                # CarrierJump while docked will fail the preflight game-state gate;
                # still keep the actual system identity truthful.
                context=replace(context,current=system,current_stamp=stamp)
        elif e=='Loadout':
            info=loadout_from_event(d)
            if context.ship_id is not None and context.ship_id!=info.ship_id:raise Rejected('Loadout ShipID disagreement')
            pending=context.pending_stock_purchase
            prior=context.loadout.stock_purchase if context.loadout is not None else None
            if _exact_type6_stock_loadout(info):
                if (pending is not None and pending.ship_id==info.ship_id
                        and 0<=stamp-pending.stamp<=120 and pending.sequence<record.sequence):
                    info=replace(info,stock_purchase=replace(pending,loadout_sequence=record.sequence,fingerprint=info.fsd_fingerprint))
                elif (prior is not None and prior.fingerprint==info.fsd_fingerprint and prior.ship_id==info.ship_id):
                    info=replace(info,stock_purchase=prior)
            context=replace(context,loadout=info,ship_id=info.ship_id,pending_stock_purchase=None)
        elif e in ('ShipyardSwap','ShipyardBuy','ShipyardNew'):
            # Do not reuse a prior fuel bound through a ship/module change.
            context=replace(context,ship_id=None,loadout=None,pending_stock_purchase=None)
        elif e in ('ModuleBuy','ModuleSell','ModuleSwap','EngineerCraft','ModuleStore','ModuleRetrieve','MassModuleStore'):
            pending=_exact_type6_purchase(d,context,record) if e=='ModuleBuy' else None
            context=replace(context,loadout=None,pending_stock_purchase=pending)
        elif e=='NavRoute':
            p=context.direct_retention
            # Only one explicit clear -> replot, in the same bounded chain.
            retained=(replace(p,replot_sequence=record.sequence,replot_stamp=stamp)
                      if p is not None and context.route_status=='cleared' and p.clear_sequence
                      and not p.replot_sequence and p.target_sequence<p.clear_sequence<record.sequence
                      and p.target_stamp<=p.clear_stamp<=stamp<=p.target_stamp+180
                      and context.current==p.current and context.loadout==p.loadout
                      else None)
            context=replace(context,route_status='active',route_stamp=stamp,direct_retention=retained)
        elif e=='NavRouteClear':
            p=context.direct_retention
            retained=(replace(p,clear_sequence=record.sequence,clear_stamp=stamp)
                      if p is not None and context.route_status=='active' and not p.clear_sequence
                      and context.journal_target==p.target and p.target_sequence<record.sequence
                      and p.target_stamp<=stamp<=p.target_stamp+180
                      and context.current==p.current and context.loadout==p.loadout else None)
            context=replace(context,route_status='cleared',route_stamp=stamp,journal_target=None,direct_retention=retained)
        elif e=='FSDTarget':
            try:target=System.from_event(d,'Name')
            except ValueError as exc:raise Rejected('invalid journal FSD target') from exc
            # A bare selected system, bool, or multi-jump target cannot be
            # retained. The source must have explicitly reported exactly 1.
            retained=(DirectTargetRetention(context.current,target,context.loadout,record.sequence,stamp)
                      if context.session_active and context.route_status=='active'
                      and context.current is not None and target.address!=context.current.address
                      and context.loadout is not None and context.ship_id==context.loadout.ship_id
                      and type(d.get('RemainingJumpsInRoute')) is int and d['RemainingJumpsInRoute']==1
                      else None)
            context=replace(context,journal_target=target,direct_retention=retained)
        context=replace(context,sequence=record.sequence)
    return context


def _stable_json(path):
    """Reject torn/replaced snapshots, rather than silently using cached values."""
    try:
        with path.open('rb',buffering=0) as f:
            before=os.fstat(f.fileno())
            # Bound small snapshot reads by the observed size; retain the hard
            # global limit and read one extra byte to catch possible growth.
            raw=f.read(min(before.st_size+1,MAX_SNAPSHOT+1));after=os.fstat(f.fileno())
        current=path.stat()
        identity=lambda s:(s.st_ino,s.st_size,s.st_mtime_ns)
        if identity(before)!=identity(after) or identity(after)!=identity(current):raise TransientSnapshot(f'{path.name} changed while reading')
        if len(raw)>MAX_SNAPSHOT or before.st_size>MAX_SNAPSHOT:raise Rejected(f'{path.name} oversized')
        if len(raw)!=before.st_size:raise TransientSnapshot(f'{path.name} changed while reading')
        try:data=json.loads(raw.decode('utf-8-sig'))
        except (UnicodeError,json.JSONDecodeError) as exc:
            # Writer can be paused between truncation and the final JSON byte.
            # Only a just-written, malformed snapshot is eligible for a short
            # reread. Old/corrupt content is never treated as usable evidence.
            if 0<=time.time()-current.st_mtime<=.35:raise TransientSnapshot(f'{path.name} incomplete during recent write') from exc
            raise Rejected(f'{path.name} invalid JSON') from exc
    except TransientSnapshot:raise
    except (OSError,ValueError,TypeError) as exc:raise Rejected(f'{path.name} unavailable or invalid') from exc
    if not isinstance(data,dict):raise Rejected(f'{path.name} must be a JSON object')
    return data,current.st_mtime


def _latest_session_cursor(directory):
    paths=journal_files(directory);latest=paths[-1]
    match=re.fullmatch(r'(Journal\..+)\.\d+\.log',latest.name)
    if match:
        prefix=match.group(1)+'.'
        same=[p for p in paths if p.name.startswith(prefix)]
        if same:return Cursor(same[0].name)
    return Cursor(latest.name)


class JumpEvidenceAdapter:
    def __init__(self,directory,*,max_records=10000):
        self.directory=Path(directory);self.max_records=max_records
        self.cursor=None;self.context=JournalContext();self.pending=False

    def initialize(self):
        """Replay latest game session to the exact complete-line tail.
        No pending lines or capped backlog may establish an initial baseline.
        """
        start=_latest_session_cursor(self.directory)
        batch=read_events(self.directory,start,max_records=self.max_records)
        if batch.capped or batch.pending_line:raise Rejected('initial journal tail incomplete or capped')
        context=apply_records(JournalContext(),batch.records)
        if not context.session_active or context.current is None or context.loadout is None:raise Rejected('latest session lacks current system or confirmed Loadout')
        self.cursor=batch.cursor;self.context=context;self.pending=False
        return context

    def _route(self,context,wall):
        path=self.directory/'NavRoute.json'
        if context.route_status=='cleared':
            # The journal may report route clear before the file disappears.
            # A newer contradictory file must not be interpreted as a known route.
            if path.exists():
                data,_=_stable_json(path);stamp=timestamp(data.get('timestamp'))
                if context.route_stamp is None or stamp>context.route_stamp:raise Rejected('route file newer than journal clear')
            return (),None,None
        if context.route_status!='active':raise Rejected('NavRoute not confirmed by session journal')
        data,_=_stable_json(path)
        if data.get('event')!='NavRoute':raise Rejected('invalid NavRoute event')
        stamp=timestamp(data.get('timestamp'))
        if stamp>wall+1 or (context.route_stamp is not None and stamp<context.route_stamp):raise Rejected('NavRoute timestamp disagreement')
        raw=data.get('Route')
        if not isinstance(raw,list) or not raw:raise Rejected('NavRoute missing route')
        try:route=tuple(System.from_event(x) for x in raw)
        except (ValueError,AttributeError,TypeError) as exc:raise Rejected('invalid route system') from exc
        if len({s.address for s in route})!=len(route):raise Rejected('duplicate route systems')
        return route,max(0.,wall-stamp),stamp

    def _snapshot(self,context,batch,start,foreground,aligned,unobstructed):
        if not context.session_active or context.current is None or context.loadout is None:raise Rejected('current game session/loadout unverified')
        raw,mtime=_stable_json(self.directory/'Status.json');wall=time.time()
        if raw.get('event')!='Status':raise Rejected('invalid Status event')
        stamp=timestamp(raw.get('timestamp'))
        if context.load_game_stamp is not None and stamp<context.load_game_stamp:
            raise Rejected(f'Status predates latest LoadGame: stamp={stamp}, session={context.load_game_stamp}')
        future=max(stamp-wall,mtime-wall)
        if future>1:
            detail=f'Status time ahead: event-wall={stamp-wall:+.3f}s, mtime-wall={mtime-wall:+.3f}s, event-mtime={stamp-mtime:+.3f}s'
            # Keep the original one-second acceptance bound. A narrowly future
            # snapshot can be reread, not corrected, cached or accepted early.
            if future<=MAX_TRANSIENT_FUTURE:raise TransientSnapshot(detail)
            raise Rejected(detail)
        if context.current_stamp is None or context.current_stamp>wall+1:raise Rejected('current-system journal timestamp invalid')
        flags=_integer(raw.get('Flags'),'Status flags');flags2=_integer(raw.get('Flags2'),'Status flags2');focus=_integer(raw.get('GuiFocus'),'Status focus')
        fuel=raw.get('Fuel')
        if not isinstance(fuel,dict):raise Rejected('Status fuel missing')
        main=_number(fuel.get('FuelMain'),'Status main fuel')
        if main>context.loadout.fuel_capacity:raise Rejected('Status fuel exceeds tank')
        target=None;dest=raw.get('Destination')
        if dest is not None:
            if not isinstance(dest,dict):raise Rejected('invalid Status Destination')
            body=_integer(dest.get('Body'),'Destination Body');address=_integer(dest.get('System'),'Destination System')
            # A local station/body selection is not an exact hyperspace target.
            if body==0 and address and address!=context.current.address:
                try:target=System(dest.get('Name'),address)
                except ValueError as exc:raise Rejected('invalid remote Status target') from exc
        route,route_age,route_file_stamp=self._route(context,wall)
        match=target is not None and target==context.journal_target
        source='journal_fsdtarg' if match else 'none'
        invalidate=False
        p=context.direct_retention
        if (not match and context.journal_target is None and p is not None
                and p.replot_sequence and context.route_status=='active'):
            # Independent current raw route + fresh-after-replot Status,
            # exact source/destination, no inferred target or stale file.
            consistent=(context.current==p.current and context.loadout==p.loadout
                        and context.ship_id==p.loadout.ship_id
                        and context.route_stamp==p.replot_stamp==route_file_stamp
                        and route==(p.current,p.target)
                        and p.target_sequence<p.clear_sequence<p.replot_sequence<=context.sequence
                        and p.target_stamp<=p.clear_stamp<=p.replot_stamp<=p.target_stamp+180)
            if not consistent:
                invalidate=True
            elif stamp>=p.replot_stamp:
                match=(target==p.target)
                if match:source='retained_direct_target_after_replot'
                else:invalidate=True
            # A preceding Status event (write not yet observed) cannot match,
            # but a subsequent fresh conflicting Status permanently drops it.
        end=time.monotonic()
        observation=Observation(context.current,target,route,flags,flags2,focus,foreground is True,end-start,main,context.loadout.fuel_capacity,aligned is True,unobstructed is True)
        return Evidence(observation,batch,context.loadout,max(0.,wall-stamp),max(0.,wall-mtime),route_age,max(0.,wall-context.current_stamp),stamp>=context.current_stamp,match,wall,end,target_evidence_source=source,invalidate_direct_retention=invalidate)

    def poll(self,*,foreground,aligned=False,unobstructed=False):
        """Return a fresh read-only snapshot and contiguous post-cursor records.
        No state commits if a read/consistency error occurs. A bounded local
        reread may recover a recent torn write or narrowly future timestamp;
        it never changes the acceptance cutoff or retries gameplay input. An
        armed caller must fail closed if this read-only recovery is exhausted.
        """
        if self.cursor is None:raise Rejected('initialize adapter before poll')
        start=time.monotonic();cursor=self.cursor;context=self.context;records=[]
        retries=0;retry_reason="";races=0
        for _ in range(7):
            remaining=self.max_records-len(records)
            if remaining<=0:raise Rejected('journal polling capped')
            batch=read_events(self.directory,cursor,max_records=remaining)
            if batch.capped:raise Rejected('journal polling capped')
            context=apply_records(context,batch.records);records.extend(batch.records);cursor=batch.cursor
            try:
                evidence=self._snapshot(context,Batch(tuple(records),cursor,batch.pending_line),start,foreground,aligned,unobstructed)
            except TransientSnapshot as exc:
                retry_reason=str(exc)
                remaining_wait=MAX_REREAD_WAIT-(time.monotonic()-start)
                if retries>=MAX_SNAPSHOT_RETRIES or remaining_wait<=0:
                    raise Rejected(f'Snapshot reread exhausted after {retries} retries: {retry_reason}') from exc
                delay=min(remaining_wait,.06*(retries+1))
                retries+=1
                time.sleep(delay)
                continue
            # Ensure no complete new journal event slipped between snapshots.
            remaining=self.max_records-len(records)
            if remaining<=0:raise Rejected('journal polling capped')
            tail=read_events(self.directory,cursor,max_records=remaining)
            if tail.capped:raise Rejected('journal polling capped')
            if tail.records:
                races+=1
                if races>=3:raise Rejected('journal changed during every snapshot attempt')
                context=apply_records(context,tail.records);records.extend(tail.records);cursor=tail.cursor
                continue
            final=Batch(tuple(records),tail.cursor,tail.pending_line or batch.pending_line)
            age=time.monotonic()-start
            if age>.5:raise Rejected(f'Snapshot read exceeded freshness budget: {age:.3f}s')
            evidence=replace(evidence,batch=final,observation=replace(evidence.observation,age=age),snapshot_retries=retries,snapshot_retry_reason=retry_reason)
            if evidence.invalidate_direct_retention:
                context=replace(context,direct_retention=None)
            self.context=context;self.cursor=final.cursor;self.pending=final.pending_line
            return evidence
        raise Rejected('journal changed during every snapshot attempt')
