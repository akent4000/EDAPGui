"""Visual-only pre-OCR settle observation. No input and no reusable proof."""
from pathlib import Path
import sys,time,uuid,math
from dataclasses import dataclass
import cv2,numpy as np
from windows_cached_observation import CachedObservationSession,CacheBenchmarkSample
from windows_semantic_observation import _SemanticObservationCore
from windows_quantity_adapter import require,SHAPE,ScreenshotFixture,Capture
from semantic_context import validate_semantic_context,valid_calibration,NATIVE,capture_check,fixture_check,MAX_FRAME_AGE,same_relevant_pixels,orange_ratio,QTY_FILL,BUY_FILL

MAX_SETTLE_SECONDS=2.
MIN_INTERVAL=.12
MAX_CAPTURES=3

@dataclass(frozen=True)
class SettleResult:
    stable_body_observed:bool
    reason:str
    elapsed_seconds:float
    captured_frames:int
    matched_interval_seconds:float|None=None
    observation_only:bool=True
    pending_state:str='unknown_not_checked'
    registry_authority:str='unavailable_not_attested'
    trade_proof:bool=False
    full_fresh_state:bool=False
    status_mtime_minus_event_seconds:float|None=None
    cargo_mtime_minus_event_seconds:float|None=None

@dataclass(frozen=True)
class SettledSample:
    settle:SettleResult
    benchmark:CacheBenchmarkSample|None=None

class _SettleCore(_SemanticObservationCore):
    """Same capture implementation, bounded to three independent frames."""
    def capture(self):
        """Return independent capture. Timestamp is wall lower bound measured BEFORE grab."""
        require(self.ready and len(self.issued)<3,'unprepared_or_duplicate_capture')
        self._journal();self._profile()
        before=self._window(self.window)
        start=self._clock()
        frame,stamp,w=self.frame_reader() # real live_frame or injected synthetic only
        end=self._clock()
        require(type(stamp) in (int,float) and math.isfinite(stamp)
                and start.mono_hi<=stamp<=end.mono_lo,'capture_monotonic_not_inside_fresh_bracket')
        require(w==before and self._window(before)==before,'game_client_changed_during_capture')
        require(isinstance(frame,np.ndarray) and frame.dtype==np.uint8 and frame.shape[:2]==SHAPE
                and frame.ndim==3 and frame.shape[2] in (3,4) and frame.size>0
                and int(frame.max())-int(frame.min())>=2,'invalid_native_client_capture')
        bgr=cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR) if frame.shape[2]==4 else frame
        ok,encoded=cv2.imencode('.png',bgr)
        require(ok and encoded.nbytes<=20*1024*1024,'cannot_encode_bounded_native_capture')
        # Conservative observed wall lower bound: frame was actually acquired
        # after this time. Never attach a completion time to an old screenshot.
        captured_at=start.wall
        require(self.last_capture_wall is None or captured_at>self.last_capture_wall,'capture_wall_time_not_advanced')
        self.last_capture_wall=captured_at
        self._journal();self._window(before);self._clock()
        record=Capture(uuid.uuid4().hex,self.scope.profile_id,
                       ScreenshotFixture(encoded.tobytes(),captured_at,w.hwnd,2560,1600))
        self.issued[record.capture_id]=record
        return record

