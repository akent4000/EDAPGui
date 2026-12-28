import unittest,tempfile,sys,ast,inspect,time,threading
from pathlib import Path
from dataclasses import replace
import numpy as np
from windows_cached_observation import CachedObservationSession
from role_cache import RoleCache,CACHE_ROLES,MAX_BYTES,MAX_SAMPLES,inspect_roles,observe_cached_pair
from test_windows_quantity_adapter import FakeHarness,NOW,STATION,BALANCE,CAP,MODEL_PRICE,frame
from trade_dialog_recognition import Text
from quantity_reviewer import inspect_pixels
HERE=Path(__file__).resolve().parent

class CacheTests(unittest.TestCase):
    def setUp(self):
        self.cache=RoleCache();self.calls=0;self.a=np.zeros((10,20,3),np.uint8)
    def read(self,im):
        self.calls+=1;return Text('exact',.95)
    def sample(self,scope,role='heading',pixels=None,success=True,now=1):
        self.cache.begin(scope,now)
        text=self.cache.read(role,self.a if pixels is None else pixels,self.read)
        hit=self.cache.hits;self.cache.finish(success);return text,hit
    def test_exact_pixel_only(self):
        self.assertEqual(self.sample('a')[1],0)
        self.assertEqual(self.sample('a')[1],1)
        b=self.a.copy();b[0,0,0]=1
        self.assertEqual(self.sample('a',pixels=b)[1],0)
        self.assertEqual(self.calls,2)
    def test_scope_model_visit_change_never_reuse(self):
        self.sample(('model1','profile1','visit1','market1'))
        self.assertEqual(self.sample(('model2','profile1','visit1','market1'))[1],0)
        self.assertEqual(self.sample(('model2','profile2','visit1','market1'))[1],0)
        self.assertEqual(self.sample(('model2','profile2','visit2','market1'))[1],0)
        self.assertEqual(self.sample(('model2','profile2','visit2','market2'))[1],0)
    def test_failed_sample_clears_previous_and_staged(self):
        self.sample('a');self.sample('a',success=False)
        self.assertEqual(self.cache.entries,{})
        self.assertEqual(self.sample('a')[1],0)
    def test_dynamic_roles_always_read(self):
        for role in ('station','qty','total','buy'):
            self.sample('a',role=role)
            self.assertEqual(self.sample('a',role=role)[1],0)
            self.assertNotIn(role,self.cache.entries)
    def test_byte_bound(self):
        a=np.zeros((1024,1024,3),np.uint8)
        self.sample('a',pixels=a)
        self.assertFalse(self.cache.entries)
        self.cache.begin('a',1)
        b=np.zeros((512,512,3),np.uint8)
        for role in CACHE_ROLES:self.cache.read(role,b,self.read)
        self.cache.finish(True)
        self.assertLessEqual(sum(e.pixels.nbytes for e in self.cache.entries.values()),MAX_BYTES)
    def test_ttl_sequence_count_and_reset(self):
        self.sample('a',now=1)
        self.assertEqual(self.sample('a',now=62)[1],0)
        self.cache.samples=MAX_SAMPLES
        self.assertEqual(self.sample('a',now=63)[1],0)
        self.cache.reset()
        self.assertEqual(self.sample('a',now=64)[1],0)
    def test_source_field_validators_unchanged(self):
        source=inspect.getsource(inspect_pixels).replace('def inspect_pixels(img,reader,','def inspect_roles(img,cache,reader,')
        for role in ('heading','item','unit','balance','cargo'):
            source=source.replace("read_text(reader,img,ROIS['"+role+"']", "read_text(lambda patch:cache.read('"+role+"',patch,reader),img,ROIS['"+role+"']")
        self.assertEqual(ast.dump(ast.parse(source)),ast.dump(ast.parse(inspect.getsource(inspect_roles))))

