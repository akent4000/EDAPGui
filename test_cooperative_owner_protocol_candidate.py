import threading,unittest
from dataclasses import replace
from cooperative_owner_protocol_candidate import *
from gated_jump_cleanup_candidate import Fresh
from jump_validation_lab import System,Observation
from trade_snapshot_adapter import Batch,Cursor
from EDAP_data import FlagsInMainShip,FlagsFsdCharging

A=System("Fake origin",1);B=System("Fake target",2);R=(A,B)
baseline=Cursor("fake",10,0,"anchor")
scope=Scope(JumpScope("a"*32,A,B,R,6,11,22,baseline,False),"LoadGame:fake:1","b"*32)
def proof(t=0.,s=scope):
    return Evidence(s,t,True,True,True,True,True,True,False)
def parsed():
    return dict(version=2,nonce="c"*32,command="stop_and_hold",created=1000.,expires=1001.,
                run_id=scope.jump.run_id,owner_nonce="d"*32)

class Tests(unittest.TestCase):
    def make(self):
        t=[0.];p=Protocol(lambda:t[0],lambda:"d"*32)
        g=p.begin(scope,proof())
        self.assertIsInstance(g,Grant)
        req=StopRequest("c"*32,g.run_id,g.owner_nonce)
        return t,p,req
    def request(self,p,r,e=None):
        d=p.request_stop_and_hold(r,e or proof());self.assertFalse(d.authorizes_input);return d
    def test_oversized_numeric_fields_rejected(self):
        v=parsed()
        for field in ("created","expires"):
            with self.assertRaises(ValueError):
                parse_v2({**v,field:10**400},v["nonce"],1000.5)
        with self.assertRaises(ValueError):
            parse_v2(v,v["nonce"],10**400)

    def test_nonce_provider_failure_does_not_leave_owner(self):
        def unavailable():
            raise OSError("synthetic entropy failure")
        p=Protocol(lambda:0.,unavailable)
        self.assertEqual(p.begin(scope,proof()).state,"blocked")
        self.assertIsNone(p.scope)
        self.assertFalse(p.normal_continue())
        p.nonce_factory=lambda:"d"*32
        self.assertIsInstance(p.begin(scope,proof()),Grant)

    def test_strict_separate_v2_parser(self):
        v=parsed();r=parse_v2(v,v["nonce"],1000.5)
        self.assertEqual(r.run_id,scope.jump.run_id)
        for bad in ({**v,"version":1},{**v,"command":"stop"},{**v,"extra":True},
                    {**v,"expires":1010.},{**v,"owner_nonce":1}):
            with self.assertRaises(ValueError):parse_v2(bad,v["nonce"],1000.5)
        with self.assertRaises(ValueError):parse_v2(v,v["nonce"],1001.)
    def test_begin_requires_independent_override_monitor(self):
        p=Protocol(lambda:0.,lambda:"d"*32)
        d=p.begin(scope,replace(proof(),override_monitor_healthy=False))
        self.assertEqual(d.state,"blocked");self.assertFalse(p.normal_continue())
    def test_explicit_stop_turns_off_normal_without_async(self):
        t,p,r=self.make();self.assertTrue(p.normal_continue())
        self.assertEqual(self.request(p,r).state,"stop_requested")
        self.assertFalse(p.normal_continue())
        self.assertTrue(p.cleanup_owner(proof()).cooperative_cancel)
    def test_wrong_nonce_or_run_does_not_stop_correct_owner(self):
        t,p,r=self.make()
        for bad in (replace(r,owner_nonce="e"*32),replace(r,run_id="f"*32),replace(r,owner_nonce=4)):
            self.assertEqual(self.request(p,bad).state,"blocked");self.assertTrue(p.normal_continue())
    def test_manual_stop_always_revokes_release_only(self):
        t,p,r=self.make();self.request(p,r)
        d=p.manual_stop()
        self.assertTrue(d.release_only);self.assertFalse(d.authorizes_input)
        self.assertIsNone(p.cleanup_owner(proof()));self.assertIsNone(p.claim_zero(proof()))
        self.assertFalse(p.normal_continue())
    def test_duplicate_nonce_no_second_or_renewed_request(self):
        t,p,r=self.make();self.request(p,r)
        deadline=p.deadline;t[0]=.1
        self.assertEqual(self.request(p,r,proof(.1)).state,"blocked")
        self.assertEqual(p.deadline,deadline)
    def test_owner_lost_at_request_releases_only(self):
        t,p,r=self.make()
        d=self.request(p,r,replace(proof(),no_manual_override=False))
        self.assertEqual(d.state,"revoked");self.assertTrue(d.release_only)
        self.assertIsNone(p.claim_zero(proof()))
    def test_exact_session_window_or_other_assist_lost_at_claim(self):
        for bad in (replace(proof(),scope=replace(scope,session_identity="new")),
                    replace(proof(),scope=replace(scope,jump=replace(scope.jump,hwnd=12))),
                    replace(proof(),other_assists=True),replace(proof(),foreground=False)):
            t,p,r=self.make();self.request(p,r)
            self.assertIsNone(p.claim_zero(bad));self.assertEqual(p.phase,"revoked")
    def test_stale_proof_at_boundary_denied(self):
        t,p,r=self.make();self.request(p,r);claim=p.claim_zero(proof())
        t[0]=.3
        self.assertFalse(p.dispatch_fake(claim,proof,lambda edge,revoked:edge()))
        self.assertEqual(p.phase,"revoked")
    def test_timeout_and_clock_regression(self):
        t,p,r=self.make();self.request(p,r)
        t[0]=.75;self.assertIsNone(p.claim_zero(proof(.75)));self.assertEqual(p.phase,"revoked")
        t,p,r=self.make();self.request(p,r);t[0]=-.1
        self.assertIsNone(p.claim_zero(proof()));self.assertEqual(p.phase,"revoked")
    def test_claim_and_sink_once(self):
        t,p,r=self.make();self.request(p,r);claim=p.claim_zero(proof())
        calls=[]
        def sink(edge,revoked):
            self.assertTrue(edge());self.assertFalse(edge());self.assertFalse(revoked.is_set())
            calls.append("fake zero");return True
        self.assertTrue(p.dispatch_fake(claim,proof,sink))
        self.assertIsNone(p.claim_zero(proof()))
        self.assertFalse(p.dispatch_fake(claim,proof,sink));self.assertEqual(calls,["fake zero"])
        self.assertEqual(p.phase,"consumed")
    def test_manual_revocation_before_edge(self):
        t,p,r=self.make();self.request(p,r);claim=p.claim_zero(proof())
        calls=[]
        def sink(edge,revoked):
            p.manual_stop()
            if edge() and not revoked.is_set():calls.append("bad fake zero")
            return False
        self.assertFalse(p.dispatch_fake(claim,proof,sink));self.assertEqual(calls,[])
    def test_manual_revocation_after_edge_before_delivery(self):
        t,p,r=self.make();self.request(p,r);claim=p.claim_zero(proof());calls=[]
        def sink(edge,revoked):
            self.assertTrue(edge());p.manual_stop()
            if not revoked.is_set():calls.append("bad fake zero")
            return False
        self.assertFalse(p.dispatch_fake(claim,proof,sink));self.assertEqual(calls,[])
    def test_uncertain_callback_consumed(self):
        t,p,r=self.make();self.request(p,r);claim=p.claim_zero(proof());calls=[]
        def sink(edge,revoked):
            if edge():calls.append("possibly delivered")
            raise RuntimeError()
        self.assertFalse(p.dispatch_fake(claim,proof,sink));self.assertEqual(p.phase,"consumed")
        self.assertFalse(p.dispatch_fake(claim,proof,sink));self.assertEqual(calls,["possibly delivered"])
    def test_concurrent_claim_and_dispatch_one_winner(self):
        t,p,r=self.make();self.request(p,r);claims=[]
        barrier=threading.Barrier(3)
        def race_claim():barrier.wait();claims.append(p.claim_zero(proof()))
        tasks=[threading.Thread(target=race_claim) for _ in range(2)]
        for task in tasks:task.start()
        barrier.wait()
        for task in tasks:task.join()
        nonempty=[c for c in claims if c is not None];self.assertEqual(len(nonempty),1)
        barrier=threading.Barrier(3);calls=[];results=[]
        def sink(edge,revoked):
            if edge() and not revoked.is_set():calls.append("fake zero");return True
            return False
        def race_dispatch():barrier.wait();results.append(p.dispatch_fake(nonempty[0],proof,sink))
        tasks=[threading.Thread(target=race_dispatch) for _ in range(2)]
        for task in tasks:task.start()
        barrier.wait()
        for task in tasks:task.join()
        self.assertEqual(results.count(True),1);self.assertEqual(calls,["fake zero"])
    def test_no_new_run_until_real_worker_idle_and_no_old_token(self):
        t,p,r=self.make();p.manual_stop()
        new_scope=replace(scope,jump=replace(scope.jump,run_id="e"*32),lease_epoch="f"*32)
        self.assertEqual(p.begin(new_scope,proof(s=new_scope)).state,"blocked")
        self.assertEqual(p.worker_idle(scope,worker_finished=True,tracked_keys_empty=False).state,"blocked")
        self.assertEqual(p.worker_idle(scope,worker_finished=True,tracked_keys_empty=True).state,"idle")
        self.assertEqual(p.begin(scope,proof()).state,"blocked")
        p.nonce_factory=lambda:"9"*32
        self.assertIsInstance(p.begin(new_scope,proof(s=new_scope)),Grant)
        self.assertEqual(self.request(p,r,proof(s=new_scope)).state,"blocked")
        self.assertTrue(p.normal_continue())
    def test_no_idle_while_callback_still_inflight(self):
        t,p,r=self.make();self.request(p,r);claim=p.claim_zero(proof())
        entered=threading.Event();resume=threading.Event()
        def sink(edge,revoked):
            entered.set();resume.wait(1);return edge()
        task=threading.Thread(target=lambda:p.dispatch_fake(claim,proof,sink))
        task.start()
        self.assertTrue(entered.wait(1));p.manual_stop()
        self.assertEqual(p.worker_idle(scope,worker_finished=True,tracked_keys_empty=True).state,"blocked")
        resume.set();task.join(1);self.assertFalse(task.is_alive())
        self.assertEqual(p.worker_idle(scope,worker_finished=True,tracked_keys_empty=True).state,"idle")
    def test_edge_cannot_be_claimed_outside_dispatch(self):
        t,p,r=self.make();self.request(p,r);claim=p.claim_zero(proof())
        self.assertFalse(p.authorize_edge(claim,proof()))
        self.assertTrue(p.dispatch_fake(claim,proof,lambda edge,revoked:edge()))
    def test_existing_cleanup_pure_adapter(self):
        t,p,r=self.make();self.request(p,r)
        o=Observation(A,B,R,FlagsInMainShip|FlagsFsdCharging,0,0,True,.01,60,64,True,True)
        f=Fresh(o,6,11,22,.1,.1,0.,Batch((),baseline),True,True)
        calls=[]
        def sink(edge,revoked):
            if edge() and not revoked.is_set():calls.append("fake zero");return True
            return False
        cleanup=make_offline_cleanup(p,scope,proof,lambda:f,sink,lambda:t[0])
        self.assertTrue(cleanup());self.assertFalse(cleanup());self.assertEqual(calls,["fake zero"])

if __name__=="__main__":unittest.main()
