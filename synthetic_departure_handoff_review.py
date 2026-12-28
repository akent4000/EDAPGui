"""Synthetic-only read-only departure handoff consistency review.

No durable lineage exists in current RouteTask API. This module checks supplied
artificial lineage by replaying pure departure functions; never verifies an
actual durable issue/receipt or authorizes a game action. No IO, sender, CAS,
RouteTask mutation, restore, or next-stage invocation.
"""
from dataclasses import dataclass,asdict
from copy import deepcopy
import math
import json

from elite_task_plan import Task,parse_task
from route_task_orchestrator import DepartureHandoff,Resources
from departure_task_runtime import (Checkpoint,View,LaunchProof,DepartureProof,Phase,
    read_baseline,prepare,claim,observe,_view)
from trade_snapshot_adapter import Batch,Cursor,Record,timestamp
from jump_validation_lab import System
from station_service_validation import ORDER,EVENT
from EDAP_data import FlagsDocked,FlagsLandingGearDown,FlagsFsdMassLocked
from multi_jump_sequence import _contiguous

SCHEMA='edap.synthetic-departure-lineage.v1'
MAX_OBSERVATIONS=64
MAX_RECORDS=5000

class InvalidSynthetic(ValueError):pass

def need(ok):
    if not ok:raise InvalidSynthetic()

def finite(v):
    if type(v) not in (int,float):return False
    try:return math.isfinite(v)
    except (OverflowError,TypeError,ValueError):return False

@dataclass(frozen=True)
class PreparedSample:
    view:View
    proof:LaunchProof
    now:float
    wall:float
    checkpoint:Checkpoint

@dataclass(frozen=True)
class ClaimedSample:
    view:View
    proof:LaunchProof
    now:float
    wall:float
    checkpoint:Checkpoint

@dataclass(frozen=True)
class ObservedSample:
    view:View
    batch:Batch
    proof:DepartureProof
    now:float
    wall:float
    checkpoint:Checkpoint

@dataclass(frozen=True)
class SyntheticLineage:
    schema:str
    session:Batch
    prepared:PreparedSample
    issued:ClaimedSample
    observations:tuple[ObservedSample,...]

@dataclass(frozen=True)
class SyntheticCurrent:
    view:View
    session:Batch
    raw_route:dict
    resources:Resources
    now:float
    wall:float

@dataclass(frozen=True)
class Verdict:
    synthetic_completion_verified:bool
    synthetic_current_context_verified:bool
    reason:str
    next_pending_index:int|None=None
    synthetic_only:bool=True
    durable_lineage_verified:bool=False
    live_context_verified:bool=False
    dispatch_available:bool=False
    automatic_resume:bool=False
    authorization:bool=False


def _one(records,identity):
    matches=[r for r in records if r.identity==identity]
    need(len(matches)==1)
    return matches[0]


