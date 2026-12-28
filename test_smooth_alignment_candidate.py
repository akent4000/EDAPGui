import unittest
from alignment_lab_candidate import Marker
from smooth_alignment_candidate import SmoothAlignmentLab

class SmoothTests(unittest.TestCase):
    def test_precision_one_degree(self):
        a=SmoothAlignmentLab(enter=1.0,exit=.65); n=Marker(2.0,1.8,.9)
        self.assertEqual(a.step(n,n).status,'pulse')
        n=Marker(.8,-.4,.95)
        states=[a.step(n,n).status for _ in range(7)]
        self.assertIn('aligned',states);self.assertEqual(states[0],'settle')
    def test_far_renewal_spans_inference(self):
        a=SmoothAlignmentLab(); first=a.step(Marker(25,-25,.95),age=.13,observed_at=0)
        second=a.step(Marker(21,-22,.95),age=.13,observed_at=.15)
        self.assertEqual(first.status,'pulse');self.assertEqual(second.status,'pulse')
        self.assertEqual([(x.axis,x.sign) for x in first.pulses],[(x.axis,x.sign) for x in second.pulses])
        self.assertTrue(all(x.duration>.15 for x in first.pulses))
        self.assertTrue(all(x.duration<=.35 for x in second.pulses))
    def test_diminishing_lease(self):
        far=SmoothAlignmentLab().step(Marker(20,0,.95),age=.1)
        near=SmoothAlignmentLab().step(Marker(4,0,.95),age=.1)
        self.assertLess(near.pulses[0].duration,far.pulses[0].duration)
    def test_reversal_has_release_frame(self):
        a=SmoothAlignmentLab();a.step(Marker(8,0,.95))
        d=a.step(Marker(-8,0,.95));self.assertEqual(d.status,'settle'); self.assertFalse(d.pulses)
        responses=[a.step(Marker(-8,0,.95)) for _ in range(5)]
        self.assertEqual(next(d.pulses[0].sign for d in responses if d.pulses),-1)
    def test_hysteresis_keeps_small_axis_when_other_far(self):
        a=SmoothAlignmentLab();a.step(Marker(6,20,.95))
        self.assertEqual(len(a.step(Marker(2.7,18,.95)).pulses),1)
        self.assertEqual(len(a.step(Marker(2.1,17,.95)).pulses),1)
        self.assertEqual(len(a.step(Marker(2.7,16,.95)).pulses),1)
    def test_stale_focus_weak_and_disagreement_release(self):
        for n,t,kwargs in [(None,None,{}),(Marker(25,1,.9),None,{'age':.4}), (Marker(25,1,.9),None,{'confirmed_context':False}),(Marker(5,5,.9),Marker(-30,-30,.95),{})]:
            a=SmoothAlignmentLab();a.step(Marker(15,15,.9));d=a.step(n,t,**kwargs)
            self.assertIn(d.status,('hold','abort'));self.assertFalse(d.pulses);self.assertFalse(a.active)
    def test_three_stable_readings_release(self):
        a=SmoothAlignmentLab();a.step(Marker(15,15,.9));m=Marker(1,1,.9)
        states=[]
        for _ in range(8):
            d=a.step(m,m);states.append(d.status);self.assertFalse(d.pulses)
        self.assertIn('aligned',states);self.assertEqual(states[0],'settle')
    def test_near_target_requires_agreement(self):
        d=SmoothAlignmentLab().step(Marker(10,9,.9),Marker(1,1,.9));self.assertEqual(d.status,'hold')
    def test_behind_axis_hysteresis(self):
        a=SmoothAlignmentLab();d=a.step(Marker(145,-140,.9,True));self.assertEqual(d.pulses[0].axis,'pitch')
        d=a.step(Marker(136,-146,.9,True));self.assertEqual(d.pulses[0].axis,'pitch')
        d=a.step(Marker(100,-146,.9,True)); self.assertEqual(d.pulses[0].axis,'yaw')
    def test_behind_progress_uses_total_angle_not_one_component(self):
        a=SmoothAlignmentLab(enter=1.0,exit=.65,prior_rates={'pitch':12.,'yaw':6.})
        for i in range(20):
            # Reproduces live condition: yaw component increases but the total decreases.
            m=Marker(94-i*1.1,106+i*.30,.9,True)
            d=a.step(m,age=.11,observed_at=i*.15)
            self.assertNotEqual(d.status,'abort')
        self.assertEqual(a.rate_count['yaw'],0)
        self.assertEqual(a.rate_count['pitch'],0)
    def test_behind_stationary_still_aborts(self):
        a=SmoothAlignmentLab();m=Marker(91.82,108.4,.95,True)
        for i in range(30):
            d=a.step(m,age=.11,observed_at=i*.15)
            if d.status=='abort':break
        self.assertEqual(d.status,'abort');self.assertEqual(d.source,'no_progress')
    def test_stalls_survive_hold_and_abort(self):
        a=SmoothAlignmentLab();m=Marker(4,-4,.9)
        pulses=0
        for i in range(100):
            d=a.step(m)
            if d.status=='abort':break
            if d.pulses:pulses+=1;a.step(None)
        self.assertEqual(pulses,12);self.assertEqual(d.status,'abort');self.assertEqual(d.source,'no_progress');self.assertFalse(d.pulses)
    def test_slow_progress_does_not_abort(self):
        a=SmoothAlignmentLab()
        for i in range(25):self.assertIn(a.step(Marker(10-i*.1,0,.9)).status,('pulse','settle'))
    def test_closing_velocity_projects_braking(self):
        a=SmoothAlignmentLab(); a.step(Marker(8,0,.9),age=.15,observed_at=0)
        d=a.step(Marker(3.5,0,.9),age=.15,observed_at=.15)
        self.assertEqual(d.status,'settle');self.assertFalse(d.pulses)
    def test_bounded_age_and_nonmonotonic(self):
        a=SmoothAlignmentLab();d=a.step(Marker(50,0,.9),age=.25,observed_at=1)
        self.assertLessEqual(d.pulses[0].duration+.25,.50)
        self.assertEqual(a.step(Marker(49,0,.9),age=.1,observed_at=1).status,'hold')
    def test_recovery_after_missing_frame(self):
        a=SmoothAlignmentLab();a.step(Marker(15,0,.9),observed_at=0)
        self.assertEqual(a.step(None,observed_at=.15).status,'hold')
        d=a.step(Marker(14,0,.9),observed_at=.3);self.assertEqual(d.status,'pulse');self.assertEqual(a.bad,0)

    def test_duplicate_frame_cannot_count_as_stable(self):
        a=SmoothAlignmentLab(); m=Marker(1,1,.95)
        self.assertEqual(a.step(m,m,observed_at=1).status,'settle')
        self.assertEqual(a.step(m,m,observed_at=1).status,'hold')
        self.assertEqual(a.step(m,m,observed_at=1.1).status,'settle')
    def test_toy_game_motion_with_inference_latency_and_inertia(self):
        # Illustrative game model only: no game inputs. Continuous key lease,
        # delayed observation and first-order coast. Not a real ship calibration.
        for rate in (12,24,40):
            a=SmoothAlignmentLab(); x={'pitch':40.,'yaw':-25.}; v={k:0. for k in x}
            snap=x.copy(); t=0
            for i in range(100):
                m=Marker(snap['pitch'],snap['yaw'],.95)
                d=a.step(m,m,age=.13,observed_at=t)
                if d.status in ('aligned','abort'):break
                leases={p.axis:p for p in d.pulses}
                for j in range(15):
                    if j==2:snap=x.copy()
                    for k in x:
                        p=leases.get(k); desired=-p.sign*rate if p and j*.01<p.duration else 0
                        v[k]+=(desired-v[k])*.01/.15; x[k]+=v[k]*.01
                t+=.15
            self.assertEqual(d.status,'aligned'); self.assertLessEqual(max(abs(z) for z in x.values()),3)

    def test_inertia_regression_near_seven_degrees(self):
        a=SmoothAlignmentLab(enter=1,exit=.65)
        n=Marker(6.96,.8,.99);d=a.step(n,n,age=.13,observed_at=0)
        self.assertLessEqual(d.pulses[0].duration,.14)
        for t,err in ((.15,3),(.30,-2),(.45,-7.28),(.60,-6.5)):
            n=Marker(err,.8,.99);d=a.step(n,n,age=.13,observed_at=t)
            self.assertFalse(d.pulses);self.assertNotEqual(d.status,'aligned')
    def test_fast_crossing_is_not_alignment(self):
        a=SmoothAlignmentLab(enter=1,exit=.65)
        for t,err in ((0,6),(.15,.9),(.30,-.8),(.45,-3)):
            n=Marker(err,0,.95);d=a.step(n,n,age=.13,observed_at=t)
            self.assertNotEqual(d.status,'aligned')
    def test_delayed_noisy_toy_dynamics_one_degree(self):
        import random
        for tau in (.08,.15,.25,.35,.5):
            for rate in (12,24,40,60):
                with self.subTest(tau=tau,rate=rate):
                    rng=random.Random(9217)
                    a=SmoothAlignmentLab(enter=1,exit=.65)
                    x={'pitch':56.,'yaw':-67.};v={k:0. for k in x};snap=x.copy();t=0
                    for i in range(400):
                        m=Marker(*(snap[k]+rng.uniform(-.10,.10) for k in x),.95)
                        d=a.step(m,m,age=.13,observed_at=t)
                        if d.status in ('aligned','abort'):break
                        pulses={p.axis:p for p in d.pulses}
                        for j in range(15):
                            if j==2:snap=x.copy()
                            for k in x:
                                p=pulses.get(k);desired=-p.sign*rate if p and j*.01<p.duration else 0
                                v[k]+=(desired-v[k])*.01/tau;x[k]+=v[k]*.01
                        t+=.15
                    self.assertEqual(d.status,'aligned')
                    self.assertLessEqual(max(abs(z) for z in x.values()),1)
                    self.assertLessEqual(max(abs(z) for z in v.values()),a.STABLE_SPEED)

    def _asymmetric_sim(self,rates,tau,*,profile=None,dropout=0):
        import random
        rng=random.Random(9217)
        a=SmoothAlignmentLab(enter=1,exit=.65,calibration=profile)
        x={'pitch':15.,'yaw':29.};v={k:0. for k in x};snap=x.copy();t=0
        for i in range(400):
            m=Marker(*(snap[k]+rng.uniform(-.10,.10) for k in x),.95)
            n=None if dropout and i%dropout==3 else m
            d=a.step(n,m,age=.13,observed_at=t)
            if d.status in ('aligned','abort'):break
            pulses={p.axis:p for p in d.pulses}
            self.assertTrue(all(.04<=p.duration<=.35 for p in d.pulses))
            for j in range(15):
                if j==2:snap=x.copy()
                for k in x:
                    p=pulses.get(k);desired=-p.sign*rates[k] if p and j*.01<p.duration else 0
                    v[k]+=(desired-v[k])*.01/tau;x[k]+=v[k]*.01
            t+=.15
        self.assertEqual(d.status,'aligned')
        self.assertLessEqual(max(abs(z) for z in x.values()),1.2) # noise hidden from planner
        return a,t
    def test_asymmetric_slow_axis_learns_and_recovers_dropout(self):
        a,t=self._asymmetric_sim({'pitch':30,'yaw':2.5},.15,dropout=7)
        self.assertLess(t,20.)
        self.assertLess(a.rate['yaw'],4.)
        self.assertGreater(a.rate['pitch'],10.)
        self.assertGreater(a.rate_count['yaw'],2)
    def test_persistence_round_trip_and_ship_prior(self):
        a,t=self._asymmetric_sim({'pitch':30,'yaw':2.5},.15)
        data=a.export_calibration()
        b=SmoothAlignmentLab(prior_rates={'pitch':15.,'yaw':12.},calibration=data)
        self.assertAlmostEqual(b.rate['yaw'],a.rate['yaw'],places=4)
        self.assertEqual(b.live_count['yaw'],0)
        cold=SmoothAlignmentLab(prior_rates={'pitch':13.,'yaw':2.5})
        self.assertEqual(cold.rate,{'pitch':13.,'yaw':2.5});self.assertEqual(cold.rate_count['yaw'],0)
        invalid=SmoothAlignmentLab(prior_rates={'pitch':float('nan'),'yaw':-2.})
        self.assertEqual(invalid.rate,{'pitch':40.,'yaw':40.})
    def test_invalid_calibration_falls_back_to_prior(self):
        a=SmoothAlignmentLab(prior_rates={'pitch':13.,'yaw':5.},calibration={'schema_version':1,'axes':{'yaw':{'rate':float('nan'),'tau':10,'rate_samples':100,'tau_samples':100}}})
        self.assertEqual(a.rate['yaw'],5.);self.assertEqual(a.tau['yaw'],.18)
    def test_wrong_profile_relearns(self):
        profile={'schema_version':1,'axes':{a:{'rate':.8,'tau':.05,'rate_samples':30,'tau_samples':30} for a in ('pitch','yaw')}}
        a,t=self._asymmetric_sim({'pitch':60.,'yaw':40.},.35,profile=profile)
        self.assertGreater(a.rate['yaw'],20.)
        self.assertLess(t,10.)

if __name__=='__main__':unittest.main()
