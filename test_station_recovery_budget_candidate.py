import unittest
from dataclasses import replace
from hashlib import sha256
from station_recovery_budget_candidate import RecoveryBudget
from station_reentry_recommendation import Flags2SupercruiseAssistActive
from test_station_reentry_recommendation import ID, STOP, A, B

class RecoveryBudgetTests(unittest.TestCase):
    def make(self, authorized=True):
        return RecoveryBudget(initial_run_id=STOP.run_id, identity=ID, automation_authorized=authorized)
    def check(self, budget, stop=STOP, obs=(A,B), now=102.21, run="run2"):
        r=budget.consider(stop,obs,now_mono=now,next_run_id=run)
        self.assertFalse(r.authorizes_input)
        return r
    def shifted(self, run, shift):
        stop=replace(STOP,run_id=run,idle_mono=STOP.idle_mono+shift,idle_wall=STOP.idle_wall+shift,
                     prior_status_mtime_ns=STOP.prior_status_mtime_ns+int(shift*1e9))
        def move(v):
            return replace(v,status_sha=sha256((v.status_sha+str(shift)).encode()).hexdigest(),
                           frame_sha=sha256((v.frame_sha+str(shift)).encode()).hexdigest(),status_mtime_ns=v.status_mtime_ns+int(shift*1e9),status_event_wall=v.status_event_wall+shift,
                           status_read_mono=v.status_read_mono+shift,frame_capture_mono=v.frame_capture_mono+shift,
                           observed_mono=v.observed_mono+shift,observed_wall=v.observed_wall+shift)
        return stop,(move(A),move(B))
    def test_candidate_exact_fresh_generation(self):
        r=self.check(self.make())
        self.assertEqual((r.state,r.attempt,r.next_run_id),("new_preflight_candidate",1,"run2"))
        self.assertGreater(r.expires_mono,102.21)
        self.assertLessEqual(r.expires_mono,102.31)
    def test_hard_stop_no_retry(self):
        b=self.make()
        self.assertEqual(self.check(b,replace(STOP,reason="wrong target")).state,"terminal_hold")
        self.assertEqual(self.check(b).state,"terminal_hold")
    def test_unverified_release_fails(self):
        self.assertEqual(self.check(self.make(),replace(STOP,watchdog_joined=False)).state,"terminal_hold")
    def test_native_sca_observation_only(self):
        obs=(replace(A,flags2=Flags2SupercruiseAssistActive),replace(B,flags2=Flags2SupercruiseAssistActive))
        self.assertEqual(self.check(self.make(),obs=obs).state,"observe_native_sca_only")
    def test_incomplete_evidence_only_observe(self):
        b=self.make()
        self.assertEqual(self.check(b,obs=()).state,"observe_only")
        self.assertEqual(self.check(b).state,"new_preflight_candidate")
    def test_requires_fresh_hud(self):
        self.assertEqual(self.check(self.make(),obs=(A,replace(B,frame_sha=A.frame_sha))).state,"observe_only")
    def test_wrong_window_no_retry(self):
        self.assertEqual(self.check(self.make(),obs=(A,replace(B,identity=replace(ID,hwnd=5)))).state,"terminal_hold")
    def test_expired_post_idle_no_retry(self):
        self.assertEqual(self.check(self.make(),now=107).state,"terminal_hold")
    def test_no_scope_no_retry(self):
        self.assertEqual(self.check(self.make(False)).state,"terminal_hold")
    def test_old_run_cannot_replay(self):
        b=self.make()
        self.assertEqual(self.check(b).state,"new_preflight_candidate")
        self.assertEqual(self.check(b).state,"terminal_hold")
    def test_limited_new_runs(self):
        b=self.make()
        self.assertEqual(self.check(b).state,"new_preflight_candidate")
        s,o=self.shifted("run2",5)
        self.assertEqual(self.check(b,s,o,107.21,"run3").attempt,2)
        s,o=self.shifted("run3",10)
        self.assertEqual(self.check(b,s,o,112.21,"run4").reason,"recovery_attempt_budget_exhausted")
    def test_receipt_mutation(self):
        b=self.make()
        self.assertEqual(self.check(b,obs=()).state,"observe_only")
        self.assertEqual(self.check(b,replace(STOP,idle_mono=100.1)).reason,"stop_receipt_changed")
    def test_cross_attempt_evidence_replay(self):
        b=self.make()
        self.assertEqual(self.check(b).state,"new_preflight_candidate")
        s,o=self.shifted("run2",5)
        o=(replace(o[0],status_sha=A.status_sha),o[1])
        self.assertEqual(self.check(b,s,o,107.21,"run3").reason,"cross_attempt_evidence_replay")
    def test_clock_regression(self):
        b=self.make()
        self.assertEqual(self.check(b,obs=()).state,"observe_only")
        self.assertEqual(self.check(b,now=102.20).reason,"invalid_or_regressing_clock")
    def test_reused_run_id(self):
        self.assertEqual(self.check(self.make(),run=STOP.run_id).state,"terminal_hold")
if __name__=="__main__":
    unittest.main()
