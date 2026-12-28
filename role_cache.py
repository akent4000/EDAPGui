"""Visual-only exact ROI reuse. No cross-visit authority or cached proof."""
from pathlib import Path
import sys,time
from dataclasses import dataclass
from copy import deepcopy
import numpy as np
from quantity_reviewer import (read_text,contains,NATIVE,TOTAL_ROI,ROIS,require,
    orange_ratio,QTY_FILL,BUY_FILL,norm,fraction,unit_credits,credits,
    read_displayed_zero,total_credits,Fields)
from trade_dialog_recognition import Text
from semantic_context import _observe_semantic_pair,SemanticVisualMatch,validate_semantic_context
from semantic_context import (Capture,MAX_FRAME_AGE,MAX_READ_SECONDS,clock_value,capture_check,
    same_relevant_pixels,replace,valid_calibration,fixture_check,validate_order)
from dataclasses import asdict

CACHE_ROLES=frozenset(('heading','item','unit','balance','cargo'))
MAX_BYTES=2*1024*1024
MAX_SAMPLES=16
MAX_SECONDS=60

@dataclass(frozen=True)
class Entry:
    pixels:np.ndarray
    text:Text

class RoleCache:
    """Only immediately preceding successful sample, bounded exact pixels.
    No prefill, no fuzzy hashes, no station/qty/total/button cache.
    """
    def __init__(self):self.reset()
    def reset(self):
        self.scope=None;self.entries={};self.staged={};self.active=None
        self.sequence_start=None;self.samples=0;self.hits=0;self.misses=0;self.hit_roles=[]
    def begin(self,scope,now):
        if (self.scope!=scope or self.sequence_start is None or
            not 0<=now-self.sequence_start<=MAX_SECONDS or self.samples>=MAX_SAMPLES):
            self.reset();self.sequence_start=now
        self.active=deepcopy(scope);self.staged={};self.hits=0;self.misses=0;self.hit_roles=[]
    def read(self,role,pixels,reader):
        if self.active is None or role not in CACHE_ROLES:return reader(pixels)
        prior=self.entries.get(role)
        if prior is not None and prior.pixels.shape==pixels.shape and prior.pixels.dtype==pixels.dtype and np.array_equal(prior.pixels,pixels):
            text=prior.text;self.hits+=1;self.hit_roles.append(role)
        else:
            text=reader(pixels);self.misses+=1
        # The complete verifier still applies exact OCR thresholds + semantic
        # conditions. Failed/incomplete samples never commit any entries.
        if (type(text) is Text and pixels.nbytes<=MAX_BYTES and
            sum(x.pixels.nbytes for x in self.staged.values())+pixels.nbytes<=MAX_BYTES):
            copy=pixels.copy();copy.flags.writeable=False
            self.staged[role]=Entry(copy,text)
        return text
    def finish(self,success):
        if not success or self.active is None:
            self.reset();return
        self.scope=self.active;self.entries=self.staged;self.active=None;self.staged={};self.samples+=1

def inspect_roles(img,cache,reader,order,quote,state,maximum,profile_id,zero_cal):
    require(img.shape==NATIVE and img.dtype==np.uint8,'uncalibrated frame')
    # Scope: current quantity-focused Gold dialog only; not confirmation.
    require(orange_ratio(img,QTY_FILL)>=.80 and orange_ratio(img,BUY_FILL)<=.05,
            'quantity focus not independently recognizable in calibrated frame')
    station=read_text(reader,img,ROIS['station'])
    heading=read_text(lambda patch:cache.read('heading',patch,reader),img,ROIS['heading'],.85)
    item=read_text(lambda patch:cache.read('item',patch,reader),img,ROIS['item'])
    require(norm(station)==norm(order.station) and norm(heading)==norm('\u041a\u0443\u043f\u0438\u0442\u044c \u0442\u043e\u0432\u0430\u0440')
            and norm(item)==norm('\u0417\u043e\u043b\u043e\u0442\u043e'),'exact station/heading/commodity label mismatch')
    quantity=fraction(read_text(reader,img,ROIS['qty']))
    unit=unit_credits(read_text(lambda patch:cache.read('unit',patch,reader),img,ROIS['unit']))
    balance=credits(read_text(lambda patch:cache.read('balance',patch,reader),img,ROIS['balance']))
    cargo=fraction(read_text(lambda patch:cache.read('cargo',patch,reader),img,ROIS['cargo']))
    require(quantity is not None and quantity[1]==maximum and 0<=quantity[0]<=order.amount
            and unit==quote.buy and balance==state.credits and cargo==(sum(state.cargo.values()),state.capacity),
            'exact quantity/max/unit/balance/cargo mismatch')
    q=quantity[0]
    if q==0:
        # Never infer total from zero quantity or failed OCR; full exact calibrated
        # row display must independently prove literal zero including currency.
        z=read_displayed_zero(img,zero_cal,profile_id=profile_id,dialog_context_verified=True,field_role='buy_total')
        require(z.exact_visual_zero is True and z.displayed_total==0 and z.diagnostic_only is True
                and not z.navigation_permit and not z.submission_permit and not z.action_authorized,
                'explicit independently calibrated zero total unavailable')
        total=z.displayed_total;method='explicit_exact_zero_raster'
    else:
        text=read_text(reader,img,TOTAL_ROI)
        total=total_credits(text);method='fixed_positive_total_ocr'
    require(total is not None and total==q*unit and total<=order.budget and balance-total>=order.credit_reserve,
            'exact total/unit/quantity/reserve mismatch')
    # Label visibility not equivalent to action enabled. Optional independent
    # exact button label diagnostic; may refuse on a dim disabled button.
    try:
        btn=read_text(reader,img,ROIS['buy'])
        button=norm(btn)==norm('\u041a\u0443\u043f\u0438\u0442\u044c')
    except Exception:button=False
    return Fields(station,item,q,maximum,unit,total,balance,cargo[0],cargo[1],method,True,button)

def observe_cached_pair(order,*,cache,identity,profile_id,zero_cal,reader,station_reader,capture,attest,clock,max_age=15):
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
        cache.begin((identity(),profile_id,first.screenshot.window_id,order,zero_cal,binding),time.monotonic())
        fields=inspect_roles(initial,cache,reader,order,quote,state,maximum,profile_id,zero_cal)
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
