import tempfile,unittest,cv2,numpy as np
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
from final_observation import FinalObservationGate,FinalCapture,SyntheticProfile,ROLES
from route_single_claim_candidate import Bridge,Context
from dedicated_route_fence import DedicatedCoordinator,Fence,Scope,Evidence,Quiescence
from game_hud_diagnostic import Window,TITLE,PROCESS
from trade_task_runtime import ScreenshotFixture,DialogProof,ForegroundProof
from trade_task_orchestrator import Phase
from trade_snapshot_adapter import Rejected
from route_task_orchestrator import Phase as RoutePhase
from test_route_single_claim_candidate import BridgeTests as Fixture
from test_route_task_orchestrator import rs

def image(outside=0,body_changed=False):
    a=np.full((100,200,3),20,np.uint8)
    a[10:90,10:180]=[30,60,90]
    a[20:35,20:50]=[120,80,40]
    if outside:a[95,190]=[outside,200,20]
    if body_changed:a[20,20]=[1,2,3]
    ok,encoded=cv2.imencode('.png',a);assert ok
    return encoded.tobytes()

class FinalTests(unittest.TestCase):
    def setUp(self):
        self.case=Fixture();self.case.setUp()
        c=self.case
        self.froot=c.root/'fence';self.froot.mkdir()
        self.f=Fence(self.froot);self.f.mode.write_text('{"version":1,"mode":"legacy"}')
        self.scope=Scope(c.e.cursor.file+':0:1',12,34,c.a.loadout.ship_id)
        self.window=Window(12,34,TITLE,PROCESS,True,True,False,(0,0,200,100))
        self.profile=SyntheticProfile('synthetic:body-v1',200,100,(10,10,180,90),
                         tuple((name,(20+i,20,21+i,21)) for i,name in enumerate(sorted(ROLES))))
        self.co=DedicatedCoordinator.arm(self.f,c.reg,c.owner,self.scope,Quiescence(True,True,True,True,True),
                    evidence_reader=lambda:Evidence(self.scope,c.now,True,True,True,False,False,True),
                    clock=lambda:c.now)
        self.capture_calls=0;self.verified=[];self.edges=[];self.reader_calls=0
        self.capture_mutator=lambda x:x;self.read_mutator=lambda e,p:e
        self.dialog_mutator=lambda d,f:d
        self.provider_delay=.02
        self.before=ScreenshotFixture(image(),c.clock,12,200,100)
        self.gate=FinalObservationGate(owner=c.owner,scope=self.scope,profile=self.profile,
                     capture_provider=self.capture,mono=lambda:c.now,wall=lambda:c.clock,
                     revoked=lambda:self.co.revoked.is_set() or self.f.status()['mode']!='dedicated')
        outer=self
        class Reader:
            def evidence(self,p):
                outer.reader_calls+=1
                return outer.read_mutator(replace(c.e,preview=p),p)
            def post(self,b):return c.post
        def verify(f):
            self.verified.append(f.digest)
            p=c.e.preview;d=c.e.market_record.data
            return self.dialog_mutator(DialogProof(f.digest,f.window_id,f.captured_at,'EliteDangerous64.exe',
                   True,True,p.market,d['StationName'],d['StarSystem'],p.side,p.commodity,p.amount,p.unit_price,p.total),f)
        self.bridge=Bridge(c.a,c.reg,c.owner,0,Reader(),read_before_batch=lambda cur:c.before,
                           context=lambda:Context(rs(c.now,c.status['Fuel']['FuelMain'],c.status['Balance']),c.now,c.foreground),
                           dialog_verifier=verify,foreground_verifier=lambda:ForegroundProof(12,'EliteDangerous64.exe',c.foreground,c.clock),
                           clock=lambda:c.clock,final_observation=self.gate)
    def tearDown(self):self.case.tearDown()
    def advance(self,seconds):
        self.case.now+=seconds;self.case.clock+=seconds
    def capture(self):
        self.capture_calls+=1
        self.assertEqual(self.bridge.store.inner.load().task.phase,Phase.ISSUED)
        self.assertEqual(self.bridge.store.inner.load(),self.gate.issued)
        self.advance(.01);a=self.case.now;w=self.case.clock
        self.advance(self.provider_delay)
        fixture=ScreenshotFixture(image(outside=40),w,12,200,100)
        return self.capture_mutator(FinalCapture('a'*32,fixture,self.scope,self.window,self.window,self.profile.profile_id,
                    a,self.case.now,w,self.case.clock))
    def prepare(self):return self.co.prepare_fake(self.bridge,self.before)
    def sink(self,edge,revoked):
        self.assertFalse(revoked.is_set())
        self.assertTrue(edge(lambda:self.edges.append('one') or True))
        with self.assertRaises(Rejected):edge(lambda:self.edges.append('duplicate'))
        return True
    def submit(self,sink=None):return self.co.submit_fake(self.bridge,self.before,sink or self.sink)
    def assert_blocked_after_issue(self):
        self.assertEqual(self.edges,[])
        self.assertFalse(self.gate.consumed);self.assertEqual(self.bridge.store.inner.load().task.phase,Phase.ISSUED)
        self.assertTrue(self.bridge.terminal);self.assertEqual(self.case.a.phase,RoutePhase.UNCERTAIN)
        with self.assertRaises(Rejected):self.submit()
    def test_exact_fresh_distinct_capture_actual_one_claim_and_edge(self):
        import trade_task_runtime as runtime
        with patch.object(runtime,'claim',wraps=runtime.claim) as claim:
            self.prepare();l=self.submit()
            self.assertEqual(claim.call_count,1)
        self.assertEqual(l.task.phase,Phase.ISSUED);self.assertEqual(self.capture_calls,1)
        self.assertEqual(self.verified,[self.before.digest,self.before.digest,self.gate.capture.fixture.digest])
        self.assertNotEqual(self.gate.capture.fixture.digest,self.before.digest)
        self.assertEqual(self.reader_calls,3);self.assertEqual(self.edges,['one'])
        self.assertTrue(self.gate.consumed)
        self.assertEqual(self.bridge.pre.preview.frame_id,self.gate.capture.fixture.digest)
        self.case.receipt();result=self.co.observe_fake(self.bridge)
        self.assertEqual(result.task.phase,Phase.COMMITTED)
        with self.assertRaises(Rejected):self.submit()
        self.assertEqual(self.edges,['one'])
    def test_changed_relevant_body_denied(self):
        self.prepare()
        self.capture_mutator=lambda c:replace(c,fixture=replace(c.fixture,png_bytes=image(outside=40,body_changed=True)))
        with self.assertRaises(Rejected):self.submit()
        self.assertEqual(self.capture_calls,1);self.assert_blocked_after_issue()
    def test_old_fixture_or_same_bytes_denied(self):
        self.prepare()
        self.capture_mutator=lambda c:replace(c,fixture=replace(c.fixture,png_bytes=self.before.png_bytes))
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue()
    def test_old_capture_timestamp_denied(self):
        self.prepare()
        self.capture_mutator=lambda c:replace(c,fixture=replace(c.fixture,captured_at=self.before.captured_at))
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue()
    def test_missing_capture_denied(self):
        self.prepare();self.capture_mutator=lambda c:None
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue();self.assertEqual(self.capture_calls,1)
    def test_wrong_window_and_profile_denied(self):
        self.prepare()
        self.capture_mutator=lambda c:replace(c,after=replace(c.after,pid=999),profile_id='synthetic:other')
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue()
    def test_outside_capture_bracket_denied(self):
        self.prepare();self.capture_mutator=lambda c:replace(c,mono_started=self.gate.issue_mono)
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue()
    def test_capture_provider_delay_over_hard_budget_denied(self):
        self.prepare();self.provider_delay=.26
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue()
    def test_actual_new_dialog_verifier_mismatch_denied(self):
        self.prepare()
        self.dialog_mutator=lambda d,f:replace(d,amount=2,total=200) if f.digest!=self.before.digest else d
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue()
    def test_independent_context_change_denied(self):
        self.prepare()
        def changed(e,p):
            if p.frame_id!=self.before.digest:
                return replace(e,context=replace(e.context,ship_id=999))
            return e
        self.read_mutator=changed
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue()
    def test_revoke_during_capture_denied(self):
        self.prepare()
        def stop(c):self.f.revoke();return c
        self.capture_mutator=stop
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue()
    def test_manual_revoke_before_final_edge_denied(self):
        self.prepare()
        def stop(edge,revoked):self.co.manual_takeover();edge(lambda:self.edges.append('one'))
        with self.assertRaises(Rejected):self.submit(stop)
        self.assert_blocked_after_issue()
    def test_final_edge_cannot_reset_issuance_budget(self):
        self.prepare()
        def late(edge,revoked):
            self.advance(.23) # .03 acquisition + .23 edge exceeds global .25
            edge(lambda:self.edges.append('one'))
        with self.assertRaises(Rejected):self.submit(late)
        self.assert_blocked_after_issue()
    def test_readback_delay_before_capture_counted(self):
        self.prepare()
        old=self.bridge.store.load
        def delayed():
            l=old()
            if l.task.phase==Phase.ISSUED and self.capture_calls==0:self.advance(.26)
            return l
        with patch.object(self.bridge.store,'load',side_effect=delayed):
            with self.assertRaises(Rejected):self.submit()
        self.assertEqual(self.capture_calls,0);self.assert_blocked_after_issue()
    def test_context_mutated_between_qualification_and_edge_denied(self):
        self.prepare()
        def changed(edge,revoked):
            self.bridge.pre.status_json['Balance']+=1
            edge(lambda:self.edges.append('one'))
        with self.assertRaises(Rejected):self.submit(changed)
        self.assert_blocked_after_issue()
    def test_provider_exception_does_not_retry(self):
        self.prepare()
        def fail(c):raise RuntimeError('fake acquisition failed')
        self.capture_mutator=fail
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue();self.assertEqual(self.capture_calls,1)
    def test_incomplete_profile_roles_refused(self):
        with self.assertRaises(Rejected):replace(self.profile,roles=self.profile.roles[:-1]).validate()
    def test_clock_jump_denied(self):
        self.prepare()
        def jump(c):self.case.clock+=1;return c
        self.capture_mutator=jump
        with self.assertRaises(Rejected):self.submit()
        self.assert_blocked_after_issue()


    def test_detached_boolean_edge_denied(self):
        self.prepare()
        def bare(edge,revoked):edge()
        with self.assertRaises(Rejected):self.submit(bare)
        self.assert_blocked_after_issue()
    def test_final_monitor_latency_included_in_deadline(self):
        self.prepare()
        old=self.gate.revoked;armed=[False]
        def slow():
            stopped=old()
            if armed[0]:self.advance(.3)
            return stopped
        self.gate.revoked=slow
        def delayed(edge,revoked):
            armed[0]=True
            edge(lambda:self.edges.append('one'))
        with self.assertRaises(Rejected):self.submit(delayed)
        self.assert_blocked_after_issue()

if __name__=='__main__':unittest.main()
