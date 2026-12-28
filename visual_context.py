"""Visual benchmark only. No pending state authority, no transaction proof, no input.
Shared validation and two-frame algorithm extracted unchanged from quantity_reviewer
except explicit omission of registry requirement and result type. See parity test.
"""
from dataclasses import dataclass,asdict
from quantity_reviewer import (Capture, NATIVE, MAX_FRAME_AGE, MAX_READ_SECONDS,
    clock_value, capture_check, inspect_pixels, same_relevant_pixels, read_text,
    contains, replace, norm, orange_ratio, QTY_FILL, BUY_FILL, ROIS,
    read_displayed_zero, valid_calibration, fixture_check, fresh_time, is_game,
    validate_order, require, quote_from_market, state_from_snapshots, plan_trade)
from trade_task_orchestrator import Evidence
from trade_task_runtime import ForegroundProof

@dataclass(frozen=True)
class VisualContext:
    capture_id:str
    profile_id:str
    foreground:ForegroundProof
    evidence:Evidence
    checked_at:float
    ship_type:str

@dataclass(frozen=True)
class VisualMatch:
    visual_match:bool
    reason:str
    display:dict|None=None
    final_frame_age_seconds:float|None=None
    observation_only:bool=True
    pending_state:str='unknown_not_checked'
    registry_authority:str='unavailable_not_attested'
    trade_proof:bool=False

def validate_visual_context(order,record,bound,now,max_age):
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
    s=state_from_snapshots(e.status_json,e.cargo_json,c,now,max_age)
    plan=plan_trade(s,quote,'buy',order.amount,order.price_limit,now,max_age=max_age,reserve=order.credit_reserve)
    require(plan.quantity==order.amount and order.amount*quote.buy<=order.budget,'exact quote/stock/budget changed')
    count=sum(s.cargo.values());maximum=min(quote.stock,s.capacity-count,s.credits//quote.buy)
    require(order.amount==maximum,'only independently verified maximum-buy workflow calibrated')
    # Compare immutable relevant semantics across captures. Status timestamp may
    # advance, but journal/market/account state and independent foreground must agree.
    binding=(e.cursor,c,dr.identity,mr.identity,quote,s.market,s.capacity,s.credits,tuple(sorted(s.cargo.items())),e.status_json.get('Flags'))
    return binding,quote,s,maximum

def _observe_pair(order,*,profile_id,zero_cal,reader,station_reader,capture,attest,clock,max_age=15):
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
        binding,quote,state,maximum=validate_visual_context(order,first,first_attest,now,max_age)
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
        final_binding,final_quote,final_state,final_max=validate_visual_context(order,second,final_attest,end,max_age)
        require(binding==final_binding and quote==final_quote and maximum==final_max,
                'journal, market, ship or account changed during review')
        return VisualMatch(True,'matching display and independent current context only',asdict(fields),end-second.screenshot.captured_at)
    except Exception as exc:
        # No model failure, unsafe retry or callback exception can create evidence.
        return VisualMatch(False,str(exc))
