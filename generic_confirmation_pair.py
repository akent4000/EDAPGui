"""Pure callback-based market confirmation pair observation, never trade proof.

No live capture/OS/network/registry/input implementation. Real provenance
requires a separately trusted capture+read-only context adapter; callback
labels or changing pixels alone cannot establish that provenance. Stored
images may be compared without timestamps by stored_pixel_compare().
"""
from dataclasses import dataclass,asdict
from datetime import datetime
import math,json,hashlib
import numpy as np
import generic_market_dialog as visual
from quantity_reviewer import Capture,capture_check,clock_value,MAX_FRAME_AGE,MAX_READ_SECONDS
from trade_task_runtime import ForegroundProof,fixture_check,fresh_time,is_game
from trade_task_orchestrator import Evidence,require
from trade_snapshot_adapter import quote_from_market,state_from_snapshots,item_name,Cursor,JournalState,Record
from type9_service_review_cli import DOCKED,MAIN,UNSAFE_FLAGS,UNSAFE_FLAGS2

# Native inspected complete expanded modal envelopes, including all decorative
# edges. SELL extends higher/lower than BUY; no borrowing BUY crop. No mask.
BODY={'buy':(660,337,1901,1262),'sell':(660,319,1901,1280)}

@dataclass(frozen=True)
class Expected:
    system:str
    station:str
    market:int
    side:str
    commodity_id:int
    quantity:int

@dataclass(frozen=True)
class Context:
    capture_id:str
    profile_id:str
    foreground:ForegroundProof
    evidence:Evidence
    checked_at:float
    ship_type:str
    snapshot_mtimes:tuple # market/status/cargo: independently read stable file mtimes

@dataclass(frozen=True)
class PairResult:
    observed:bool
    reason:str
    display:dict|None=None
    final_frame_age:float|None=None
    source_kind:str='callback_contract_only_origin_not_proven'
    diagnostic_only:bool=True
    trade_proof:bool=False
    pending_state:str='unknown_not_checked'
    registry_authority:str='unavailable_not_attested'
    action_authorized:bool=False
    navigation_permit:bool=False
    submission_permit:bool=False

def epoch(value):
    require(type(value) is str,'invalid authentic event timestamp')
    d=datetime.fromisoformat(value.replace('Z','+00:00'))
    require(d.tzinfo is not None and math.isfinite(d.timestamp()),'invalid authentic event timestamp')
    return d.timestamp()

def valid_expected(e):
    require(type(e) is Expected and e.side in BODY and type(e.commodity_id) is int and e.commodity_id in visual.COMMODITIES,
            'unsupported expected side/item')
    require(all(type(s) is str and 0<len(s)<=120 and s==s.strip() for s in (e.system,e.station))
            and type(e.market) is int and e.market>0 and type(e.quantity) is int and 0<e.quantity<=784,
            'invalid independent expected fields')

def contains(outer,inner):
    l,t,r,b=outer;x,y,z,v=inner;return l<=x<z<=r and t<=y<v<=b

def side_geometry(side):
    body=BODY[side];rois=visual.BUY_ROIS if side=='buy' else visual.SELL_ROIS
    action,qty=(visual.BUY_FILL,visual.QTY_FILL) if side=='buy' else (visual.SELL_FILL,visual.SELL_QTY)
    require(all(contains(body,r) for role,r in rois.items() if role!='station')
            and all(contains(body,r) for r in (action,qty,visual.TAIL[side])) and not contains(body,rois['station']),
            'incomplete modal field geometry')
    return body,rois,action,qty

def canonical(obj):
    # Freeze full raw payload now; later mutation of original dict cannot
    # retroactively change the baseline. No timestamp edits or value repair.
    return json.dumps(obj,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False)

