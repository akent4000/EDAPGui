"""Synthetic-only callback tests: no model files, game captures or actual input."""
import sys,unittest,threading
from pathlib import Path
from unittest.mock import patch
from dataclasses import replace
import numpy as np
ROOT=Path(__file__).resolve().parent;sys.path.insert(0,str(ROOT))
import generic_confirmation_pair as base
import parallel_confirmation_observer as w
from test_confirmation_pair_synthetic import Harness,P,ST
from test_generic_market_synthetic import build
from trade_dialog_recognition import Text
from fixed_role_ocr_candidate import OCRFailure

def key(im):return im.shape,im.dtype.str,im.tobytes()

class StubState:
    def __init__(self,h,side,commodity,*,mode='ok',delay=False):
        im,_,_,get=build(side,commodity);read=get();_,rois,_,_=base.side_geometry(side)
        roles=['station','heading','item','qty','unit','balance','cargo','total']+(['profit'] if side=='sell' else [])+[side]
        self.data={key(base.visual.crop(im,rois[role])):read(base.visual.crop(im,rois[role])) for role in roles}
        self.h=h;self.mode=mode;self.delay=delay;self.lock=threading.Lock();self.active=0;self.calls=0;self.direct=0

class Predictor:
    def __init__(self,state):self.state=state
    def predict(self,images,batch_size):
        s=self.state
        with s.lock:
            s.active+=1;s.calls+=1
            if s.calls==1:
                # Synthetic timing only: all initial OCR is deliberately longer
                # than frame age, but still below full observation deadline.
                s.h.now+=20 if s.delay else 2.0
            assert s.h.calls==1 and s.h.attests==1
        try:
            if s.mode=='error':raise RuntimeError('synthetic inference failure')
            if s.mode=='partial':return []
            out=[]
            for im in images:
                text=s.data[key(im)];out.append(dict(input_img=im.copy(),rec_text=text.text,rec_score=text.confidence))
            if s.mode=='wrong_pixels':out[0]['input_img'][0,0,0]^=1
            return out
        finally:
            with s.lock:s.active-=1

class Line:
    def __init__(self,state):self.state=state;self.model=Predictor(state)
    def __call__(self,image):
        s=self.state
        with s.lock:
            assert s.active==0 and s.h.calls==2 and s.h.attests==1
            s.direct+=1
        return s.h.station(image)

def session(h,side='buy',commodity='gold',**kw):
    state=StubState(h,side,commodity,**kw);return w.ParallelConfirmationSession.for_simulation(Line(state),Line(state)),state

def args(h,**kw):
    out=dict(profile=P,calibration=h.cal,capture=h.capture,attest=h.attest,clock=h.clock,simulation=True)
    out.update(kw);return out

