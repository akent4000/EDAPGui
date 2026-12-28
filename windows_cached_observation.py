"""Visual-only exact per-role cache session; no live capture by worker."""
from pathlib import Path
import sys,time,threading
from dataclasses import dataclass
from windows_semantic_observation import _SemanticObservationCore,SemanticObservationSession,BenchmarkSample
from semantic_context import SemanticVisualMatch
from role_cache import RoleCache,observe_cached_pair

@dataclass(frozen=True)
class CacheBenchmarkSample:
    benchmark:BenchmarkSample
    cache_hits:int
    cache_misses:int
    hit_roles:tuple[str,...]
    committed_cache_bytes:int

class CachedObservationSession(SemanticObservationSession):
    """Single serial caller-declared sequence. Concurrent sample/reset refuse."""
    def __init__(self,*,reader,station_reader=None):
        super().__init__(reader=reader,station_reader=station_reader)
        self.cache=RoleCache()
        self._session_lock=threading.Lock()
    def reset(self):
        if not self._session_lock.acquire(blocking=False):
            raise RuntimeError('visual_sequence_busy; reset refused')
        try:self.cache.reset()
        finally:self._session_lock.release()
    def sample(self,*,zero_cal,max_age=15,**adapter_kwargs):
        # Busy refusal must not read or mutate the active owner's staged or
        # committed cache, nor run any preflight, OCR, capture or context read.
        started=time.perf_counter()
        if not self._session_lock.acquire(blocking=False):
            result=SemanticVisualMatch(False,'visual_sequence_busy; concurrent sample refused')
            base=BenchmarkSample(result,time.perf_counter()-started,{},0,0,0)
            return CacheBenchmarkSample(base,0,0,(),0)
        try:
            return self._sample_locked(zero_cal=zero_cal,max_age=max_age,**adapter_kwargs)
        except BaseException:
            # Even interrupt/cancellation cannot leave a partial staged sample.
            self.cache.reset()
            raise
        finally:
            self._session_lock.release()
    def _sample_locked(self,*,zero_cal,max_age=15,**adapter_kwargs):
        stages={}
        counts={'initial_ocr':0,'fresh_station_ocr':0,'capture':0}
        started=time.perf_counter()
        self.cache.hits=0;self.cache.misses=0;self.cache.hit_roles=[]
        def timed(name,fn,*args):
            t=time.perf_counter()
            try:return fn(*args)
            finally:stages[name]=stages.get(name,0)+(time.perf_counter()-t)
        def counted(name,fn,*args):
            counts[name]+=1
            return timed(name,fn,*args)
        try:
            a=_SemanticObservationCore(**adapter_kwargs)
            timed('preflight',a.prepare,max_age)
            result=observe_cached_pair(a.order,cache=self.cache,identity=lambda:(id(self.reader),id(self.station_reader),a.directory.resolve(),a.graphics.resolve(),a.scope,a.dock,a.window,a.semantic_anchor),profile_id=a.scope.profile_id,zero_cal=zero_cal,
                reader=lambda im:counted('initial_ocr',self.reader,im),
                station_reader=lambda im:counted('fresh_station_ocr',self.station_reader,im),
                capture=lambda:counted('capture',a.capture),
                attest=lambda rec:timed('independent_context',a.visual_context,rec),
                clock=lambda:a._clock().wall,max_age=max_age)
            result=a.report_mtime_offsets(result)
        except Exception as exc:
            result=SemanticVisualMatch(False,str(exc))
        hits=self.cache.hits;misses=self.cache.misses;hit_roles=tuple(self.cache.hit_roles)
        self.cache.finish(result.visual_match)
        base=BenchmarkSample(result,time.perf_counter()-started,dict(stages),counts['capture'],
                               counts['initial_ocr'],counts['fresh_station_ocr'])
        return CacheBenchmarkSample(base,hits,misses,hit_roles,sum(e.pixels.nbytes for e in self.cache.entries.values()))
