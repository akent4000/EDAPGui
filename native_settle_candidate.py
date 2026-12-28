"""Native in-memory settle-only experiment; no PNG fixture or trade proof."""
import time,uuid,math,re
from dataclasses import dataclass,field
import cv2,numpy as np
from settle_observation import (SettleResult,SettledSample,MAX_SETTLE_SECONDS,MIN_INTERVAL,MAX_CAPTURES)
from windows_cached_observation import CachedObservationSession
from windows_semantic_observation import _SemanticObservationCore
from windows_quantity_adapter import require,SHAPE
from semantic_context import (validate_semantic_context,valid_calibration,NATIVE,MAX_FRAME_AGE,
    same_relevant_pixels,orange_ratio,QTY_FILL,BUY_FILL,fresh_time)

NATIVE_BYTES=1600*2560*3
HEX=re.compile(r'^[0-9a-f]{64}$')

@dataclass(frozen=True)
class NativeFrameMetadata:
    captured_at:float
    window_id:int
    width:int
    height:int

@dataclass(frozen=True)
class NativeSettleRecord:
    """Distinct native read-only observation record; deliberately NOT a Capture
    or ScreenshotFixture. screenshot is metadata-only for context validator.
    Bytes immutable and independently copied before releasing source frame.
    """
    capture_id:str
    profile_id:str
    screenshot:NativeFrameMetadata
    pixels:bytes

@dataclass(frozen=True)
class NativeSettleResult(SettleResult):
    stage_seconds:dict=field(default_factory=dict)

def native_capture_check(record,profile_id,now):
    require(type(record) is NativeSettleRecord and type(record.capture_id) is str and 0<len(record.capture_id)<=128,
            'missing independent native capture identity')
    require(type(profile_id) is str and bool(HEX.fullmatch(profile_id)) and record.profile_id==profile_id,
            'exact calibrated profile not verified')
    m=record.screenshot
    require(type(m) is NativeFrameMetadata and type(m.window_id) is int and m.window_id>0
            and type(m.width) is int and type(m.height) is int and (m.height,m.width,3)==NATIVE
            and fresh_time(m.captured_at,now,MAX_FRAME_AGE),'stale native capture or invalid geometry/window')
    require(type(record.pixels) is bytes and len(record.pixels)==NATIVE_BYTES and len(record.pixels)<=20*1024*1024,
            'invalid bounded immutable native pixels')
    image=np.frombuffer(record.pixels,np.uint8).reshape(NATIVE)
    require(not image.flags.writeable,'native pixel ownership invalid')
    return image

class _NativeSettleCore(_SemanticObservationCore):
    """Same independent profile/window/journal/capture timestamps. No PNG."""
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
        pixels=bgr.tobytes(order='C')
        require(len(pixels)==NATIVE_BYTES and len(pixels)<=20*1024*1024,'invalid_bounded_native_pixels')
        # Conservative observed wall lower bound: frame was actually acquired
        # after this time. Never attach a completion time to an old screenshot.
        captured_at=start.wall
        require(self.last_capture_wall is None or captured_at>self.last_capture_wall,'capture_wall_time_not_advanced')
        self.last_capture_wall=captured_at
        self._journal();self._window(before);self._clock()
        record=NativeSettleRecord(uuid.uuid4().hex,self.scope.profile_id,
                                  NativeFrameMetadata(captured_at,w.hwnd,2560,1600),pixels)
        self.issued[record.capture_id]=record
        return record

def native_settle_visual(*,zero_cal,max_age=15,sleeper=time.sleep,**adapter_kwargs):
    """One bounded diagnostic before OCR; body readiness only. No proof passed
    out; required subsequent sample starts a new core/preflight and new captures.
    Budget includes preflight, capture, bounded wait, context, decoding/comparison.
    Blocking OS callback cannot be forcibly interrupted; overrun is always refused
    and never causes another capture or sample.
    """
    perf_start=time.perf_counter()
    attempts=0;stages={}
    def timed(name,call,*args):
        t=time.perf_counter()
        try:return call(*args)
        finally:stages[name]=stages.get(name,0)+(time.perf_counter()-t)
    try:
        a=_NativeSettleCore(**adapter_kwargs)
        start=a.mono()
        require(type(start) in (float,int) and math.isfinite(start),'invalid_settle_clock')
        def deadline():
            now=a.mono();elapsed=now-start
            require(math.isfinite(elapsed) and 0<=elapsed<=MAX_SETTLE_SECONDS
                    and time.perf_counter()-perf_start<=MAX_SETTLE_SECONDS,'visual_settle_deadline_exceeded')
        require(valid_calibration(zero_cal) and zero_cal.profile_id==a.scope.profile_id and zero_cal.native_shape==NATIVE,
                'explicit calibrated visual scope required')
        deadline();timed("preflight",a.prepare,max_age);deadline()
        prior=None;prior_record=None;baseline=None
        for _ in range(MAX_CAPTURES):
            # Real capture start spacing, not an invented timestamp.
            if prior_record is not None:
                need=MIN_INTERVAL-(a._clock().wall-prior_record.screenshot.captured_at)
                if need>0:
                    need+=.005 # ensure measured spacing despite clock resolution
                    require(a.mono()-start+need<MAX_SETTLE_SECONDS,'visual_settle_deadline_exceeded')
                    timed("spacing_wait",sleeper,need);deadline()
            deadline();attempts+=1;record=timed("capture",a.capture);deadline()
            pixels=timed("native_check",native_capture_check,record,a.scope.profile_id,a._clock().wall)
            ctx=timed("context",a.visual_context,record);now=a._clock().wall;deadline()
            native_capture_check(record,a.scope.profile_id,now)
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
                same=timed("exact_body",same_relevant_pixels,prior,pixels,zero_cal);deadline()
                if same:
                    native_capture_check(record,a.scope.profile_id,a._clock().wall);deadline()
                    return NativeSettleResult(True,'two consecutive exact modal bodies; new full sample mandatory',
                                        time.perf_counter()-perf_start,attempts,interval,
                                        status_mtime_minus_event_seconds=a.semantic_mtime_offsets[0],
                                        cargo_mtime_minus_event_seconds=a.semantic_mtime_offsets[1],stage_seconds=dict(stages))
            prior=pixels;prior_record=record
        return NativeSettleResult(False,'settle_exact_body_not_stable_in_three_frames',time.perf_counter()-perf_start,attempts,stage_seconds=dict(stages))
    except Exception as exc:
        return NativeSettleResult(False,str(exc),time.perf_counter()-perf_start,attempts,stage_seconds=dict(stages))

class NativeSettledCachedObservationSession(CachedObservationSession):
    """Optional settle after adjustment, still uses wholly new original PNG
    full cached sample. No authority, no input, no automatic retry.
    """
    def sample_after_adjustment(self,*,zero_cal,max_age=15,sleeper=time.sleep,**adapter_kwargs):
        if not self._session_lock.acquire(blocking=False):
            return SettledSample(NativeSettleResult(False,'visual_sequence_busy; concurrent settle refused',0.,0))
        try:
            result=native_settle_visual(zero_cal=zero_cal,max_age=max_age,sleeper=sleeper,**adapter_kwargs)
            if not result.stable_body_observed:
                self.cache.reset();return SettledSample(result)
            sample=self._sample_locked(zero_cal=zero_cal,max_age=max_age,**adapter_kwargs)
            return SettledSample(result,sample)
        except BaseException:
            self.cache.reset();raise
        finally:self._session_lock.release()