def settle_visual(*,zero_cal,max_age=15,sleeper=time.sleep,**adapter_kwargs):
    """One bounded diagnostic before OCR; body readiness only. No proof passed
    out; required subsequent sample starts a new core/preflight and new captures.
    Budget includes preflight, capture, bounded wait, context, decoding/comparison.
    Blocking OS callback cannot be forcibly interrupted; overrun is always refused
    and never causes another capture or sample.
    """
    perf_start=time.perf_counter()
    attempts=0
    try:
        a=_SettleCore(**adapter_kwargs)
        start=a.mono()
        require(type(start) in (float,int) and math.isfinite(start),'invalid_settle_clock')
        def deadline():
            now=a.mono();elapsed=now-start
            require(math.isfinite(elapsed) and 0<=elapsed<=MAX_SETTLE_SECONDS
                    and time.perf_counter()-perf_start<=MAX_SETTLE_SECONDS,'visual_settle_deadline_exceeded')
        require(valid_calibration(zero_cal) and zero_cal.profile_id==a.scope.profile_id and zero_cal.native_shape==NATIVE,
                'explicit calibrated visual scope required')
        deadline();a.prepare(max_age);deadline()
        prior=None;prior_record=None;baseline=None
        for _ in range(MAX_CAPTURES):
            # Real capture start spacing, not an invented timestamp.
            if prior_record is not None:
                need=MIN_INTERVAL-(a._clock().wall-prior_record.screenshot.captured_at)
                if need>0:
                    need+=.005 # ensure measured spacing despite clock resolution
                    require(a.mono()-start+need<MAX_SETTLE_SECONDS,'visual_settle_deadline_exceeded')
                    sleeper(need);deadline()
            deadline();attempts+=1;record=a.capture();deadline()
            pixels=capture_check(record,a.scope.profile_id,a._clock().wall)
            ctx=a.visual_context(record);now=a._clock().wall;deadline()
            fixture_check(record.screenshot,now,MAX_FRAME_AGE)
            binding,quote,state,maximum=validate_semantic_context(a.order,record,ctx,now,max_age)
            # Quantity-focus shape must already be recognizable; not proof of
            # exact station/quantity/total, which the subsequent full sample reads.
            require(orange_ratio(pixels,QTY_FILL)>=.80 and orange_ratio(pixels,BUY_FILL)<=.05,
                    'settle_quantity_focus_not_recognizable')
            if baseline is None:baseline=binding
            else:require(binding==baseline,'settle_context_changed')
            if prior_record is not None:
                interval=record.screenshot.captured_at-prior_record.screenshot.captured_at
                require(record.capture_id!=prior_record.capture_id
                        and record.screenshot.window_id==prior_record.screenshot.window_id
                        and interval>=MIN_INTERVAL,'settle_independent_capture_spacing_unverified')
                same=same_relevant_pixels(prior,pixels,zero_cal);deadline()
                if same:
                    fixture_check(record.screenshot,a._clock().wall,MAX_FRAME_AGE);deadline()
                    return SettleResult(True,'two consecutive exact modal bodies; new full sample mandatory',
                                        time.perf_counter()-perf_start,attempts,interval,
                                        status_mtime_minus_event_seconds=a.semantic_mtime_offsets[0],
                                        cargo_mtime_minus_event_seconds=a.semantic_mtime_offsets[1])
            prior=pixels;prior_record=record
        return SettleResult(False,'settle_exact_body_not_stable_in_three_frames',time.perf_counter()-perf_start,attempts)
    except Exception as exc:
        return SettleResult(False,str(exc),time.perf_counter()-perf_start,attempts)

class SettledCachedObservationSession(CachedObservationSession):
    """Opt-in after caller-controlled adjustment. Serialize settle+new sample.
    No auto-retry, no input, no body snapshots handed into later sample.
    """
    def sample_after_adjustment(self,*,zero_cal,max_age=15,sleeper=time.sleep,**adapter_kwargs):
        if not self._session_lock.acquire(blocking=False):
            return SettledSample(SettleResult(False,'visual_sequence_busy; concurrent settle refused',0.,0))
        try:
            result=settle_visual(zero_cal=zero_cal,max_age=max_age,sleeper=sleeper,**adapter_kwargs)
            if not result.stable_body_observed:
                self.cache.reset()
                return SettledSample(result)
            # Strictly new capture context, no settle frame or stamp passed.
            sample=self._sample_locked(zero_cal=zero_cal,max_age=max_age,**adapter_kwargs)
            return SettledSample(result,sample)
        except BaseException:
            self.cache.reset();raise
        finally:
            self._session_lock.release()
