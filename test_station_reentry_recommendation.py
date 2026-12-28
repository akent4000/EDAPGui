import unittest
from dataclasses import replace
from station_reentry_recommendation import *
# Saved logs only establish transient stop/probe classification, never fresh
# post-release snapshot/frame hashes or actual released-key proof from this test.
ACTUAL=(('04:25:44.649','04:25:48.674','04:25:48.736','Status.json changed while reading',4.025),('04:26:30.348','04:26:34.349','04:26:34.412','Status.json incomplete during recent write',4.001))
ID=Identity(123,13,'Havilland\u2019s Inheritance','a'*64,6,123456,'b'*64)
STOP=Stop('test-run',ID,'Status.json changed while reading','align',EXPIRED_REASON,4.025,100.,1000.,'c'*64,999_000_000_000,'d'*64,True,True,True,True)
FLAGS=FlagsInMainShip|FlagsSupercruise
A=Observation(ID,True,True,FLAGS,0,0,'e'*64,1001_100_000_000,1001.,101.1,'f'*64,101.15,101.2,1001.2,True,30.,'WARN_CENTER',.8,True)
B=Observation(ID,True,True,FLAGS,0,0,'0'*64,1002_100_000_000,1002.,102.1,'1'*64,102.15,102.2,1002.2,True,30.,'WARN_CENTER',.8,True)
class RecommendationTests(unittest.TestCase):
 def run_review(self,stop=STOP,obs=(A,B),now=102.21):
  r=review(stop,obs,now_mono=now);self.assertFalse(r.auto_retry);self.assertFalse(r.authorizes_input);return r
 def test_actual_log_sequences_no_new_proof(self):
  for release,probe,idle,reason,elapsed in ACTUAL:
   # The saved log does not include generation/frame identities, complete key
   # release/watchdog proof, or new frozen exact snapshots. Never fabricate.
   s=replace(STOP,run_id=idle,reason=reason,probe_elapsed=elapsed,keys_released=False,watchdog_joined=False,prior_status_sha='',prior_frame_sha='')
   self.assertEqual(self.run_review(s,()).state,'hold_unknown_transition')
 def test_valid_new_evidence_recommendation_only(self):self.assertEqual(self.run_review().state,'review_new_alignment_attempt')
 def test_no_post_stop_data(self):self.assertEqual(self.run_review(obs=()).state,'need_post_stop_evidence')
 def test_missing_lease_proof(self):self.assertEqual(self.run_review(replace(STOP,watchdog_joined=False)).state,'hold_unknown_transition')
 def test_hard_stop_never_recommends(self):self.assertEqual(self.run_review(replace(STOP,reason='selected local station changed')).state,'hold_hard_stop')
 def test_clock_skew_not_torn_retry(self):self.assertEqual(self.run_review(replace(STOP,reason='local station Status time ahead: event-wall=+1.6s, mtime-wall=-0.1s')).state,'hold_hard_stop')
 def test_probe_not_completed(self):self.assertEqual(self.run_review(replace(STOP,probe_elapsed=.02)).state,'hold_unknown_transition')
 def test_same_status_hash(self):self.assertEqual(self.run_review(obs=(A,replace(B,status_sha=A.status_sha))).state,'need_post_stop_evidence')
 def test_same_frame_hash(self):self.assertEqual(self.run_review(obs=(A,replace(B,frame_sha=A.frame_sha))).state,'need_post_stop_evidence')
 def test_old_event_or_mtime(self):
  for newer in (replace(B,status_event_wall=1001.),replace(B,status_mtime_ns=A.status_mtime_ns)):
   self.assertEqual(self.run_review(obs=(A,newer)).state,'need_post_stop_evidence')
 def test_pre_idle_frame(self):self.assertEqual(self.run_review(obs=(replace(A,frame_capture_mono=99.99),B)).state,'need_post_stop_evidence')
 def test_stale_frame(self):self.assertEqual(self.run_review(obs=(A,replace(B,frame_capture_mono=101.8))).state,'need_post_stop_evidence')
 def test_stale_decision(self):self.assertEqual(self.run_review(now=102.5).state,'need_post_stop_evidence')
 def test_still_decelerating_not_settled(self):self.assertEqual(self.run_review(obs=(A,replace(B,speed_km_s=186))).state,'hold_unknown_transition')
 def test_latest_frame_age_not_processing_age(self):self.assertEqual(self.run_review(now=102.42).state,'need_post_stop_evidence')
 def test_wrong_identity(self):self.assertEqual(self.run_review(obs=(A,replace(B,identity=replace(ID,body=14)))).state,'hold_hard_stop')
 def test_orbit_hard_stop(self):self.assertEqual(self.run_review(obs=(A,replace(B,flags=FLAGS|FlagsHasLatLong))).state,'hold_hard_stop')
 def test_focus_loss(self):self.assertEqual(self.run_review(obs=(A,replace(B,foreground=False))).state,'hold_hard_stop')
 def test_occluded_stops(self):self.assertEqual(self.run_review(obs=(A,replace(B,hud_warning='WARN_OCCLUDED'))).state,'hold_hard_stop')
 def test_unknown_warning_stops(self):self.assertEqual(self.run_review(obs=(A,replace(B,hud_warning='UNKNOWN'))).state,'need_post_stop_evidence')
 def test_native_sca_observation_only(self):
  f=Flags2SupercruiseAssistActive
  self.assertEqual(self.run_review(obs=(replace(A,flags2=f,hud_warning='UNKNOWN'),replace(B,flags2=f,hud_warning='UNKNOWN'))).state,'observe_native_sca_only')
  self.assertEqual(self.run_review(obs=(A,replace(B,flags2=f))).state,'hold_unknown_transition')
 def test_independent_proof_required(self):self.assertEqual(self.run_review(obs=(A,replace(B,proof_verified=False))).state,'hold_hard_stop')
if __name__=='__main__':unittest.main()