class Integration(unittest.TestCase):
    def test_concurrent_sample_and_reset_refuse_without_mutating_owner(self):
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            h=FakeHarness(Path(tmp));entered=threading.Event();release=threading.Event();outputs=[]
            session=CachedObservationSession(reader=h.ocr,station_reader=h.station)
            args=dict(order=h.order,scope=h.scope,directory=h.journal,graphics=h.root,window_reader=lambda:h.win,
                      frame_reader=h.grab,profile_resolver=lambda *_:h.profile,wall=h.wall,mono=h.mono,dpi_initializer=lambda:True,zero_cal=h.cal)
            def hook():
                # Station, heading and item OCR calls occurred; heading already
                # staged when item callback blocks. Another caller must not
                # touch the in-flight staged cache.
                if h.ocr_calls==3:
                    entered.set()
                    if not release.wait(5):raise RuntimeError('synthetic timeout')
            h.ocr_hook=hook
            worker=threading.Thread(target=lambda:outputs.append(session.sample(**args)),daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertIn('heading',session.cache.staged)
                stage=session.cache.staged
                key=session.cache.active
                blocked=session.sample(**args)
                self.assertFalse(blocked.benchmark.result.visual_match)
                self.assertFalse(blocked.benchmark.result.trade_proof)
                self.assertEqual(blocked.benchmark.result.pending_state,'unknown_not_checked')
                self.assertIn('busy',blocked.benchmark.result.reason)
                self.assertEqual(blocked.benchmark.captured_frames,0)
                self.assertEqual(blocked.benchmark.initial_ocr_calls,0)
                with self.assertRaisesRegex(RuntimeError,'busy'):session.reset()
                self.assertIs(session.cache.staged,stage)
                self.assertIs(session.cache.active,key)
                self.assertIn('heading',session.cache.staged)
            finally:
                release.set();worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(outputs),1)
            owner=outputs[0]
            self.assertTrue(owner.benchmark.result.visual_match,owner.benchmark.result.reason)
            self.assertEqual(owner.cache_hits,0)
            self.assertEqual(len(session.cache.entries),5)
            self.assertEqual(h.calls,2)
            session.reset()
            self.assertEqual(session.cache.entries,{})
    def test_same_sequence_and_failed_modal(self):
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            h=FakeHarness(Path(tmp));h.labels=None
            # Explicit direct fake OCR call order: cold 9, warm 4; same exact
            # static crop pixels, distinct quantity/total texts freshly read.
            def all_labels(q):
                return [Text(STATION,.95),Text('\u041a\u0443\u043f\u0438\u0442\u044c \u0442\u043e\u0432\u0430\u0440',.95),
                        Text('\u0417\u043e\u043b\u043e\u0442\u043e',.95),Text(f'{q}/{CAP}',.95),
                        Text(f'\u0417\u0430 \u0435\u0434\u0438\u043d\u0438\u0446\u0443: {MODEL_PRICE} KP.',.95),
                        Text(f'{BALANCE} KP.',.95),Text('0/784',.95),Text(f'{q*MODEL_PRICE} KP.',.95),Text('\u041a\u0443\u043f\u0438\u0442\u044c',.95)]
            def warm_labels(q):
                a=all_labels(q);return [a[i] for i in (0,3,7,8)]
            session=CachedObservationSession(reader=h.ocr,station_reader=h.station)
            args=dict(order=h.order,scope=h.scope,directory=h.journal,graphics=h.root,window_reader=lambda:h.win,
                  frame_reader=h.grab,profile_resolver=lambda *_:h.profile,wall=h.wall,mono=h.mono,dpi_initializer=lambda:True,zero_cal=h.cal)
            h.labels=iter(all_labels(21))
            first=session.sample(**args)
            self.assertTrue(first.benchmark.result.visual_match,first.benchmark.result.reason)
            self.assertEqual(first.cache_hits,0)
            h.labels=iter(warm_labels(167));h.frame=frame(167)
            second=session.sample(**args)
            self.assertTrue(second.benchmark.result.visual_match,second.benchmark.result.reason)
            self.assertEqual(second.cache_hits,5)
            self.assertEqual(second.benchmark.result.display['quantity'],167)
            self.assertEqual(second.benchmark.initial_ocr_calls,4)
            self.assertEqual(h.station_reads,2)
            h.labels=iter(warm_labels(293))
            def change(im,stamp,w):
                im=im.copy()
                if h.calls==6:im[500,1000,0]^=1
                return im,stamp,w
            h.capture_hook=change
            third=session.sample(**args)
            self.assertFalse(third.benchmark.result.visual_match)
            self.assertEqual(third.committed_cache_bytes,0)

if __name__=='__main__':unittest.main()
