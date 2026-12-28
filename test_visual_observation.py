"""Synthetic-only tests. No real capture, no registry attestation."""
import ast,inspect,tempfile,unittest,sys,os,textwrap
from pathlib import Path
from dataclasses import replace
from windows_visual_observation import ObservationSession,_ObservationCore,AdapterBlocked
from visual_context import VisualMatch,VisualContext,validate_visual_context,_observe_pair
from test_windows_quantity_adapter import FakeHarness,WIN,PROFILE,STATION,NOW
from trade_dialog_recognition import Text
from quantity_reviewer import validate_context,review,BoundEvidence
from windows_quantity_adapter import WindowsQuantityAdapter
HERE=Path(__file__).resolve().parent

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(self.tmp.cleanup)
        self.h=FakeHarness(Path(self.tmp.name))
    def args(self,h,**changes):
        args=dict(order=h.order,scope=h.scope,directory=h.journal,graphics=h.root,
                  window_reader=lambda:h.win,frame_reader=h.grab,profile_resolver=lambda *_:h.profile,
                  wall=h.wall,mono=h.mono,dpi_initializer=lambda:True)
        args.update(changes)
        return args
    def sample(self,h=None,**changes):
        h=h or self.h
        s=ObservationSession(reader=h.ocr,station_reader=h.station)
        r=s.sample(zero_cal=h.cal,**self.args(h,**changes))
        self.assertIs(type(r.result),VisualMatch)
        self.assertFalse(r.result.trade_proof)
        self.assertEqual(r.result.pending_state,'unknown_not_checked')
        self.assertEqual(r.result.registry_authority,'unavailable_not_attested')
        self.assertTrue(r.result.observation_only)
        self.assertFalse(hasattr(r.result,'capture_id'))
        self.assertFalse(hasattr(r.result,'action_authorized'))
        return r
    def test_match_without_ledger_claim(self):
        h=self.h
        # A ledger state is deliberately not consulted, even if an old
        # checkpoint exists; diagnostic doesn't claim transaction eligibility.
        (h.reg/'unknown.lock').touch()
        r=self.sample()
        self.assertTrue(r.result.visual_match,r.result.reason)
        self.assertEqual(r.result.display['quantity'],21)
        self.assertEqual((r.captured_frames,r.initial_ocr_calls,r.fresh_station_ocr_calls),(2,9,1))
        self.assertLess(r.result.final_frame_age_seconds,1.5)
        self.assertTrue((h.reg/'unknown.lock').exists())
    def test_zero_explicit_visual_only(self):
        p=Path(self.tmp.name)/'zero';p.mkdir()
        h=FakeHarness(p,q=0)
        r=self.sample(h)
        self.assertTrue(r.result.visual_match,r.result.reason)
        self.assertEqual(r.result.display['total_method'],'explicit_exact_zero_raster')
    def test_core_cannot_call_authority_paths(self):
        a=_ObservationCore(**self.args(self.h))
        with self.assertRaises(AdapterBlocked):a.run()
        with self.assertRaises(AdapterBlocked):a.attest(None)
        with self.assertRaises(AdapterBlocked):a._pending()
        self.assertEqual(self.h.calls,0)
    def test_changed_modal_and_station(self):
        h=self.h
        def change(img,stamp,w):
            img=img.copy()
            if h.calls==2:img[500,1000,0]^=1
            return img,stamp,w
        h.capture_hook=change
        r=self.sample()
        self.assertFalse(r.result.visual_match);self.assertIsNone(r.result.display)
        self.assertIn('pixels changed',r.result.reason)
    def test_outside_animation_passes_fresh_station_required(self):
        h=self.h
        def change(img,stamp,w):
            img=img.copy()
            if h.calls==2:img[0,0,1]^=1
            return img,stamp,w
        h.capture_hook=change
        r=self.sample()
        self.assertTrue(r.result.visual_match,r.result.reason)
        self.assertEqual(h.station_reads,1)
    def test_wrong_station_final_refuses(self):
        h=self.h;h.station=lambda _:Text('wrong',.99)
        r=self.sample();self.assertFalse(r.result.visual_match)
        self.assertIn('station',r.result.reason)
    def test_bad_preflight_no_capture(self):
        for kwargs in (dict(dpi_initializer=lambda:False),dict(profile_resolver=lambda *_:'0'*64)):
            self.assertFalse(self.sample(**kwargs).result.visual_match)
        self.assertEqual(self.h.calls,0)
    def test_stale_status_and_changed_journal(self):
        h=self.h
        os.utime(h.journal/'Status.json',(NOW-3600,NOW-3600))
        self.assertFalse(self.sample().result.visual_match)
        self.assertEqual(h.calls,0)
        os.utime(h.journal/'Status.json',(NOW,NOW))
        h.ocr_hook=lambda:h.append('CrewWage') if h.ocr_calls==1 else None
        self.assertFalse(self.sample().result.visual_match)
        self.assertEqual(h.calls,1)
    def test_slow_final_refuses(self):
        h=self.h
        def slow(_):h.clock+=1.51;return Text(STATION,.95)
        h.station=slow
        r=self.sample();self.assertFalse(r.result.visual_match);self.assertIsNone(r.result.display)
    def test_stale_capture_and_foreground(self):
        h=self.h;h.capture_hook=lambda img,stamp,w:(img,stamp-1,w)
        self.assertFalse(self.sample().result.visual_match)
        self.assertEqual(h.calls,1)
        h.win=replace(WIN,foreground=False)
        self.assertFalse(self.sample().result.visual_match)
        self.assertEqual(h.calls,1)
    def test_retains_initialized_reader_across_independent_samples(self):
        # Same callable instance, with new fake current capture/context each time.
        h=self.h
        class Shared:
            def __init__(self):self.current=h;self.count=0
            def __call__(self,img):self.count+=1;return self.current.ocr(img)
        model=Shared();s=ObservationSession(reader=model,station_reader=lambda im:model.current.station(im))
        a=s.sample(zero_cal=h.cal,**self.args(h));self.assertTrue(a.result.visual_match,a.result.reason)
        path=Path(self.tmp.name)/'second';path.mkdir()
        h2=FakeHarness(path);model.current=h2
        b=s.sample(zero_cal=h2.cal,**self.args(h2));self.assertTrue(b.result.visual_match,b.result.reason)
        self.assertEqual(model.count,18);self.assertEqual((h.calls,h2.calls),(2,2))
    def test_adapter_source_parity(self):
        def src(method):return textwrap.dedent(inspect.getsource(method))
        def body(s):
            t=ast.parse(s)
            t.body[0].body=t.body[0].body[1:]
            return ast.dump(t)
        expected=src(WindowsQuantityAdapter.prepare).replace("    require(type(self.pending_guard) is PendingGuard,'independent_durable_registry_guard_required')\n",'').replace('    self.pending=self.pending_guard.snapshot()\n','').replace('self._pending();','')
        self.assertEqual(body(expected),body(src(_ObservationCore.prepare)))
        expected=src(WindowsQuantityAdapter.capture).replace('self._pending();','').replace(';self._pending()','')
        self.assertEqual(body(expected),body(src(_ObservationCore.capture)))
        expected=src(WindowsQuantityAdapter.attest).replace('def attest(', 'def visual_context(').replace('self._pending();','').replace(';self._pending()','').replace('return BoundEvidence(', 'return VisualContext(').replace("evidence,begun,True,'type9')","evidence,begun,'type9')")
        self.assertEqual(body(expected),body(src(_ObservationCore.visual_context)))
    def test_validation_source_parity(self):
        src=inspect.getsource(validate_context)
        expected=src.replace('def validate_context(', 'def validate_visual_context(').replace('type(bound) is BoundEvidence','type(bound) is VisualContext').replace("and bound.no_pending_transaction is True and bound.ship_type=='type9','stale independent context, wrong hull or outstanding transaction'","and bound.ship_type=='type9','stale independent context or wrong hull'")
        self.assertEqual(ast.dump(ast.parse(expected)),ast.dump(ast.parse(inspect.getsource(validate_visual_context))))
        # Pair algorithm identical except docstring, context type and response.
        expected=inspect.getsource(review).replace('def review(', 'def _observe_pair(').replace('validate_context(', 'validate_visual_context(').replace("return Result(True,'diagnostic only; current exact pixels and independently attested context match',fields,\n                      second.capture_id,second.screenshot.captured_at)","return VisualMatch(True,'matching display and independent current context only',asdict(fields),end-second.screenshot.captured_at)").replace('return Result(False,str(exc))','return VisualMatch(False,str(exc))')
        def body(s):
            t=ast.parse(s);t.body[0].body=t.body[0].body[1:]
            return ast.dump(t)
        self.assertEqual(body(expected),body(inspect.getsource(_observe_pair)))

if __name__=='__main__':unittest.main()
