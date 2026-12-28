"""Optional isolated confirmation observer wrapper, no live adapter or authority.

Default path delegates unchanged. Opt-in owns two separate cached recognizers,
one observation at a time, and binds fixed role crops lazily to the immutable
first PNG only after the reviewed base observer reaches its initial OCR call.
No registry, capture implementation, input, or transaction proof.
"""
import hashlib,inspect,threading
from pathlib import Path
import cv2,numpy as np
import generic_confirmation_pair as base
from fixed_role_ocr_candidate import ParallelTwo,FixedRoleReader,OCRFailure
from trade_dialog_recognition import LocalLineOCR

# Public source fingerprint of the reviewed observe_pair implementation. It
# establishes the call order (capture_check/context_binding before inspect;
# capture2/complete-body before fresh station). Any future edit must be reviewed
# before enabling this wrapper; default path is unaffected. Not a trust token.
REVIEWED_OBSERVER_SHA256='f92913cd0b3a3219251e8d0b8f559377aaf19b793b496ab6d04a3764870505ad'
RECOGNIZER_FILE_SHA256={
    'inference.pdiparams':'434dc9fa2a99fa3653e08f8cf793ae56be7dd41c35c4980e6255147cc02bbc80',
    'inference.json':'5d90f1bfca52d80c01de176c5238fae2459995a99ff1dbfe5319ab4ed1735df2',
    'inference.yml':'5c76cc91fa98410178a09f498db10050d0ec1634a660053d3005ab7be581f501',
}
_LOCAL_TOKEN=object();_SIM_TOKEN=object()

def reviewed_observer():
    try:return hashlib.sha256(inspect.getsource(base.observe_pair).replace('\r\n','\n').encode()).hexdigest()==REVIEWED_OBSERVER_SHA256
    except Exception:return False

def refusal(simulation):
    return base.PairResult(False,'parallel_observation_contract_unverified',source_kind='synthetic_simulation_only' if simulation is True else 'callback_contract_only_origin_not_proven')

def verify_cached_model(model_dir):
    path=Path(model_dir)
    for name,digest in RECOGNIZER_FILE_SHA256.items():
        p=path/name
        if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest()!=digest:raise OCRFailure('cached reviewed model/config file missing or differs')
    return path

def confirmation_crops(first,side):
    # Called only by lazy first reader inside the reviewed base order. Same
    # exact immutable PNG bytes already validated/decoded by base; this is a
    # second *decode*, never a new capture or timestamp. Do not bind a stale
    # external frame/crop list or guess quantity/zero mode.
    if type(first) is not base.Capture:raise OCRFailure('first verified capture unavailable')
    image=cv2.imdecode(np.frombuffer(first.screenshot.png_bytes,np.uint8),cv2.IMREAD_COLOR)
    if not isinstance(image,np.ndarray) or image.shape!=base.visual.NATIVE or image.dtype!=np.uint8:raise OCRFailure('invalid first native pixels')
    _,rois,_,_=base.side_geometry(side)
    roles=['station','heading','item','qty','unit','balance','cargo','total']+(['profit'] if side=='sell' else [])+[side]
    if len(roles)!=len(rois) or set(roles)!=set(rois):raise OCRFailure('unreviewed fixed confirmation role plan')
    return [base.visual.crop(image,rois[role]) for role in roles]

