import unittest
from dataclasses import replace
from bounded_game_motion import GameObservation,run_bounded_motion
from EDAP_data import FlagsInMainShip,FlagsSupercruise,Flags2SupercruiseAssistActive,FlagsIsInDanger

class TestBoundedGameMotion(unittest.TestCase):
    def setup(self):
        self.t=0.;self.calls=[];self.alerts=[];self.active=True
        self.obs=GameObservation(0,True,'EliteDangerous64/game', (1,21,'Station'), FlagsInMainShip|FlagsSupercruise,0,0)
    def helper(self,poll=None,proof=True,seconds=.2):
        return run_bounded_motion(self.obs,mode='sc',seconds=seconds,clear_proof=proof,
            poll=poll or (lambda:replace(self.obs,observed_at=self.t)),active=lambda:self.active,
            throttle_half=lambda:self.calls.append('half'),throttle_zero=lambda:self.calls.append('zero'),
            monotonic=lambda:self.t,sleep=lambda d:setattr(self,'t',self.t+d),alert=self.alerts.append)
    def setUp(self):self.setup()
    def test_normal_completion(self):
        r=self.helper();self.assertEqual(self.calls,['half','zero']);self.assertTrue(r.zero_issued);self.assertTrue(r.requires_speed_verification)
    def test_torn_snapshot_still_stops(self):
        count=0
        def p():
            nonlocal count
            count+=1
            if count<=2:raise ValueError('empty JSON')
            return replace(self.obs,observed_at=self.t)
        r=self.helper(p);self.assertEqual(self.calls,['half','zero']);self.assertIn('interrupted',r.reason)
    def test_focus_loss_no_input_in_other_app(self):
        def p():self.active=False;return replace(self.obs,foreground=False)
        r=self.helper(p);self.assertEqual(self.calls,['half']);self.assertTrue(r.needs_manual_attention);self.assertEqual(len(self.alerts),1)
    def test_handoff_no_zero(self):
        r=self.helper(lambda:replace(self.obs,flags2=Flags2SupercruiseAssistActive));self.assertTrue(r.native_handoff);self.assertEqual(self.calls,['half'])
    def test_danger_zero_only(self):
        r=self.helper(lambda:replace(self.obs,flags=self.obs.flags|FlagsIsInDanger));self.assertEqual(self.calls,['half','zero']);self.assertFalse(r.native_handoff)
    def test_wrong_target_never_zero(self):
        r=self.helper(lambda:replace(self.obs,target=(2,21,'Other')));self.assertTrue(r.needs_manual_attention);self.assertEqual(self.calls,['half'])
    def test_unclear_preflight(self):
        r=self.helper(proof=False);self.assertFalse(r.movement_issued);self.assertFalse(self.calls)
    def test_permanent_torn_status(self):
        def p():raise ValueError('empty')
        r=self.helper(p);self.assertEqual(self.calls,['half']);self.assertTrue(r.needs_manual_attention);self.assertLessEqual(self.t,.35)
    def test_duration_bounded(self):
        with self.assertRaises(ValueError):self.helper(seconds=8)

if __name__=='__main__':unittest.main()