def _prefix(route,task,handoff,session):
    """Check original immutable synthetic snapshot and full supplied prefix."""
    need(type(route) is dict and type(task) is Task and type(handoff) is DepartureHandoff)
    # Revalidate the canonical parsed synthetic task, including digest and
    # original reserves/deadlines; a dataclass replace must not loosen them.
    raw={'version':1,'stages':[{k:v for k,v in asdict(st).items() if v is not None} for st in task.stages],
         'stop':{k:getattr(task,k) for k in ('cycles','max_seconds','max_age','min_fuel','credit_reserve')}}
    need(parse_task(json.dumps(raw))==task)
    cp=handoff.checkpoint
    need(type(cp) is Checkpoint and cp.phase==Phase.PREPARED and cp.revision==0
         and route['schema_version']==1 and route['phase']=='departure_prepared'
         and route['task_digest']==task.digest==handoff.task_digest
         and route['index']==handoff.stage_index and type(route['index']) is int
         and 1<=route['index']<task.total and route['total']==task.total
         and route['departure_handoff']==asdict(handoff)
         and route['cursor']==asdict(cp.cursor) and cp.cursor==cp.baseline.cursor
         and route['pending_jump'] is None and route['pending_trade'] is None
         and route['unconfirmed_arrival'] is None and route['automatic_resume'] is False
         and route['autonomous_route_verified'] is False
         and handoff.dispatch_available is False and handoff.automatic_resume is False)
    index=route['index'];prior=task.stage(index-1);next_=task.stage(index)
    need(route['pending_stages']==[asdict(task.stage(i)) for i in range(index,task.total)]
         and prior.kind in ('buy','sell') and next_.kind=='fly_to_system'
         and len(handoff.exact_route)==2 and handoff.exact_route==(cp.baseline.target.current,cp.baseline.target.next_system)
         and next_.system==cp.baseline.target.next_system.name)
    need(type(session) is Batch and not session.pending_line and not session.capped
         and 0<len(session.records)<=MAX_RECORDS and session.cursor==cp.cursor)
    need(read_baseline(cp.baseline.target,next_,session)==cp.baseline)
    station=route['station'];svc=station['servicing'];target=cp.baseline.target
    need(station['phase']=='complete' and station['ready_for_next_stage'] is True
         and station['pending'] is None and station['automatic_resume'] is False
         and station['target']['system']==asdict(target.current)
         and station['target']['station']==target.station and station['market_id']==target.market_id
         and svc['phase']=='complete' and svc['current_cost'] is None
         and svc['expected_action'] is None and tuple(svc['results'])==ORDER
         and svc['docked_event']==station['docked'])
    dock=_one(session.records,cp.baseline.location_event)
    need(svc['docked_cursor']=={'generation':dock.file,'sequence':dock.sequence}
         and station['docked']==f"{dock.file}:{dock.sequence}:Docked:{dock.data['timestamp']}")
    # Original public milestone fixture uses Music placeholders for some
    # receipts. This validator does not infer those receipts; a richer
    # artificial fixture must explicitly supply the service evidence records.
    service_sequences=[]
    for action in ORDER:
        result=svc['results'][action]
        need(type(result['already_full']) is bool and type(result['cost']) is int
             and type(result['actual_debit']) is int and result['cost']>=0 and result['actual_debit']>=0)
        need(result['cost']>0 and (result['actual_debit']==result['cost'] or
             action=='repair' and result['cost']>=2 and result['actual_debit']==result['cost']-1))
        if result['already_full']:
            # No actual visual evidence for this proof in current lineage format.
            raise InvalidSynthetic()
        ident=svc['journal_events'][action]
        matches=[r for r in session.records if f"{r.file}:{r.sequence}:{r.data.get('event')}:{r.data.get('timestamp','')}"==ident]
        need(len(matches)==1 and matches[0].sequence>dock.sequence
             and matches[0].data.get('event')==EVENT[action] and matches[0].data.get('Cost')==result['cost'])
        service_sequences.append(matches[0].sequence)
        if action=='refuel':
            need(finite(matches[0].data.get('Amount')) and matches[0].data['Amount']>0)
    need(sum(svc['results'][a]['actual_debit'] for a in ORDER)==svc['actual_total']
         and sum(svc['results'][a]['cost'] for a in ORDER)==svc['quoted_total']
         and svc['initial_balance']-svc['actual_total']==svc['balance'])
    commits=route['trade_commits']
    need(type(commits) is list and bool(commits))
    c=commits[-1];done=c['task'];order=done['order']
    need(c['index']==index-1 and done['phase']=='committed'
         and done['event_id']==handoff.committed_trade_event and done['actual_quantity']==prior.amount
         and (order['system'],order['station'],order['market'],order['side'],order['commodity'],order['amount'])
             ==(prior.system,prior.station,prior.market,prior.kind,prior.commodity,prior.amount)
         and prior.system==target.current.name and prior.station==target.station and prior.market==target.market_id)
    receipt=_one(session.records,handoff.committed_trade_event)
    need(dock.sequence<service_sequences[0]<service_sequences[1]<service_sequences[2]<receipt.sequence)
    need(receipt.data.get('event')==('MarketBuy' if prior.kind=='buy' else 'MarketSell')
         and receipt.data.get('Type')==prior.commodity and receipt.data.get('Count')==prior.amount
         and receipt.data.get('MarketID')==target.market_id
         and c['cursor']['file']==receipt.file and c['cursor']['sequence']==receipt.sequence
         and c['cursor']['offset']>receipt.offset)
    price=done['unit_price']
    need(type(price) is int and price>0
         and receipt.data.get('BuyPrice' if prior.kind=='buy' else 'SellPrice')==price
         and receipt.data.get('TotalCost' if prior.kind=='buy' else 'TotalSale')==price*prior.amount)
    plotted=_one(session.records,handoff.route_event);targeted=_one(session.records,handoff.target_event)
    need(plotted.offset==c['cursor']['offset'] and plotted.data.get('event')=='NavRoute' and targeted.data.get('event')=='FSDTarget'
         and System.from_event(targeted.data,'Name')==target.next_system
         and c['cursor']['sequence']<plotted.sequence<=targeted.sequence<=cp.cursor.sequence)
    # No later interference before the prepared departure; same boundary the
    # original RouteTask required, not a reconstruction of omitted live events.
    tail=[r for r in session.records if r.sequence>c['cursor']['sequence']]
    need(all(r in (plotted,targeted) or r.data.get('event')=='Music' for r in tail))
    loadout=_one(session.records,cp.baseline.loadout_event)
    return index,receipt,plotted,targeted,loadout