class ParallelConfirmationSession:
    """Persistent exclusive recognizer ownership; opt-in diagnostic session.

    Use from_cached_model() to instantiate both local models internally from
    the same pinned cached model. for_simulation() is deliberately synthetic
    only, and cannot be used with simulation=False. No arbitrary reader/runner
    injection on the opt-in path. Python private members are not security
    boundaries; caller must not access the owned predictors directly.
    """
    def __init__(self,primary,secondary,*,_token):
        if _token is not _LOCAL_TOKEN and _token is not _SIM_TOKEN:raise OCRFailure('explicit session factory required')
        if _token is _LOCAL_TOKEN and (type(primary) is not LocalLineOCR or type(secondary) is not LocalLineOCR):raise OCRFailure('exact direct local recognizers required')
        if not callable(primary) or not callable(secondary) or primary is secondary:raise OCRFailure('independent recognizers required')
        self._primary=primary;self._secondary=secondary;self._pool=ParallelTwo(primary.model,secondary.model)
        self._simulation=_token is _SIM_TOKEN;self._lock=threading.Lock();self._closed=False

    @classmethod
    def from_cached_model(cls,model_dir):
        path=verify_cached_model(model_dir);a=LocalLineOCR(path)
        verify_cached_model(path);b=LocalLineOCR(path);verify_cached_model(path)
        return cls(a,b,_token=_LOCAL_TOKEN)

    @classmethod
    def for_simulation(cls,primary,secondary):
        return cls(primary,secondary,_token=_SIM_TOKEN)

    def close(self):
        if not self._lock.acquire(False):raise OCRFailure('observation already active')
        try:
            if not self._closed:self._pool.close();self._closed=True
        finally:self._lock.release()

    def _sample(self,expected,*,profile,calibration,capture,attest,clock,max_age,simulation):
        if not self._lock.acquire(False):return refusal(simulation)
        try:
            if self._closed or type(simulation) is not bool or simulation!=self._simulation or not reviewed_observer():return refusal(simulation)
            first=None;second=None;fixed=None;first_attest=None;station_calls=0;attests=0;capture_calls=0

            def tracked_capture():
                nonlocal first,second,capture_calls
                if capture_calls==0:
                    first=capture();capture_calls=1;return first
                if capture_calls!=1 or fixed is None or not fixed.complete or attests!=1 or station_calls!=0:
                    raise OCRFailure('complete initial fixed roles required before recapture')
                second=capture();capture_calls=2;return second

            def tracked_attest(record):
                nonlocal first_attest,attests
                if attests==0 and capture_calls==1 and record is first:
                    first_attest=attest(record);attests=1;return first_attest
                if attests==1 and capture_calls==2 and record is second and station_calls==1:
                    result=attest(record);attests=2;return result
                raise OCRFailure('unexpected independent attestation order')

            def initial_reader(image):
                nonlocal fixed
                if capture_calls!=1 or attests!=1 or station_calls or type(first_attest) is not base.Context:
                    raise OCRFailure('initial OCR must follow first capture and context')
                if (first_attest.capture_id,first_attest.profile_id)!=(first.capture_id,first.profile_id):raise OCRFailure('unbound first context')
                if fixed is None:fixed=FixedRoleReader(confirmation_crops(first,expected.side),self._pool)
                # First request detects wrong role/crop before any batch; every
                # subsequent role checks exact current image/order as usual.
                return fixed(image)

            def fresh_station(image):
                nonlocal station_calls
                if capture_calls!=2 or attests!=1 or fixed is None or not fixed.complete or station_calls:
                    raise OCRFailure('fresh station must follow complete initial roles and second capture')
                # ParallelTwo joins all jobs before returning. Acquire its lock
                # also for the direct fresh read; no owned predictor overlap.
                if not self._pool.lock.acquire(False):raise OCRFailure('predictor still in use')
                try:
                    if self._pool.closed:raise OCRFailure('predictor session closed')
                    station_calls+=1;return self._primary(image)
                finally:self._pool.lock.release()

            result=base.observe_pair(expected,profile=profile,calibration=calibration,reader=initial_reader,
                                     station_reader=fresh_station,capture=tracked_capture,attest=tracked_attest,
                                     clock=clock,max_age=max_age,simulation=simulation)
            if result.observed and (fixed is None or not fixed.complete or capture_calls!=2 or attests!=2 or station_calls!=1):return refusal(simulation)
            return result
        except Exception:return refusal(simulation)
        except BaseException:
            # Do not release an interrupted pool to a subsequent observation.
            # At exceptional interruption, shut down and join owned workers.
            self._pool.close();self._closed=True;raise
        finally:self._lock.release()

def observe_pair(expected,*,profile,calibration,reader=None,station_reader=None,capture,attest,clock,max_age=15,simulation=False,parallel_session=None):
    """Optional wrapper: existing callers retain exact old behavior by default.

    Opt-in caller passes a persistent ParallelConfirmationSession and OMITs
    reader/station_reader; arbitrary overrides are refused before capture.
    The owned direct station recognizer is invoked on second-frame pixels only.
    """
    if parallel_session is None:
        return base.observe_pair(expected,profile=profile,calibration=calibration,reader=reader,station_reader=station_reader,
                                 capture=capture,attest=attest,clock=clock,max_age=max_age,simulation=simulation)
    if type(parallel_session) is not ParallelConfirmationSession or reader is not None or station_reader is not None:return refusal(simulation)
    return parallel_session._sample(expected,profile=profile,calibration=calibration,capture=capture,attest=attest,
                                    clock=clock,max_age=max_age,simulation=simulation)