def context_binding(expected,record,bound,now,max_age):
    require(type(bound) is Context and (bound.capture_id,bound.profile_id)==(record.capture_id,record.profile_id)
            and bound.ship_type=='type9' and fresh_time(bound.checked_at,now,1.0)
            and bound.checked_at>=record.screenshot.captured_at,'independent context not bound to exact current frame/profile')
    f=bound.foreground
    require(type(f) is ForegroundProof and f.is_foreground is True and is_game(f.process_name)
            and f.window_id==record.screenshot.window_id and fresh_time(f.checked_at,now,1.0)
            and f.checked_at>=record.screenshot.captured_at,'independent foreground invalid')
    e=bound.evidence
    require(type(e) is Evidence and e.preview is None,'trade preview/authority not accepted')
    c,dr,mr=e.context,e.dock_record,e.market_record
    require(type(c) is JournalState and type(e.cursor) is Cursor and type(dr) is Record and type(mr) is Record
            and type(e.cursor.anchor) is str and bool(e.cursor.anchor) and c.sequence==e.cursor.sequence and 0<dr.sequence<mr.sequence<=c.sequence
            and dr.data.get('event') in ('Docked','Location')
            and (dr.data.get('event')!='Location' or dr.data.get('Docked') is True)
            and not any(dr.data.get(k,False) for k in ('Taxi','Multicrew','OnFoot')),
            'journal dock/market baseline invalid')
    identity=(expected.market,expected.station,expected.system)
    for data in (dr.data,mr.data,e.market_json):
        require((data.get('MarketID'),data.get('StationName'),data.get('StarSystem'))==identity,'exact dock/market/system differs')
    require(mr.data.get('event')=='Market' and mr.time==c.market_open_time and mr.time>=dr.time
            and c.docked is True and c.market==expected.market and type(c.ship_id) is int and c.ship_id>0 and c.capacity==784,
            'current Type9 dock context invalid')
    dt,mt,st,ct=(epoch(v.get('timestamp')) for v in (dr.data,mr.data,e.status_json,e.cargo_json))
    require(0<=dt<=mt<=now and mt==epoch(e.market_json.get('timestamp')) and 0<=ct<=st<=now
            and dt<=st and 0<=now-mt<=max_age and 0<=now-st<=max_age,
            'authentic event chronology/freshness invalid')
    mtimes=bound.snapshot_mtimes
    # Strict exact fresh context, no stale-but-stable override here. mtime
    # never substitutes for the authentic event's independently retained time.
    require(type(mtimes) is tuple and len(mtimes)==3 and all(type(t) in (float,int) and math.isfinite(t) and 0<=t<=now for t in mtimes)
            and mtimes[0]>=mt and mtimes[1]>=st and mtimes[2]>=ct,'independent stable snapshot mtime invalid')
    status=e.status_json;flags,f2=status.get('Flags'),status.get('Flags2')
    require(type(flags) is int and flags>=0 and type(f2) is int and f2>=0 and flags&DOCKED and flags&MAIN
            and not flags&UNSAFE_FLAGS and not f2&UNSAFE_FLAGS2 and type(status.get('GuiFocus')) is int and status['GuiFocus']==5,
            'current safe docked market GUI invalid')
    name,label=visual.COMMODITIES[expected.commodity_id]
    items=e.market_json.get('Items');require(type(items) is list,'invalid market items')
    matches=[i for i in items if type(i) is dict and (i.get('id')==expected.commodity_id or item_name(i.get('Name'))==name)]
    require(len(matches)==1 and type(matches[0].get('id')) is int and matches[0]['id']==expected.commodity_id
            and item_name(matches[0].get('Name'))==name and matches[0].get('Name_Localised')==label,
            'exact commodity ID/key/local label mismatch or duplicate')
    quote=quote_from_market(e.market_json,c,name,now,max_age)
    state=state_from_snapshots(status,e.cargo_json,c,now,max_age)
    unit,availability=(quote.buy,quote.stock) if expected.side=='buy' else (quote.sell,quote.demand)
    facts=visual.Facts(expected.station,expected.commodity_id,name,expected.side,unit,state.credits,
                       sum(state.cargo.values()),state.capacity,availability,state.cargo.get(name,0),expected.quantity)
    binding=(e.cursor,canonical(asdict(c)),dr.identity,mr.identity,canonical(dr.data),canonical(mr.data),
             canonical(e.market_json),canonical(status),canonical(e.cargo_json),mtimes,quote,
             facts,f.window_id,f.process_name.casefold())
    return binding,facts

def stored_pixel_compare(a,b,side):
    """Historical stored images: zero time/context/provenance claim, no replay."""
    if side not in BODY or any(not isinstance(im,np.ndarray) or im.shape!=visual.NATIVE or im.dtype!=np.uint8 for im in (a,b)):
        return {'stored_pixels_only':True,'valid':False,'body_equal':False,'full_equal':False,'changed_body_pixels':None}
    body,_,_,_=side_geometry(side);p,q=visual.crop(a,body),visual.crop(b,body)
    n=int(np.count_nonzero(np.any(p!=q,axis=2)))
    return {'stored_pixels_only':True,'valid':True,'body_equal':n==0,'full_equal':bool(np.array_equal(a,b)),'changed_body_pixels':n}

