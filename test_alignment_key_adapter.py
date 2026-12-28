import unittest
from alignment_key_adapter import apply_pulses
from alignment_lab_candidate import Pulse

class Clock:
    def __init__(self):self.t=0
    def now(self):return self.t
    def sleep(self,d):self.t+=d

class Keys:
    activate_window=False
    def __init__(self,c):
        self.clock=c;self.events=[];self.keys={'PitchUpButton':{'key':1,'mods':[]},'YawRightButton':{'key':2,'mods':[]}}
    def send(self,name,state,repeat_delay):self.events.append((self.clock.t,name,state));self.clock.sleep(repeat_delay)

class AdapterTest(unittest.TestCase):
    def test_overlap_independent_deadlines(self):
        c=Clock();k=Keys(c);self.assertTrue(apply_pulses(k,[Pulse('pitch',1,.18),Pulse('yaw',1,.12)],lambda:True,c.now,c.sleep))
        self.assertEqual([(n,s) for _,n,s in k.events],[('PitchUpButton',1),('YawRightButton',1),('YawRightButton',0),('PitchUpButton',0)])
        self.assertLess(k.events[1][0],k.events[2][0]);self.assertLess(k.events[2][0],k.events[3][0]); self.assertLessEqual(k.events[3][0],.195)
    def test_focus_loss_releases_both(self):
        c=Clock();k=Keys(c);self.assertFalse(apply_pulses(k,[Pulse('pitch',1,.18),Pulse('yaw',1,.18)],lambda:c.t<.06,c.now,c.sleep));self.assertEqual({n for _,n,s in k.events if s==0},{'PitchUpButton','YawRightButton'})
    def test_bad_binding_prevents_all_press(self):
        c=Clock();k=Keys(c);k.keys['YawRightButton']['key']=1;self.assertFalse(apply_pulses(k,[Pulse('pitch',1,.18),Pulse('yaw',1,.18)],lambda:True,c.now,c.sleep));self.assertFalse(k.events)
    def test_exception_releases_attempted_keys(self):
        c=Clock();k=Keys(c);original=k.send
        def fail(name,state,repeat_delay):
            original(name,state,repeat_delay)
            if name=='YawRightButton' and state==1:raise RuntimeError('mock error')
        k.send=fail
        with self.assertRaises(RuntimeError):apply_pulses(k,[Pulse('pitch',1,.18),Pulse('yaw',1,.18)],lambda:True,c.now,c.sleep)
        self.assertEqual({n for _,n,s in k.events if s==0},{'PitchUpButton','YawRightButton'})

if __name__=='__main__':unittest.main()
