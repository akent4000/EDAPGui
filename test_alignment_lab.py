import unittest
from alignment_lab import AlignmentLab, Marker

class TestLab(unittest.TestCase):
    def test_pulse_is_bounded(self):
        d=AlignmentLab().step(Marker(141,-100,.9,True))
        self.assertEqual(d.status,'pulse'); self.assertLessEqual(d.duration,.18)
    def test_behind_compass_not_false_target(self):
        d=AlignmentLab().step(Marker(141,-100,.9,True),Marker(-1,1,.95))
        self.assertEqual(d.source,'compass'); self.assertEqual(d.sign,1)
    def test_disagree_pauses_and_aborts(self):
        a=AlignmentLab(); nav=Marker(5,8,.95); target=Marker(-38,-26,.9)
        self.assertEqual([a.step(nav,target).status for _ in range(3)],['hold','hold','abort'])
    def test_far_disagreement_uses_compass(self):
        d=AlignmentLab().step(Marker(-24,7.8,.62),Marker(16.74,-.33,.92))
        self.assertEqual(d.status,'pulse');self.assertEqual(d.source,'compass');self.assertEqual(d.axis,'pitch');self.assertEqual(d.sign,-1)
    def test_stale_data(self):
        self.assertEqual(AlignmentLab().step(Marker(20,-10,.9),age=.3).status,'hold')
    def test_missing_data(self):
        a=AlignmentLab(); self.assertEqual([a.step(None).status for _ in range(3)],['hold','hold','abort'])
    def test_short_recognition_loss_recovers(self):
        a=AlignmentLab(max_bad_frames=12)
        for _ in range(8):self.assertEqual(a.step(None).status,'hold')
        self.assertEqual(a.step(Marker(25,10,.9)).status,'pulse')
        self.assertEqual(a.bad,0)
    def test_context_loss_aborts(self):
        self.assertEqual(AlignmentLab().step(Marker(10,10,.9),confirmed_context=False).status,'abort')
    def test_three_stable_readings(self):
        a=AlignmentLab(); m=Marker(2,-2,.9)
        self.assertEqual([a.step(m,m).status for _ in range(4)],['settle','settle','aligned','stopped'])
    def test_adaptive_minimum_and_stall(self):
        a=AlignmentLab(); n=Marker(-4.2,3.8,.72); t=Marker(-3.2,3.6,.9)
        pulses=[a.step(n,t).duration for _ in range(10)]
        self.assertGreaterEqual(pulses[0],.12); self.assertGreater(pulses[-1],pulses[0]); self.assertLessEqual(max(pulses),.24)
        self.assertEqual([a.step(n,t).status for _ in range(3)][-1],'abort')
    def test_weak_compass_only_accepted_by_agreeing_strong_target(self):
        n=Marker(-4.38,3.32,.511);t=Marker(-3.27,3.45,.881)
        self.assertEqual(AlignmentLab().step(n,t).status,'pulse')
        self.assertEqual(AlignmentLab().step(n,Marker(30,20,.95)).status,'hold')
    def test_synthetic_response_range(self):
        for rate in (12,20,24,32,40):
            a=AlignmentLab(); angles={'pitch':141.,'yaw':-109.}; elapsed=0
            for i in range(400):
                nav=Marker(angles['pitch'],angles['yaw'],.95,max(abs(n) for n in angles.values())>90)
                d=a.step(nav,nav if not nav.behind else None)
                elapsed+=.10
                if d.status=='pulse':
                    # Toy response: rate differs from estimates, extra 5% coast.
                    angles[d.axis]-=d.sign*rate*d.duration*1.05; elapsed+=d.duration
                elif d.status=='aligned': break
                else: self.assertEqual(d.status,'settle')
            self.assertEqual(d.status,'aligned'); self.assertLessEqual(max(abs(v) for v in angles.values()),3)
            print(f'simulated {rate} deg/s: {i+1} ticks, {elapsed:.1f} s',flush=True)

if __name__=='__main__': unittest.main()
