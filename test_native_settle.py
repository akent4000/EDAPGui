import ast,inspect,textwrap,tempfile,unittest,time,threading
from pathlib import Path
from dataclasses import replace
from native_settle_candidate import native_settle_visual as settle_visual,NativeSettledCachedObservationSession as SettledCachedObservationSession,_NativeSettleCore as _SettleCore,native_capture_check,NativeSettleRecord
from trade_task_runtime import fixture_check
import numpy as np
from windows_visual_observation import _ObservationCore
from test_windows_quantity_adapter import FakeHarness,WIN,STATION,NOW
from trade_dialog_recognition import Text
HERE=Path(__file__).resolve().parent

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(self.tmp.cleanup)
        self.h=FakeHarness(Path(self.tmp.name))
    def args(self,**changes):
        h=self.h
        a=dict(order=h.order,scope=h.scope,directory=h.journal,graphics=h.root,window_reader=lambda:h.win,
               frame_reader=h.grab,profile_resolver=lambda *_:h.profile,wall=h.wall,mono=h.mono,dpi_initializer=lambda:True,
               zero_cal=h.cal,sleeper=lambda dt:setattr(h,'clock',h.clock+dt))
        a.update(changes);return a
    def settle(self,**changes):
        r=settle_visual(**self.args(**changes))
        self.assertFalse(r.trade_proof);self.assertFalse(r.full_fresh_state)
        self.assertEqual(r.pending_state,'unknown_not_checked')
        return r
    def test_exact_two_and_no_ocr(self):
        h=self.h;r=self.settle()
        self.assertTrue(r.stable_body_observed,r.reason)
        self.assertEqual(r.captured_frames,2)
        self.assertGreaterEqual(r.matched_interval_seconds,.12)
        self.assertEqual(h.ocr_calls,0)
    def test_transition_then_two_match(self):
        h=self.h
        def grab(im,stamp,w):
            im=im.copy()
            if h.calls>=2:im[1000,1500,0]^=1
            return im,stamp,w
        h.capture_hook=grab
        r=self.settle()
        self.assertTrue(r.stable_body_observed,r.reason)
        self.assertEqual(r.captured_frames,3)
    def test_never_stable_stops_after_three(self):
        h=self.h
        def grab(im,stamp,w):
            im=im.copy();im[1000,1500,0]=h.calls
            return im,stamp,w
        h.capture_hook=grab
        r=self.settle()
        self.assertFalse(r.stable_body_observed);self.assertEqual(h.calls,3)
    def test_unrelated_background_change_does_not_affect_body(self):
        h=self.h
        def grab(im,stamp,w):
            im=im.copy();im[0,0,0]=h.calls
            return im,stamp,w
        h.capture_hook=grab
        self.assertTrue(self.settle().stable_body_observed)
    def test_stale_capture_and_foreground(self):
        h=self.h;h.capture_hook=lambda im,t,w:(im,t-1,w)
        self.assertFalse(self.settle().stable_body_observed)
        h.win=replace(WIN,foreground=False)
        self.assertFalse(self.settle().stable_body_observed);self.assertEqual(h.calls,1)
    def test_changed_journal_fails(self):
        h=self.h
        def grab(im,t,w):
            if h.calls==2:h.append('CrewWage')
            return im,t,w
        h.capture_hook=grab
        self.assertFalse(self.settle().stable_body_observed)
    def test_slow_callback_deadline_no_more_capture(self):
        h=self.h
        def grab(im,t,w):h.clock+=2.01;return im,t,w
        h.capture_hook=grab
        r=self.settle()
        self.assertFalse(r.stable_body_observed)
        self.assertEqual(h.calls,1)
        self.assertIn('deadline',r.reason)
    def test_lying_sleep_no_spacing(self):
        r=self.settle(sleeper=lambda _:None)
        self.assertFalse(r.stable_body_observed)
        self.assertIn('spacing',r.reason)
    def test_new_full_sample_separate_capture_and_station(self):
        h=self.h
        session=SettledCachedObservationSession(reader=h.ocr,station_reader=h.station)
        result=session.sample_after_adjustment(**self.args())
        self.assertTrue(result.settle.stable_body_observed,result.settle.reason)
        self.assertTrue(result.benchmark.benchmark.result.visual_match,result.benchmark.benchmark.result.reason)
        self.assertEqual(h.calls,4)
        self.assertEqual(h.ocr_calls,9);self.assertEqual(h.station_reads,1)
        self.assertFalse(result.benchmark.benchmark.result.trade_proof)
    def test_full_sample_final_change_refuses_even_after_settle(self):
        h=self.h
        def grab(im,t,w):
            im=im.copy()
            if h.calls==4:im[1000,1500,0]^=1
            return im,t,w
        h.capture_hook=grab
        session=SettledCachedObservationSession(reader=h.ocr,station_reader=h.station)
        r=session.sample_after_adjustment(**self.args())
        self.assertTrue(r.settle.stable_body_observed)
        self.assertFalse(r.benchmark.benchmark.result.visual_match)
        self.assertEqual(r.benchmark.committed_cache_bytes,0)
    def test_failed_settle_no_full_sample_and_clears_cache(self):
        h=self.h
        def grab(im,t,w):
            im=im.copy();im[1000,1500,0]=h.calls
            return im,t,w
        h.capture_hook=grab
        session=SettledCachedObservationSession(reader=h.ocr,station_reader=h.station)
        r=session.sample_after_adjustment(**self.args())
        self.assertFalse(r.settle.stable_body_observed)
        self.assertIsNone(r.benchmark)
        self.assertEqual(h.ocr_calls,0);self.assertEqual(h.calls,3)
        self.assertFalse(session.cache.entries)
    def test_concurrent_busy_refuses(self):
        h=self.h;session=SettledCachedObservationSession(reader=h.ocr,station_reader=h.station)
        self.assertTrue(session._session_lock.acquire(False))
        try:
            r=session.sample_after_adjustment(**self.args())
            self.assertFalse(r.settle.stable_body_observed);self.assertIn('busy',r.settle.reason)
            self.assertEqual(h.calls,0);self.assertIsNone(r.benchmark)
        finally:session._session_lock.release()
    def test_capture_parity_only_limit(self):
        from settle_observation import _SettleCore as Original
        source=textwrap.dedent(inspect.getsource(Original.capture))
        source=source.replace("    ok,encoded=cv2.imencode('.png',bgr)\n    require(ok and encoded.nbytes<=20*1024*1024,'cannot_encode_bounded_native_capture')","    pixels=bgr.tobytes(order='C')\n    require(len(pixels)==NATIVE_BYTES and len(pixels)<=20*1024*1024,'invalid_bounded_native_pixels')")
        source=source.replace('record=Capture(uuid.uuid4().hex,self.scope.profile_id,\n                   ScreenshotFixture(encoded.tobytes(),captured_at,w.hwnd,2560,1600))','record=NativeSettleRecord(uuid.uuid4().hex,self.scope.profile_id,\n                                  NativeFrameMetadata(captured_at,w.hwnd,2560,1600),pixels)')
        self.assertEqual(ast.dump(ast.parse(source)),ast.dump(ast.parse(textwrap.dedent(inspect.getsource(_SettleCore.capture)))))
    def test_native_immutable_copy_not_executable_fixture(self):
        h=self.h
        args=self.args()
        for key in ('zero_cal','sleeper'):args.pop(key)
        a=_SettleCore(**args);a.prepare()
        h.capture_hook=lambda im,t,w:(im,t,w)
        record=a.capture()
        self.assertIs(type(record),NativeSettleRecord)
        im=native_capture_check(record,h.profile,h.wall())
        self.assertFalse(im.flags.writeable)
        old=int(im[0,0,0]);h.frame[0,0,0]^=1
        self.assertEqual(im[0,0,0],old)
        with self.assertRaises(Exception):fixture_check(record.screenshot,h.wall(),1.5)
        with self.assertRaises(Exception):native_capture_check(replace(record,pixels=b'bad'),h.profile,h.wall())
        with self.assertRaises(Exception):native_capture_check(record,h.profile,h.wall()+1.6)
    def test_bgra_exact_conversion(self):
        h=self.h
        args=self.args()
        for key in ('zero_cal','sleeper'):args.pop(key)
        a=_SettleCore(**args);a.prepare()
        h.capture_hook=lambda im,t,w:(np.dstack((im,np.full(im.shape[:2],255,np.uint8))),t,w)
        record=a.capture()
        self.assertTrue(np.array_equal(native_capture_check(record,h.profile,h.wall()),h.frame))


if __name__=='__main__':unittest.main()
