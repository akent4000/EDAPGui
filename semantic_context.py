"""Visual-only semantic status evidence. No trade State or Plan constructed.
Authentic older post-dock Status can describe stable GUI but cannot grant authority.
"""
from pathlib import Path
import sys
from visual_context import (VisualContext,VisualMatch,Capture,NATIVE,MAX_FRAME_AGE,MAX_READ_SECONDS,
    clock_value,capture_check,inspect_pixels,same_relevant_pixels,read_text,replace,norm,orange_ratio,
    QTY_FILL,BUY_FILL,ROIS,read_displayed_zero,valid_calibration,fixture_check,fresh_time,is_game,
    validate_order,require,quote_from_market,Evidence,ForegroundProof)
from dataclasses import dataclass,asdict
from trade_snapshot_adapter import timestamp,integer,item_name
from type9_service_review_cli import DOCKED,MAIN,UNSAFE_FLAGS,UNSAFE_FLAGS2

@dataclass(frozen=True)
class SemanticStatus:
    status_timestamp:int
    cargo_timestamp:int
    market:int
    capacity:int
    credits:int
    cargo:dict

@dataclass(frozen=True)
class SemanticVisualMatch(VisualMatch):
    status_timestamp:int|None=None
    status_age_seconds:float|None=None
    status_age_state:str='unknown_not_verified'
    full_fresh_state:bool=False
    status_mtime_minus_event_seconds:float|None=None
    cargo_mtime_minus_event_seconds:float|None=None

def semantic_status(status,cargo,context,dock_stamp,now):
    require(type(status) is dict and type(cargo) is dict and
            status.get('event')=='Status' and cargo.get('event')=='Cargo' and
            cargo.get('Vessel')=='Ship','wrong snapshot or carrier/foot cargo')
    t=timestamp(status.get('timestamp'));ct=timestamp(cargo.get('timestamp'))
    require(0<=ct<=t and dock_stamp<=t<=now,'status predates dock, future or reordered cargo')
    flags=status.get('Flags');f2=status.get('Flags2')
    require(type(flags) is int and flags>=0 and type(f2) is int and f2>=0
            and flags&DOCKED and flags&MAIN and not flags&UNSAFE_FLAGS and not f2&UNSAFE_FLAGS2
            and type(status.get('GuiFocus')) is int and status['GuiFocus']==5
            and context.docked is True and context.market is not None and context.capacity==784,
            'unsafe or wrong current dock/market status semantics')
    inventory={}
    require(type(cargo.get('Inventory')) is list,'cargo inventory missing or invalid')
    for entry in cargo['Inventory']:
        require(type(entry) is dict and not entry.get('MissionID') and not entry.get('Stolen',0),
                'invalid or protected/mission/stolen cargo')
        name=item_name(entry.get('Name'))
        inventory[name]=inventory.get(name,0)+integer(entry.get('Count'),'cargo count')
    count=sum(inventory.values())
    require(count==integer(cargo.get('Count'),'cargo count')==integer(status.get('Cargo'),'status cargo')
            and count<=context.capacity,'cargo count or capacity disagreement')
    return SemanticStatus(t,ct,context.market,context.capacity,integer(status.get('Balance'),'balance'),inventory)

