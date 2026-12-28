"""Synthetic timing and unchanged transaction semantics; no game I/O."""
import json
from dataclasses import asdict,replace
import unittest
from unittest.mock import patch
import itertools

import trade_task_runtime as runtime
import test_trade_post_snapshot_transient as fixtures

class TimingTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.SyntheticFixture()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.t=runtime.TradeStageTiming()
        self.ap=runtime.TradeRuntime(self.f.reader,self.f.store,
                  dialog_verifier=self.f.verify,foreground_verifier=self.f.foreground,
                  clock=lambda:self.f.now,timing=self.t)
        self.calls=[]
    def submit(self):
        def fake(permit):
            disk=self.f.store.load()
            self.assertEqual(disk.task.phase,runtime.Phase.ISSUED)
            self.assertIn(permit.token,disk.consumed_tokens)
            self.calls.append(permit.token)
        return self.ap.submit_once(self.f.fixture,fake)
    def prepare(self):return self.ap.prepare(self.f.order,self.f.fixture)
    def stages(self):return [x.stage for x in self.t.snapshot()]
    def test_exact_stages_and_single_callback_on_success(self):
        ticks=itertools.count(0,100)
        with patch('trade_task_runtime.time.perf_counter_ns',side_effect=lambda:next(ticks)):
            self.prepare();self.submit();self.f.commit_event()
            final=self.ap.observe_once()
        self.assertEqual(final.task.phase,runtime.Phase.COMMITTED)
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.stages(),[
            'prepare_dialog_verifier','prepare_preview','prepare_snapshot','prepare_evidence_freshness',
            'prepare_plan','prepare_checkpoint','submit_load','submit_dialog_verifier','submit_preview',
            'submit_snapshot','submit_evidence_freshness','submit_claim','submit_checkpoint',
            'submit_final_freshness','submit_callback','observe_load','observe_receipt_poll',
            'observe_reconcile','observe_cas'])
        samples=self.t.snapshot()
        for x in samples:
            self.assertEqual(x.duration_ns,300 if x.stage.endswith('_preview') else 100)
            self.assertEqual(x.outcome,'returned')
        raw=json.dumps([asdict(x) for x in samples])
        for private in (self.f.order.order_id,self.f.order.station,self.f.order.system,
                          self.f.order.commodity,self.calls[0],str(self.f.root),'10000000'):
            self.assertNotIn(private,raw)
    def test_callback_uncertainty_remains_issued_no_duplicate(self):
        self.prepare()
        def fake(p):
            self.calls.append(p.token)
            raise RuntimeError('private exception payload')
        with self.assertRaises(runtime.Rejected):self.ap.submit_once(self.f.fixture,fake)
        self.assertEqual(self.f.store.load().task.phase,runtime.Phase.ISSUED)
        with self.assertRaises(runtime.Rejected):self.ap.submit_once(self.f.fixture,fake)
        self.assertEqual(len(self.calls),1)
        samples=[p for p in self.t.snapshot() if p.stage=='submit_callback']
        self.assertEqual(len(samples),1);self.assertEqual(samples[0].outcome,'raised')
        self.assertNotIn('private exception payload',repr(self.t.snapshot()))
        self.f.commit_event();self.assertEqual(self.ap.observe_once().task.phase,runtime.Phase.COMMITTED)
    def test_foreground_failure_blocks_after_durable_issue(self):
        self.prepare()
        count=0
        def fg():
            nonlocal count
            count+=1
            return replace(self.f.foreground(),is_foreground=count<3)
        self.ap.foreground_verifier=fg
        result=self.submit()
        self.assertEqual(result.task.phase,runtime.Phase.BLOCKED)
        self.assertIn(result.task.token,result.consumed_tokens)
        self.assertEqual(self.calls,[])
        self.assertIn('submit_checkpoint',self.stages())
        self.assertIn('submit_block_cas',self.stages())
        self.assertNotIn('submit_callback',self.stages())
        f=next(x for x in self.t.snapshot() if x.stage=='submit_final_freshness')
        self.assertEqual(f.outcome,'raised')
    def test_stale_preview_does_not_issue(self):
        self.f.now=102
        with self.assertRaises(runtime.Rejected):self.prepare()
        self.assertFalse(self.f.store.path.exists())
        self.assertEqual(self.stages(),['prepare_preview'])
        self.assertEqual(self.t.snapshot()[0].outcome,'raised')
    def test_observe_wait_and_deadline_no_extra_poll(self):
        self.ap.prepare(self.f.order,self.f.fixture,timeout=5);self.submit()
        self.f.now=101
        self.assertEqual(self.ap.observe_once().task.phase,runtime.Phase.WAITING)
        n=self.stages().count('observe_receipt_poll')
        self.f.now=106
        self.assertEqual(self.ap.observe_once().task.phase,runtime.Phase.BLOCKED)
        self.assertEqual(self.stages().count('observe_receipt_poll'),n)
        self.assertEqual(self.stages().count('observe_cas'),2)
    def test_metric_clock_failure_both_boundaries_does_not_change_results(self):
        with patch('trade_task_runtime.time.perf_counter_ns',side_effect=RuntimeError('metric clock failed')):
            self.prepare();self.submit();self.f.commit_event()
            self.assertEqual(self.ap.observe_once().task.phase,runtime.Phase.COMMITTED)
        self.assertEqual(self.calls.__len__(),1);self.assertEqual(self.t.snapshot(),())
    def test_metric_clock_end_failure_preserves_callback_exception(self):
        self.prepare()
        def failed(_):raise RuntimeError('callback failure')
        ticks=itertools.cycle([0,RuntimeError('end clock failed')])
        def clock():
            n=next(ticks)
            if isinstance(n,Exception):raise n
            return n
        with patch('trade_task_runtime.time.perf_counter_ns',side_effect=clock):
            with self.assertRaisesRegex(runtime.Rejected,'caller callback uncertain'):
                self.ap.submit_once(self.f.fixture,failed)
        self.assertEqual(self.f.store.load().task.phase,runtime.Phase.ISSUED)
    def test_append_failure_does_not_change_result(self):
        class Broken:
            def append(self,_):raise MemoryError('synthetic')
        self.t._samples=Broken()
        self.prepare();self.submit();self.f.commit_event()
        self.assertEqual(self.ap.observe_once().task.phase,runtime.Phase.COMMITTED)
        self.assertEqual(len(self.calls),1)
    def test_bounded_samples_and_invalid_clock_ticks(self):
        self.t=runtime.TradeStageTiming(2);self.ap.timing=self.t
        self.prepare()
        self.assertEqual(self.stages(),['prepare_plan','prepare_checkpoint'])
        with patch('trade_task_runtime.time.perf_counter_ns',side_effect=itertools.cycle([2,1])):
            with self.t.measure('observe_load'):pass
        self.assertEqual(self.stages(),['prepare_plan','prepare_checkpoint'])
        with self.assertRaises(ValueError):runtime.TradeStageTiming(513)
    def test_disabled_default_does_not_read_metric_clock(self):
        self.ap.timing=None
        with patch('trade_task_runtime.time.perf_counter_ns') as metric:
            self.prepare();self.submit();self.f.commit_event()
            self.assertEqual(self.ap.observe_once().task.phase,runtime.Phase.COMMITTED)
        metric.assert_not_called();self.assertEqual(self.t.snapshot(),())
    def test_measurement_does_not_repeat_evidence_callbacks_or_wall_clock(self):
        calls=[]
        verifier=self.ap.dialog_verifier
        fg=self.ap.foreground_verifier
        wall=self.ap.clock
        def count(name,fn,*a):
            calls.append(name);return fn(*a)
        self.ap.dialog_verifier=lambda f:count('verifier',verifier,f)
        self.ap.foreground_verifier=lambda:count('foreground',fg)
        self.ap.clock=lambda:count('wall',wall)
        self.prepare();self.submit()
        self.assertEqual(calls,[
            'wall','foreground','verifier','wall','foreground',
            'wall','foreground','verifier','wall','foreground','wall','foreground'])
    def test_unrecognized_stage_not_stored(self):
        with self.t.measure('private arbitrary token'):pass
        self.assertEqual(self.t.snapshot(),())

    def test_expensive_verifier_still_rejected_by_final_evidence_freshness(self):
        def slow(f):
            proof=self.f.verify(f)
            self.f.now=102 # synthetic wall time advances over original 1.5s age
            return proof
        self.ap.dialog_verifier=slow
        with self.assertRaises(runtime.Rejected):self.prepare()
        self.assertFalse(self.f.store.path.exists())
        self.assertIn('prepare_dialog_verifier',self.stages())
        self.assertEqual(self.t.snapshot()[-1].stage,'prepare_evidence_freshness')
        self.assertEqual(self.t.snapshot()[-1].outcome,'raised')
if __name__=='__main__':unittest.main()