def _current_target(view,target):
    d=view.status['Destination']
    need(type(d.get('Body')) is int and d['Body']==0
         and d.get('System')==target.next_system.address and d.get('Name')==target.next_system.name)


def _lineage(task,handoff,recorded,plotted,targeted):
    need(type(recorded) is SyntheticLineage and recorded.schema==SCHEMA
         and type(recorded.prepared) is PreparedSample and type(recorded.issued) is ClaimedSample
         and type(recorded.observations) is tuple and 1<=len(recorded.observations)<=MAX_OBSERVATIONS)
    p=recorded.prepared;cp=handoff.checkpoint
    need(p.checkpoint==cp and type(p.view) is View and type(p.proof) is LaunchProof
         and finite(p.now) and finite(p.wall))
    _current_target(p.view,cp.baseline.target)
    need(timestamp(p.view.status['timestamp'])>=max(plotted.time,targeted.time))
    calculated=prepare(cp.baseline,p.view,p.proof,p.now,wall_time=p.wall,timeout=cp.deadline-cp.prepared_at)
    need(calculated==cp)
    i=recorded.issued
    need(type(i.view) is View and type(i.proof) is LaunchProof
         and finite(i.now) and finite(i.wall) and i.wall>=p.wall
         and i.view.game_hwnd==p.view.game_hwnd and i.view.frame_id!=p.view.frame_id and i.view.captured_at>p.view.captured_at)
    _current_target(i.view,cp.baseline.target)
    issued=claim(cp,i.view,i.proof,i.now,wall_time=i.wall)
    need(issued==i.checkpoint and issued.revision==1)
    cp=issued;last_view=i.view;last_wall=i.wall
    seen_frames={p.view.frame_id,i.view.frame_id};tail=[];seen_events=set()
    for sample in recorded.observations:
        need(type(sample) is ObservedSample and type(sample.view) is View and type(sample.batch) is Batch
             and type(sample.proof) is DepartureProof and finite(sample.now) and finite(sample.wall)
             and sample.wall>=last_wall and sample.view.captured_at>last_view.captured_at
             and sample.view.frame_id not in seen_frames and sample.view.game_hwnd==p.view.game_hwnd
             and cp.phase in (Phase.ISSUED,Phase.NATIVE_ACTIVE,Phase.UNDOCKED))
        # Same exact route target and captured identity at each synthetic step.
        _current_target(sample.view,cp.baseline.target)
        for rec in sample.batch.records:
            need(rec.identity not in seen_events)
            seen_events.add(rec.identity);tail.append(rec)
        new=observe(cp,sample.view,sample.batch,sample.proof,sample.now,wall_time=sample.wall)
        need(new==sample.checkpoint and new.revision==cp.revision+1
             and new.token==cp.token and new.baseline==cp.baseline
             and new.phase not in (Phase.BLOCKED,Phase.UNCERTAIN,Phase.HANDOFF))
        cp=new;last_view=sample.view;last_wall=sample.wall;seen_frames.add(last_view.frame_id)
    undocks=[r for r in tail if r.data.get('event')=='Undocked']
    need(cp.phase==Phase.COMPLETE and cp.native_active_seen is True
         and len(undocks)==1 and cp.undocked_event==undocks[0].identity
         and cp.clear_since is not None and cp.last_now-cp.clear_since>=.5)
    return cp,tuple(tail),last_view,last_wall,seen_frames


