import unittest,time
from alignment_hold_adapter import KeyLeases, LeaseWatchdog
from alignment_lab_candidate import Pulse

class MockKeys:
    activate_window=False
    def __init__(self):self.events=[];self.keys={n:{'mods':[],'key':k} for k,n in enumerate(['PitchUpButton','PitchDownButton','YawRightButton','YawLeftButton'])}
    def send(self,name,state,repeat_delay):self.events.append((name,state))
class LeaseTest(unittest.TestCase):
    def make(self):
        now=[0.];allowed=[True];k=MockKeys();c=KeyLeases(k,lambda:allowed[0],lambda:now[0]);return c,k,now,allowed
    def test_same_direction_renews_no_extra_keydown(self):
        c,k,t,_=self.make();pulse=Pulse('pitch',1,.30);self.assertTrue(c.update([pulse]));t[0]=.2;self.assertTrue(c.update([pulse])); t[0]=.31;c.expire();self.assertEqual(k.events,[('PitchUpButton',1)]);t[0]=.51;c.expire();self.assertEqual(k.events[-1],('PitchUpButton',0))
    def test_reverse_releases_before_press(self):
        c,k,t,_=self.make();c.update([Pulse('yaw',1,.3)]);t[0]=.10;c.update([Pulse('yaw',-1,.3)]);self.assertEqual(k.events,[('YawRightButton',1),('YawRightButton',0),('YawLeftButton',1)])
    def test_invalid_frame_release_all_and_continue(self):
        c,k,t,_=self.make();c.update([Pulse('yaw',1,.3),Pulse('pitch',1,.3)]);c.update([]);self.assertEqual(set(k.events[-2:]),{('YawRightButton',0),('PitchUpButton',0)});self.assertTrue(c.update([Pulse('yaw',1,.3)]))
    def test_focus_loss_releases_and_refuses_new_input(self):
        c,k,t,a=self.make();c.update([Pulse('yaw',1,.3)]);a[0]=False;self.assertFalse(c.expire());a[0]=True;self.assertFalse(c.update([Pulse('yaw',1,.3)]));self.assertEqual(k.events,[('YawRightButton',1),('YawRightButton',0)])
    def test_lease_limit(self):
        c,k,t,a=self.make();self.assertFalse(c.update([Pulse('yaw',1,1.0)]));self.assertEqual(k.events,[])
    def test_close_releases_both(self):
        c,k,t,a=self.make();c.update([Pulse('yaw',1,.3),Pulse('pitch',1,.3)]);c.close();self.assertEqual(set(k.events[-2:]),{('YawRightButton',0),('PitchUpButton',0)})
    def test_real_watchdog_releases_while_main_stalled(self):
        k=MockKeys();c=KeyLeases(k,lambda:True)
        with LeaseWatchdog(c):
            self.assertTrue(c.update([Pulse('yaw',1,.08)]))
            time.sleep(.16)
            self.assertEqual(k.events,[('YawRightButton',1),('YawRightButton',0)])
    def test_independent_expiration(self):
        c,k,t,a=self.make();c.update([Pulse('yaw',1,.30),Pulse('pitch',1,.12)]);t[0]=.13;c.expire();self.assertEqual(k.events[-1],('PitchUpButton',0));self.assertIn('YawRightButton',c.held);t[0]=.31;c.expire();self.assertEqual(k.events[-1],('YawRightButton',0))
if __name__=='__main__':unittest.main()