class Tests(unittest.TestCase):
    def run_parallel(self,h,s,**kw):
        r=w.observe_pair(h.expected,**args(h,parallel_session=s,**kw));self.assertTrue(r.diagnostic_only);self.assertFalse(r.trade_proof or r.action_authorized or r.navigation_permit or r.submission_permit);return r
    def test_default_original_path_unchanged(self):
        for side in ('buy','sell'):
            for commodity in ('gold','silver'):
                h=Harness(side,commodity);a=h.observe();q=Harness(side,commodity);b=w.observe_pair(q.expected,**args(q,reader=q.ocr,station_reader=q.station));self.assertEqual(a,b);self.assertEqual(q.ocr_calls,h.ocr_calls)
    def test_four_parallel_result_displays_equal_baseline(self):
        for side in ('buy','sell'):
            for commodity in ('gold','silver'):
                a=Harness(side,commodity).observe();h=Harness(side,commodity);s,state=session(h,side,commodity)
                try:r=self.run_parallel(h,s)
                finally:s.close()
                self.assertTrue(a.observed);self.assertTrue(r.observed,r);self.assertEqual(r.display,a.display);self.assertEqual(r.source_kind,a.source_kind)
                self.assertEqual((h.calls,h.attests,state.direct,h.station_reads,state.active),(2,2,1,1,0));self.assertEqual(state.calls,10 if side=='sell' else 9);self.assertLessEqual(r.final_frame_age,1.5)
    def test_initial_context_and_visual_gate_no_batch(self):
        for break_context in (True,False):
            h=Harness();s,state=session(h)
            if break_context:h.e.status_json['GuiFocus']=0
            else:h.im[830:905,685:1334]=0
            try:self.assertFalse(self.run_parallel(h,s).observed);self.assertEqual((state.calls,state.direct,h.calls),(0,0,1))
            finally:s.close()
    def test_failed_or_partial_or_wrong_pixel_model_no_fallback(self):
        for mode in ('error','partial','wrong_pixels'):
            h=Harness();s,state=session(h,mode=mode)
            try:self.assertFalse(self.run_parallel(h,s).observed);self.assertEqual((h.calls,h.ocr_calls,state.direct,state.active),(1,0,0,0))
            finally:s.close()
    def test_wrong_role_and_incomplete_consumption_block_recapture(self):
        original=base.visual.inspect
        def wrong(im,reader,*a,**kw):return original(im,lambda x:reader(x[1:]),*a,**kw)
        h=Harness();s,state=session(h)
        try:
            with patch.object(base.visual,'inspect',wrong):self.assertFalse(self.run_parallel(h,s).observed)
            self.assertEqual((state.calls,h.calls,state.direct),(0,1,0))
        finally:s.close()
        def partial(im,reader,*a,**kw):
            reader(base.visual.crop(im,base.visual.BUY_ROIS['station']))
            return base.visual.Result(True,'synthetic partial accepted',dict(station=ST))
        h=Harness();s,state=session(h)
        try:
            with patch.object(base.visual,'inspect',partial):self.assertFalse(self.run_parallel(h,s).observed)
            self.assertEqual((h.calls,state.direct),(1,0))
        finally:s.close()
    def test_fake_reader_or_fake_session_or_false_origin_refuse_before_capture(self):
        h=Harness();s,state=session(h)
        try:
            for change in (dict(reader=h.ocr),dict(station_reader=h.station),dict(simulation=False)):
                self.assertFalse(self.run_parallel(h,s,**change).observed)
            self.assertFalse(w.observe_pair(h.expected,**args(h,parallel_session=object())).observed)
            self.assertEqual((h.calls,state.calls,state.direct),(0,0,0))
        finally:s.close()
    def test_reentrant_and_close_while_active_refuse(self):
        h=Harness();s,state=session(h);nested=[]
        def capture():
            if h.calls==0:
                nested.append(self.run_parallel(h,s));self.assertFalse(nested[-1].observed)
                with self.assertRaises(OCRFailure):s.close()
            return h.capture()
        try:r=self.run_parallel(h,s,capture=capture);self.assertTrue(r.observed,r);self.assertEqual(len(nested),1);self.assertEqual(h.calls,2)
        finally:s.close()
        self.assertFalse(self.run_parallel(h,s).observed)
    def test_deadline_and_fresh_station_and_full_geometry_unchanged(self):
        h=Harness();s,state=session(h,delay=True)
        try:self.assertFalse(self.run_parallel(h,s).observed);self.assertEqual((h.calls,state.direct),(1,0))
        finally:s.close()
        for change in ('late','wrong_station','modal_edge','late_final_context'):
            h=Harness('sell','silver');s,state=session(h,'sell','silver')
            if change=='late':h.station_delay=1.401
            if change=='wrong_station':h.station_text='other'
            if change=='modal_edge':
                def hook(im,n):
                    if n==2:im[1279,1900,0]^=1
                    return im
                h.pixel_hook=hook
            original=base.context_binding;count=[]
            def bind(*a):
                out=original(*a);count.append(1)
                if change=='late_final_context' and len(count)==2:h.now+=1.4
                return out
            try:
                with patch.object(base,'context_binding',bind):self.assertFalse(self.run_parallel(h,s).observed)
                self.assertEqual(h.calls,2);self.assertEqual(state.direct,0 if change=='modal_edge' else 1)
            finally:s.close()
    def test_reviewed_source_order_guard(self):
        self.assertTrue(w.reviewed_observer());h=Harness();s,state=session(h)
        try:
            with patch.object(base,'observe_pair',lambda *a,**k:self.fail('unreviewed base must never run')):self.assertFalse(self.run_parallel(h,s).observed)
            self.assertEqual((h.calls,state.calls),(0,0))
        finally:s.close()
    def test_cached_factory_refuses_each_model_or_config_mismatch_before_init(self):
        # No real model load here. Simulate exact hashes for other two files
        # and fail the targeted third, proving both config pins are required.
        class Digest:
            def __init__(self,value):self.value=value
            def hexdigest(self):return self.value
        for bad in w.RECOGNIZER_FILE_SHA256:
            def sha(raw):
                name=raw.decode();return Digest('0'*64 if name==bad else w.RECOGNIZER_FILE_SHA256[name])
            with patch.object(w.Path,'is_file',return_value=True),patch.object(w.Path,'read_bytes',lambda p:p.name.encode()),patch.object(w.hashlib,'sha256',sha),patch.object(w,'LocalLineOCR',side_effect=AssertionError('must not initialize mismatched cache')):
                with self.assertRaises(OCRFailure):w.ParallelConfirmationSession.from_cached_model('synthetic-model')

if __name__=='__main__':unittest.main()
