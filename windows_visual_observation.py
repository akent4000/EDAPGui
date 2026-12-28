"""Separate read-only display benchmark. Explicitly no registry authority.
This is not a transaction reviewer or a trade-gate input.
"""
from pathlib import Path
import sys,time,uuid,math
from dataclasses import dataclass
import cv2,numpy as np
from windows_quantity_adapter import (WindowsQuantityAdapter,AdapterBlocked,require,clocks,
    SHAPE,Scope,validate_order,ScreenshotFixture,ForegroundProof,Capture)
from visual_context import VisualContext,VisualMatch,_observe_pair

class _ObservationCore(WindowsQuantityAdapter):
    """Reuse unchanged profile, clock, window, journal, SnapshotReader methods.
    Own separate prepare/capture/context entry points. No registry guard wired.
    """
    def __init__(self,**kwargs):
        super().__init__(pending_guard=None,**kwargs)
    def _pending(self):
        raise AdapterBlocked('visual-only adapter cannot attest pending state')
    def attest(self,*args,**kwargs):
        raise AdapterBlocked('visual-only adapter cannot construct transaction evidence')
    def run(self,*args,**kwargs):
        raise AdapterBlocked('visual-only adapter cannot invoke strict transaction review')

    def prepare(self,max_age=15):
        """One read-only preflight before observation; pending registry unknown."""
        require(not self.ready and not self.issued,'adapter_single_review_only')
        validate_order(self.order)
        require(type(self.scope) is Scope and
                (self.order.market,self.order.station,self.order.system)==(self.scope.market,self.scope.station,self.scope.system)
                and self.order.side=='buy' and self.order.commodity=='gold',
                'explicit_calibration_scope_order_mismatch')
        require(type(max_age) is int and 1<=max_age<=60,'invalid_market_freshness_policy')
        self.max_age=max_age
        self.last_clock=clocks(self.wall,self.mono)
        require(callable(self.dpi_initializer) and self.dpi_initializer() is True,'standalone_per_monitor_v2_dpi_unverified')
        self.window=self._window()
        self.dock=self.dock_reader(self.directory,self.scope,self._clock().wall)
        self._profile()
        self._fresh_evidence()
        self._journal();self._window(self.window)
        self.ready=True

    def capture(self):
        """Return independent capture. Timestamp is wall lower bound measured BEFORE grab."""
        require(self.ready and len(self.issued)<2,'unprepared_or_duplicate_capture')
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

    def visual_context(self,record):
        """Fresh independent current context; no previous evidence reuse."""
        require(self.ready and self.issued.get(record.capture_id) is record
                and record.capture_id not in self.attested,'unknown_or_reused_capture_attestation')
        before=self._window(self.window)
        self._journal();self._profile()
        # Conservatively timestamp beginning of independent evidence collection.
        # Reviewer checks this age after *all* evidence and fresh OCR.
        begun=self._clock().wall
        evidence=self._fresh_evidence()
        self._journal();self._profile()
        # Current foreground sample, with independent actual window read.
        fg_begun=self._clock().wall
        w=self._window(before)
        self._journal()
        self._clock()
        self.attested.add(record.capture_id)
        return VisualContext(record.capture_id,self.scope.profile_id,
                             ForegroundProof(w.hwnd,w.process,True,fg_begun),
                             evidence,begun,'type9')

@dataclass(frozen=True)
class BenchmarkSample:
    result:VisualMatch
    elapsed_seconds:float
    stage_seconds:dict
    captured_frames:int
    initial_ocr_calls:int
    fresh_station_ocr_calls:int

class ObservationSession:
    """Retains reader objects across independent samples, never caches OCR results.
    Each sample creates a new core and rechecks every preflight/time/context item.
    Use direct uncached OCR for both callbacks; a single initialized LocalLineOCR
    object may be retained and used for both roles. No CLI, no auto-capture.
    """
    def __init__(self,*,reader,station_reader=None):
        require(callable(reader) and (station_reader is None or callable(station_reader)),
                'initialized direct OCR reader required')
        self.reader=reader
        self.station_reader=station_reader if station_reader is not None else reader
    def sample(self,*,zero_cal,max_age=15,**adapter_kwargs):
        stages={}
        counts={'initial_ocr':0,'fresh_station_ocr':0,'capture':0}
        started=time.perf_counter()
        def timed(name,fn,*args):
            t=time.perf_counter()
            try:return fn(*args)
            finally:stages[name]=stages.get(name,0)+(time.perf_counter()-t)
        def counted(name,fn,*args):
            counts[name]+=1
            return timed(name,fn,*args)
        try:
            a=_ObservationCore(**adapter_kwargs)
            timed('preflight',a.prepare,max_age)
            result=_observe_pair(a.order,profile_id=a.scope.profile_id,zero_cal=zero_cal,
                reader=lambda im:counted('initial_ocr',self.reader,im),
                station_reader=lambda im:counted('fresh_station_ocr',self.station_reader,im),
                capture=lambda:counted('capture',a.capture),
                attest=lambda rec:timed('independent_context',a.visual_context,rec),
                clock=lambda:a._clock().wall,max_age=max_age)
        except Exception as exc:
            result=VisualMatch(False,str(exc))
        return BenchmarkSample(result,time.perf_counter()-started,dict(stages),counts['capture'],
                               counts['initial_ocr'],counts['fresh_station_ocr'])
