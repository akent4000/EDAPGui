import threading
import time
import unittest
from queue import Queue
from gui_lifecycle import IdleClose, IdleWake, OverlayCloseLatch

class Harness:
    def __init__(self):
        self.pending=[]; self.now=0; self.engine=True; self.resources=True
        self.busy=False; self.sealed=False; self.log=[]; self.voice=Queue(1); self.voice.put('full')
        self.close=IdleClose(prepare_idle=self.prepare,request_engine_exit=lambda:self.log.append('exit'),
                             engine_alive=lambda:self.engine,begin_cleanup=lambda:self.log.append('cleanup'),
                             cleanup_alive=lambda:self.resources,schedule=self.schedule,
                             report=lambda msg:self.log.append(msg),destroy=lambda:self.log.append('destroy'),
                             clock=lambda:self.now,timeout=.1,poll_ms=25)
    def prepare(self):
        if self.busy:return False
        self.sealed=True
        return True
    def schedule(self,ms,callback):
        self.pending.append((ms,callback))
    def tick(self):
        ms,cb=self.pending.pop(0);self.now+=ms/1000;cb()

class TestClose(unittest.TestCase):
    def test_idle_two_phase_and_full_voice_queue(self):
        h=Harness()
        self.assertEqual(h.close.request(),'stopping_engine')
        self.assertEqual(h.log,['exit'])
        h.tick();self.assertEqual(h.log,['exit'])
        h.engine=False;h.tick();self.assertEqual(h.log,['exit','cleanup'])
        h.resources=False;h.tick();self.assertEqual(h.log,['exit','cleanup','destroy'])
        self.assertEqual(h.close.state,'destroyed')
        self.assertEqual(h.voice.qsize(),1) # No Voice.say during idle close.
    def test_busy_close_preserves_manual_control(self):
        h=Harness();h.busy=True
        self.assertEqual(h.close.request(),'open')
        self.assertFalse(h.sealed);self.assertEqual(h.pending,[])
        h.busy=False
        self.assertEqual(h.close.request(),'stopping_engine')
    def test_rapid_duplicate_close_does_not_duplicate_signal_or_timer(self):
        h=Harness();h.close.request();h.close.request();h.close.request()
        self.assertEqual(h.log,['exit']);self.assertEqual(len(h.pending),1)
    def test_timeout_keeps_owner_ui_and_rechecks_late_engine(self):
        h=Harness();h.close.request()
        for _ in range(4):h.tick()
        self.assertEqual(h.close.state,'timed_out')
        self.assertFalse('destroy' in h.log)
        h.engine=False;h.resources=False;h.close.request()
        self.assertEqual(h.close.state,'destroyed')
        self.assertEqual(h.log.count('exit'),1);self.assertEqual(h.log.count('cleanup'),1)
    def test_timeout_resources_recheck_without_recleanup(self):
        h=Harness();h.engine=False;h.close.request()
        for _ in range(4):h.tick()
        self.assertEqual(h.close.state,'timed_out')
        h.resources=False;h.close.request()
        self.assertEqual(h.close.state,'destroyed');self.assertEqual(h.log.count('cleanup'),1)
    def test_failed_cleanup_window_retained(self):
        h=Harness();h.engine=False
        def fail():raise OSError()
        h.close.begin_cleanup=fail
        h.close.request()
        self.assertEqual(h.close.state,'failed')
        self.assertNotIn('destroy',h.log)
        h.close.request();self.assertNotIn('destroy',h.log)
    def test_ui_thread_enforced(self):
        h=Harness();errors=[]
        def attempt():
            try:h.close.request()
            except RuntimeError as e:errors.append(str(e))
        t=threading.Thread(target=attempt);t.start();t.join(1)
        self.assertEqual(len(errors),1);self.assertEqual(h.log,[])

class TestWake(unittest.TestCase):
    def test_wait_wakes_after_request_but_before_wait(self):
        w=IdleWake();self.assertTrue(w.before_cycle())
        w.notify()
        self.assertTrue(w.wait(0))
    def test_periodic_fallback_preserved(self):
        w=IdleWake();w.before_cycle()
        self.assertFalse(w.wait(.001))
    def test_exit_wakes_idle_and_stops_next_cycle(self):
        w=IdleWake();w.before_cycle();w.request_exit()
        self.assertTrue(w.wait(.001));self.assertFalse(w.before_cycle())
    def test_thread_latency_measured(self):
        w=IdleWake();ready=threading.Event();done=threading.Event()
        elapsed=[]
        def worker():
            w.before_cycle();ready.set()
            t=time.perf_counter();w.wait(1);elapsed.append(time.perf_counter()-t)
            done.set()
        t=threading.Thread(target=worker,daemon=True);t.start()
        self.assertTrue(ready.wait(1));w.notify()
        self.assertTrue(done.wait(.5));self.assertLess(elapsed[0],.5)
        t.join(1)

class TestOverlay(unittest.TestCase):
    def test_close_before_hwnd_publication(self):
        latch=OverlayCloseLatch();self.assertIsNone(latch.request())
        self.assertFalse(latch.publish(123)) # owner destroys window without pump
    def test_close_after_hwnd_publication(self):
        latch=OverlayCloseLatch();self.assertTrue(latch.publish(123))
        self.assertEqual(latch.request(),123)
        latch.destroyed(123);self.assertIsNone(latch.request())
    def test_concurrent_close_or_publish_race(self):
        for _ in range(50):
            latch=OverlayCloseLatch();barrier=threading.Barrier(2);result={}
            def closer():barrier.wait();result['close']=latch.request()
            t=threading.Thread(target=closer);t.start()
            barrier.wait();result['accepted']=latch.publish(123);t.join(1)
            self.assertEqual(result['accepted'], result['close']==123)

if __name__=='__main__':unittest.main()