def validate_semantic_context(order,record,bound,now,max_age):
    require(type(bound) is VisualContext and (bound.capture_id,bound.profile_id)==(record.capture_id,record.profile_id),
            'fresh context not bound to exact capture/profile')
    require(fresh_time(bound.checked_at,now,1.0) and bound.checked_at>=record.screenshot.captured_at
            and bound.ship_type=='type9','stale independent context or wrong hull')
    f=bound.foreground
    require(type(f) is ForegroundProof and f.is_foreground is True and is_game(f.process_name)
            and f.window_id==record.screenshot.window_id and fresh_time(f.checked_at,now,1.0)
            and f.checked_at>=record.screenshot.captured_at,'exact independent foreground not verified')
    e=bound.evidence
    require(type(e) is Evidence and e.preview is None,'confirmation evidence not accepted here')
    c=e.context;dr=e.dock_record;mr=e.market_record
    require(c.sequence==e.cursor.sequence and 0<dr.sequence<mr.sequence<=c.sequence,
            'exact journal baseline unavailable')
    require(dr.data.get('event') in ('Docked','Location') and
            (dr.data.get('event')!='Location' or dr.data.get('Docked') is True),
            'no exact dock proof')
    require(not any(dr.data.get(k,False) for k in ('Taxi','Multicrew','OnFoot')),'not own ship')
    expected=(order.market,order.station,order.system)
    for d in (dr.data,mr.data,e.market_json):
        require((d.get('MarketID'),d.get('StationName'),d.get('StarSystem'))==expected,'station/system/market mismatch')
    require(mr.data.get('event')=='Market' and mr.time==c.market_open_time and mr.time>=dr.time
            and c.docked is True and c.market==order.market and type(c.ship_id) is int and c.ship_id>0
            and c.capacity==784,'exact current Type9-capacity/market context unavailable')
    # Type-9 ship hull additionally relies on independently calibrated profile.
    require(type(e.status_json.get('GuiFocus')) is int and e.status_json.get('GuiFocus')==5,
            'current station-services focus not verified')
    quote=quote_from_market(e.market_json,c,order.commodity,now,max_age)
    s=semantic_status(e.status_json,e.cargo_json,c,dr.time,now)
    require(0<quote.buy<=order.price_limit and order.amount<=quote.stock
            and order.amount<=s.capacity-sum(s.cargo.values())
            and order.amount*order.price_limit<=max(0,s.credits-order.credit_reserve)
            and order.amount*quote.buy<=order.budget,'exact quote/stock/budget changed')
    count=sum(s.cargo.values());maximum=min(quote.stock,s.capacity-count,s.credits//quote.buy)
    require(order.amount==maximum,'only independently verified maximum-buy workflow calibrated')
    # Compare immutable relevant semantics across captures. Status timestamp may
    # advance, but journal/market/account state and independent foreground must agree.
    binding=(e.cursor,c,dr.identity,mr.identity,quote,s.market,s.capacity,s.credits,tuple(sorted(s.cargo.items())),e.status_json.get('Flags'),s.status_timestamp,s.cargo_timestamp,e.status_json,e.cargo_json)
    return binding,quote,s,maximum

def _observe_semantic_pair(order,*,profile_id,zero_cal,reader,station_reader,capture,attest,clock,max_age=15):
    """Two independent capture callback calls; no live adapter supplied here.

    Initial full OCR can exceed 1.5s, but never refreshes its timestamp. Pending registry is NOT checked; the result is never trade proof. Reuse
    only fields on a genuinely new independent capture (caller-owned trusted
    interface) whose complete contiguous left+right modal content pixels are exact byte-identical.
    Only the visually reviewed three-row decorative top border and surrounding
    market background are excluded. Independently re-read the station on the
    new frame using station_reader, which must be direct uncached OCR.
    Any modal/content/identity/context/metadata change fails closed. No retry.
    """
    try:
        validate_order(order)
        require(order.side=='buy' and order.commodity=='gold','only exact Gold cap Buy diagnostic supported')
        require(type(max_age) is int and 1<=max_age<=60,'invalid quote freshness policy')
        require(callable(reader) and callable(station_reader) and callable(capture) and callable(attest) and callable(clock),
                'independent capture, attestation, initial OCR and fresh station OCR required')
        require(valid_calibration(zero_cal) and zero_cal.profile_id==profile_id and zero_cal.native_shape==NATIVE,
                'explicit reviewed native profile calibration required')
        start=clock_value(clock)
        first=capture()
        initial=capture_check(first,profile_id,clock_value(clock))
        require(first.screenshot.captured_at>=start,'initial callback returned pre-review capture')
        first_attest=attest(first)
        now=clock_value(clock)
        fixture_check(first.screenshot,now,MAX_FRAME_AGE)
        binding,quote,state,maximum=validate_semantic_context(order,first,first_attest,now,max_age)
        fields=inspect_pixels(initial,reader,order,quote,state,maximum,profile_id,zero_cal)
        ocr_done=clock_value(clock)
        require(start<=ocr_done<=start+MAX_READ_SECONDS,'initial read deadline exceeded')
        second=capture()
        require(type(second) is Capture and second.capture_id!=first.capture_id
                and second.screenshot.window_id==first.screenshot.window_id
                and second.screenshot.captured_at>first.screenshot.captured_at
                and second.screenshot.captured_at>=ocr_done,'no distinct independent post-OCR recapture')
        refreshed=capture_check(second,profile_id,clock_value(clock))
        require(same_relevant_pixels(initial,refreshed,zero_cal),'current complete modal body pixels changed; rerun complete proof')
        # Re-evaluate the independent quantity-focus pixel check, and explicit
        # zero row proof on the fresh frame; no old selection or row authority.
        require(orange_ratio(refreshed,QTY_FILL)>=.80 and orange_ratio(refreshed,BUY_FILL)<=.05,
                'current quantity focus pixels changed')
        if fields.quantity==0:
            z=read_displayed_zero(refreshed,zero_cal,profile_id=profile_id,dialog_context_verified=True,field_role='buy_total')
            require(z.exact_visual_zero is True and z.displayed_total==0 and z.diagnostic_only is True,
                    'current explicit zero display not proven')
        # Station lies outside the immutable modal; read exact label from the
        # genuinely new frame, not initial OCR or a semantic memo. A new
        # direct reader invocation is required even if station pixels happen
        # to be identical. No changes to the complete modal may hide here.
        fresh_station=read_text(station_reader,refreshed,ROIS['station'])
        require(norm(fresh_station)==norm(order.station) and norm(fresh_station)==norm(fields.station),
                'fresh station label differs from reviewed exact station')
        fields=replace(fields,station=fresh_station)
        final_attest=attest(second)
        end=clock_value(clock)
        fixture_check(second.screenshot,end,MAX_FRAME_AGE)
        require(ocr_done<=end<=start+MAX_READ_SECONDS,'review deadline exceeded')
        final_binding,final_quote,final_state,final_max=validate_semantic_context(order,second,final_attest,end,max_age)
        require(binding==final_binding and quote==final_quote and maximum==final_max,
                'journal, market, ship or account changed during review')
        return SemanticVisualMatch(True,'matching display and stable post-dock status semantics only',asdict(fields),end-second.screenshot.captured_at,status_timestamp=final_state.status_timestamp,status_age_seconds=end-final_state.status_timestamp,status_age_state=('within_market_age' if end-final_state.status_timestamp<=max_age else 'older_stable_not_fresh'))
    except Exception as exc:
        # No model failure, unsafe retry or callback exception can create evidence.
        return SemanticVisualMatch(False,str(exc))
