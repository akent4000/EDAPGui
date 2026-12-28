import unittest
from alignment_lab_candidate import AlignmentLab, Marker

class CandidateTests(unittest.TestCase):
    def test_dual_axis_independent_release(self):
        d=AlignmentLab().step(Marker(19,-4,.9))
        self.assertEqual(d.status,'pulse')
        self.assertEqual([(p.axis,p.sign) for p in d.pulses],[('pitch',1),('yaw',-1)])
        self.assertEqual(d.release_schedule,((.12,'yaw'),(.18,'pitch')))
    def test_equal_deadline(self):
        d=AlignmentLab().step(Marker(19,19,.9))
        self.assertEqual(d.release_schedule,((.18,'pitch'),(.18,'yaw')))
    def test_axis_deadband(self):
        d=AlignmentLab().step(Marker(2,-4,.9))
        self.assertEqual(tuple(p.axis for p in d.pulses),('yaw',))
    def test_behind_single_axis(self):
        d=AlignmentLab().step(Marker(141,-100,.9,True),Marker(0,0,.9))
        self.assertEqual(d.source,'compass')
        self.assertEqual(len(d.pulses),1)
    def test_stalls_persist_across_dropout(self):
        a=AlignmentLab(); m=Marker(4,-4,.9)
        d=a.step(m);self.assertEqual(d.pulses[0].duration,.12)
        self.assertEqual(a.step(None).status,'hold')
        a.step(m);self.assertEqual(a.step(None).pulses,())
        d=a.step(m);self.assertEqual([p.duration for p in d.pulses],[.15,.15])
    def test_per_axis_independent_progress(self):
        a=AlignmentLab()
        for i in range(3): d=a.step(Marker(10-i*.3,4,.9))
        self.assertEqual(d.pulses[0].duration,.18)
        self.assertEqual(d.pulses[1].duration,.15)
        for _ in range(10): d=a.step(Marker(8,4,.9))
        self.assertEqual(d.status,'abort');self.assertEqual(d.source,'no_progress');self.assertFalse(d.pulses)
    def test_slow_cumulative_progress(self):
        a=AlignmentLab()
        for i in range(16): self.assertEqual(a.step(Marker(1,8-i*.11,.9)).status,'pulse')
    def test_sign_reset(self):
        a=AlignmentLab();m=Marker(4,0,.9)
        for i in range(7): d=a.step(m)
        self.assertGreater(d.pulses[0].duration,.12)
        self.assertEqual(a.step(Marker(-4,0,.9)).pulses[0].duration,.12)
    def test_weak_pair(self):
        a=AlignmentLab();self.assertEqual(a.step(Marker(-4.38,3.32,.511),Marker(-3.27,3.45,.881)).status,'pulse')
    def test_unconfirmed_alignment(self):
        self.assertEqual(AlignmentLab().step(Marker(9,9,.9),Marker(1,1,.9),require_target=True).status,'hold')
    def test_aligned_only_after_three_frames(self):
        a=AlignmentLab();n=Marker(4,3,.9);t=Marker(2,2,.9)
        self.assertEqual([a.step(n,t,require_target=True).status for _ in range(3)],['settle','settle','aligned'])
    def test_context_aborts_no_pulse(self):
        d=AlignmentLab().step(Marker(10,10,.9),confirmed_context=False)
        self.assertEqual(d.status,'abort');self.assertFalse(d.pulses)
    def test_stale_data(self):
        self.assertEqual(AlignmentLab().step(Marker(10,10,.9),age=.3).status,'hold')
    def test_game_only_toy_response(self):
        for rate in (12,20,24,32,40):
            a=AlignmentLab();v={'pitch':141.,'yaw':-109.}
            for i in range(400):
                n=Marker(v['pitch'],v['yaw'],.95,max(abs(n) for n in v.values())>90)
                d=a.step(n,n if not n.behind else None)
                if d.status=='pulse':
                    for p in d.pulses: v[p.axis]-=p.sign*rate*p.duration*1.05
                elif d.status=='aligned': break
                else: self.assertEqual(d.status,'settle')
            self.assertEqual(d.status,'aligned'); self.assertLessEqual(max(abs(x) for x in v.values()),3)

if __name__=='__main__':unittest.main()