def _current(route,task,handoff,recorded,terminal,tail,last_view,last_wall,seen_frames,current,plotted,loadout):
    need(type(current) is SyntheticCurrent and type(current.view) is View
         and type(current.resources) is Resources and type(current.session) is Batch
         and finite(current.now) and finite(current.wall) and current.wall>=last_wall
         and current.now>=terminal.last_now and current.view.captured_at>last_view.captured_at
         and current.view.frame_id not in seen_frames and current.view.game_hwnd==recorded.prepared.view.game_hwnd
         and finite(route['started']) and 0<=current.now-route['started']<task.max_seconds)
    # Exact complete artificial prefix + recorded departure suffix: no extra
    # post-clearance travel/service/transaction or unseen journal advancement.
    expect=recorded.session.records+tail
    need(not current.session.pending_line and not current.session.capped
         and current.session.records==expect and current.session.cursor==terminal.cursor
         and current.view.cursor==terminal.cursor)
    _contiguous(Cursor(terminal.cursor.file),current.session)
    f,stamp=_view(terminal.baseline,current.view,current.now,current.wall,docked=False)
    need(not f&(FlagsDocked|FlagsLandingGearDown|FlagsFsdMassLocked)
         and stamp>=terminal.last_event_time and 0<=current.wall-stamp<=1.5)
    target=terminal.baseline.target
    _current_target(current.view,target)
    raw=current.raw_route
    need(raw['event']=='NavRoute' and tuple(System.from_event(x) for x in raw['Route'])==handoff.exact_route
         and timestamp(raw['timestamp'])==plotted.time)
    r=current.resources;s=current.view.status
    capacity=loadout.data['FuelCapacity']
    if isinstance(capacity,dict):capacity=capacity['Main']
    need(finite(capacity) and capacity>0 and finite(r.captured_at)
         and 0<=current.now-r.captured_at<=.5 and r.ship_id==target.ship_id
         and type(r.balance) is int and r.balance==s['Balance']==recorded.prepared.view.status['Balance']
         and r.balance>=task.credit_reserve
         and finite(r.fuel) and task.min_fuel<=r.fuel<=capacity
         and r.fuel==s['Fuel']['FuelMain'])


def review_synthetic(route_snapshot,task,handoff,lineage,current=None):
    """Return bounded synthetic-only verdict; no executable output or mutation."""
    try:
        # Defensive copying prevents helper functions from receiving references
        # shared with an actual caller's mutable synthetic fixture.
        if type(lineage) is not SyntheticLineage or lineage.schema!=SCHEMA:
            return Verdict(False,False,'synthetic_lineage_missing')
        need(type(lineage.session) is Batch and type(lineage.observations) is tuple
             and 1<=len(lineage.observations)<=MAX_OBSERVATIONS
             and len(lineage.session.records)<=MAX_RECORDS
             and all(type(x) is ObservedSample and type(x.batch) is Batch for x in lineage.observations)
             and len(lineage.session.records)+sum(len(x.batch.records) for x in lineage.observations)<=MAX_RECORDS)
        route,task,handoff,lineage=deepcopy((route_snapshot,task,handoff,lineage))
        index,receipt,plotted,targeted,loadout=_prefix(route,task,handoff,lineage.session)
    except Exception:return Verdict(False,False,'synthetic_prefix_or_handoff_mismatch')
    try:
        terminal,tail,last_view,last_wall,seen_frames=_lineage(task,handoff,lineage,plotted,targeted)
        need(finite(route['started']) and 0<=terminal.last_now-route['started']<task.max_seconds)
    except Exception:return Verdict(False,False,'synthetic_lineage_inconsistent',index)
    if current is None:return Verdict(True,False,'synthetic_current_evidence_missing',index)
    try:
        need(type(current) is SyntheticCurrent and type(current.session) is Batch
             and len(current.session.records)<=MAX_RECORDS)
        current=deepcopy(current)
        _current(route,task,handoff,lineage,terminal,tail,last_view,last_wall,seen_frames,current,plotted,loadout)
    except Exception:return Verdict(True,False,'synthetic_current_context_inconsistent',index)
    return Verdict(True,True,'synthetic_consistency_only_no_durable_proof',index)