def observe_pair(expected,*,profile,calibration,reader,station_reader,capture,attest,clock,max_age=15,simulation=False):
    """Only a trusted external capture+attestation source could furnish real evidence.

    Synthetic tests explicitly use simulation=True. A non-simulation callback
    result still states origin not proven by this pure module; no live adapter.
    Initial OCR may exceed 1.5s, but never refreshes its capture timestamp.
    """
    source='synthetic_simulation_only' if simulation is True else 'callback_contract_only_origin_not_proven'
    try:
        valid_expected(expected)
        require(type(simulation) is bool and type(max_age) is int and 1<=max_age<=60,'invalid observation policy')
        require(all(callable(x) for x in (reader,station_reader,capture,attest,clock)),'missing independent callbacks')
        require(type(calibration) is visual.Calibration and calibration.side==expected.side and calibration.profile==profile,
                'independently reviewed exact side/profile calibration required')
        body,rois,action,qty=side_geometry(expected.side)
        start=clock_value(clock);first=capture();initial=capture_check(first,profile,clock_value(clock))
        require(first.screenshot.captured_at>=start,'initial callback returned pre-review frame')
        bound=attest(first);now=clock_value(clock);fixture_check(first.screenshot,now,MAX_FRAME_AGE)
        binding,facts=context_binding(expected,first,bound,now,max_age)
        result=visual.inspect(initial,reader,facts,profile=profile,calibration=calibration,mode='confirmation')
        require(result.observed is True and result.diagnostic_only is True and not result.action_authorized
                and not result.navigation_permit and not result.submission_permit,'initial exact confirmation fields unverified')
        done=clock_value(clock);require(start<=done<=start+MAX_READ_SECONDS,'initial read deadline exceeded')
        second=capture();require(type(second) is Capture and second.capture_id!=first.capture_id
            and second.screenshot.window_id==first.screenshot.window_id
            and second.screenshot.captured_at>first.screenshot.captured_at and second.screenshot.captured_at>=done,
            'no distinct independent post-OCR callback capture')
        refreshed=capture_check(second,profile,clock_value(clock))
        # A completely identical decoded full frame is conservatively refused:
        # indistinguishable from copied/re-encoded pixels (distinct ids alone
        # cannot establish provenance). Genuine full-identical frames may refuse.
        require(not np.array_equal(initial,refreshed),'full-frame duplicate or indistinguishable replay')
        require(np.array_equal(visual.crop(initial,body),visual.crop(refreshed,body)),'complete side-specific modal pixels changed')
        require(visual.orange_ratio(refreshed,action)>=.90 and visual.orange_ratio(refreshed,qty)<=.15,
                'current independent confirmation selection changed')
        require(visual.sha(visual.crop(refreshed,visual.TAIL[expected.side]))==calibration.empty_item_tail_sha256,
                'current complete item tail changed')
        station=visual.exact(station_reader,refreshed,rois['station'],'fresh_station')
        require(visual.norm(station)==visual.norm(expected.station)==visual.norm(result.values['station']),
                'fresh station label differs')
        final=attest(second);end=clock_value(clock);fixture_check(second.screenshot,end,MAX_FRAME_AGE)
        require(done<=end<=start+MAX_READ_SECONDS,'review deadline exceeded')
        final_binding,final_facts=context_binding(expected,second,final,end,max_age)
        require(binding==final_binding and facts==final_facts,'journal/market/account/window/snapshot context changed')
        # Include final context calculation time in the final frame age; the
        # attestation's timestamp and authentic snapshot clocks remain original.
        finished=clock_value(clock);fixture_check(second.screenshot,finished,MAX_FRAME_AGE)
        require(end<=finished<=start+MAX_READ_SECONDS and fresh_time(final.checked_at,finished,1.0)
                and fresh_time(final.foreground.checked_at,finished,1.0)
                and fresh_time(epoch(final.evidence.market_json.get('timestamp')),finished,max_age)
                and fresh_time(epoch(final.evidence.status_json.get('timestamp')),finished,max_age),'final whole-context age invalid')
        return PairResult(True,'exact visual pair contract observed, no trade proof',dict(result.values,station=station),finished-second.screenshot.captured_at,source)
    except Exception:
        # Exposed result contains no raw exception contents/private identities.
        # Diagnostic failure remains generic; tests can inspect callback trace.
        return PairResult(False,'pair_context_or_visual_contract_unverified',source_kind=source)
