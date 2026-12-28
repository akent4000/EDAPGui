import unittest
from hud_missing_compass_capture_candidate import next_capture
from smooth_alignment_candidate import SmoothAlignmentLab

class CaptureTests(unittest.TestCase):
 def test_missing_narrow_never_target_hold(self):
    p=next_capture(None,target_captured=False,far=False);self.assertFalse(p.next_target_region);self.assertFalse(p.hold_for_target);self.assertTrue(p.use_existing_planner_step);self.assertFalse(p.authorizes_input)
 def test_missing_paired_next_narrow(self):self.assertFalse(next_capture(None,target_captured=True,far=False).next_target_region)
 def test_real_weak_observation_unchanged(self):
    p=next_capture({'confidence':.51,'z':1,'pit':3,'yaw':2},target_captured=False,far=False);self.assertTrue(p.next_target_region);self.assertTrue(p.hold_for_target);self.assertFalse(p.use_existing_planner_step)
 def test_recovered_compass_requires_new_pair(self):
    m=next_capture(None,target_captured=False,far=False);self.assertFalse(m.next_target_region)
    recovered=next_capture({'confidence':.8,'z':1,'pit':2,'yaw':3},target_captured=False,far=False);self.assertTrue(recovered.next_target_region);self.assertTrue(recovered.hold_for_target)
 def test_valid_same_frame_target_unchanged(self):
    p=next_capture({'confidence':.8,'z':1},target_captured=True,far=False);self.assertTrue(p.next_target_region);self.assertTrue(p.use_existing_planner_step)
 def test_valid_far_unchanged(self):
    p=next_capture({'confidence':.8,'z':-1},target_captured=False,far=True);self.assertFalse(p.next_target_region);self.assertTrue(p.use_existing_planner_step)
 def test_stale_misses_keep_bad_count_and_abort(self):
    planner=SmoothAlignmentLab(max_bad_frames=12)
    for i in range(12):
        p=next_capture(None,target_captured=False,far=False);self.assertTrue(p.use_existing_planner_step)
        d=planner.step(None,None,age=.296,observed_at=1+i*.4,confirmed_context=True,require_target=True)
        self.assertEqual(len(d.pulses),0)
    self.assertEqual(d.status,'abort');self.assertEqual(d.source,'stale_compass_frame')
 def test_fresh_misses_keep_bad_count_and_abort(self):
    planner=SmoothAlignmentLab(max_bad_frames=12)
    for i in range(12):
        p=next_capture(None,target_captured=False,far=False);self.assertTrue(p.use_existing_planner_step)
        d=planner.step(None,None,age=.10,observed_at=1+i*.4,confirmed_context=True,require_target=True)
        self.assertEqual(len(d.pulses),0)
    self.assertEqual(d.status,'abort');self.assertEqual(d.source,'missing_or_weak_compass')
if __name__=='__main__':unittest.main()
