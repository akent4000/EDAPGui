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

    def test_compass_rim_behind_flicker_does_not_false_abort(self):
        # Reproduces live-20261231-191137: smooth left turn across 90-deg compass rim where
        # YOLO briefly flips behind=True->False (-115 -> -65 deg), drops out, returns behind=True
        # (-101 -> -94 deg), then legitimately crosses into behind=False (-88 deg -> 0).
        a=SmoothAlignmentLab(enter=1.0,exit=.65,prior_rates={'pitch':16.,'yaw':10.})
        seq=[
            (0.0, Marker(23.0,-124.0,.90,True)),
            (0.35, Marker(21.0,-118.0,.85,True)),
            (0.70, Marker(19.5,-114.9,.94,True)),
            (1.05, Marker(10.7,-65.0,.75,False)),
            (1.40, Marker(11.6,-69.3,.75,False)),
            (1.75, None),
            (2.10, None),
            (2.45, Marker(18.5,-99.5,.79,True)),
            (2.80, Marker(19.5,-101.0,.85,True)),
            (3.15, Marker(18.5,-97.5,.79,True)),
            (3.50, Marker(19.0,-94.3,.79,True)),
            (3.85, Marker(17.7,-88.2,.79,False)),
            (4.20, Marker(16.0,-84.0,.82,False)),
            (4.55, Marker(14.0,-79.0,.85,False)),
            (4.90, Marker(12.0,-74.0,.88,False)),
        ]
        for t,m in seq:
            d=a.step(m,age=.06,observed_at=t)
            self.assertNotEqual(d.status,'abort',f'false abort at t={t}: {d}')
        self.assertLess(a.rate['yaw'],20.)

    def test_situational_roll_and_three_axis_pulses(self):
        from alignment_hold_adapter import KeyLeases
        from alignment_lab_candidate import Pulse
        from smooth_alignment_candidate import compute_situational_roll

        # Four quadrants + near-center deadband
        self.assertEqual(compute_situational_roll(20.0, 45.0, False), 1)
        self.assertEqual(compute_situational_roll(20.0, -45.0, False), -1)
        self.assertEqual(compute_situational_roll(-25.0, 45.0, False), -1)
        self.assertEqual(compute_situational_roll(-25.0, -45.0, False), 1)
        self.assertEqual(compute_situational_roll(8.0, 12.0, False), 0)
        self.assertEqual(compute_situational_roll(5.0, 15.0, False), 0)

        # Far lateral target -> simultaneous Pitch + Yaw + Roll
        a = SmoothAlignmentLab(enter=1.0, exit=.65, enable_roll=True)
        d_far = a.step(Marker(25.0, 45.0, .95, False), age=.08, observed_at=0.0)
        self.assertEqual(d_far.status, 'pulse')
        axes_far = {p.axis: p.sign for p in d_far.pulses}
        self.assertEqual(axes_far, {'pitch': 1, 'yaw': 1, 'roll': 1})

        # Behind target -> simultaneous Pitch + Yaw + Roll (not slow single-axis yaw)
        a2 = SmoothAlignmentLab(enter=1.0, exit=.65, enable_roll=True)
        d_beh = a2.step(Marker(20.0, 120.0, .95, True), age=.08, observed_at=0.0)
        self.assertEqual(d_beh.status, 'pulse')
        axes_beh = {p.axis: p.sign for p in d_beh.pulses}
        self.assertEqual(axes_beh, {'pitch': 1, 'yaw': 1, 'roll': 1})

        # Fine near-center target -> roll disabled, pure Pitch + Yaw
        a3 = SmoothAlignmentLab(enter=1.0, exit=.65, enable_roll=True)
        d_near = a3.step(Marker(6.0, 5.0, .95, False), age=.08, observed_at=0.0)
        self.assertEqual(d_near.status, 'pulse')
        self.assertNotIn('roll', {p.axis for p in d_near.pulses})

        # KeyLeases supports simultaneous 3-axis Pitch + Yaw + Roll holds & clean release
        class _FakeKeys:
            activate_window = False
            keys = {
                'PitchUpButton': {'key': 62, 'mods': []},
                'PitchDownButton': {'key': 63, 'mods': []},
                'YawRightButton': {'key': 32, 'mods': []},
                'YawLeftButton': {'key': 30, 'mods': []},
                'RollRightButton': {'key': 61, 'mods': []},
                'RollLeftButton': {'key': 60, 'mods': []},
            }
            def __init__(self):
                self.events = []
            def send(self, name, **kw):
                self.events.append((name, kw.get('state')))

        fk = _FakeKeys()
        now = [0.0]
        kl = KeyLeases(fk, lambda: True, clock=lambda: now[0])
        ok = kl.update([Pulse('pitch', 1, .20), Pulse('yaw', 1, .20), Pulse('roll', 1, .20)])
        self.assertTrue(ok)
        self.assertEqual(set(kl.held.keys()), {'PitchUpButton', 'YawRightButton', 'RollRightButton'})
        kl.close()
        self.assertEqual(kl.held, {})
        released = {k for k, st in fk.events if st == 0}
        self.assertEqual(released, {'PitchUpButton', 'YawRightButton', 'RollRightButton'})

    def test_situational_roll_tracks_total_angular_progress_without_false_no_progress(self):
        """Regression for live-20270101-012755: while rolling a far lateral target into the pitch plane,
        pitch grows while yaw and total hypot(pitch, yaw) shrink rapidly — must NOT falsely abort with
        no_progress and must NOT corrupt pure yaw rate calibration with roll rotation speed.
        """
        a = SmoothAlignmentLab(enter=1.0, exit=.65, prior_rates={'pitch': 10.0, 'yaw': 6.0}, enable_roll=True)
        # 16 steps where pitch grows 15 -> 30 while yaw shrinks -74 -> -34 (total angle shrinks 75.5 -> 45.3 deg)
        for i in range(16):
            pitch = 15.0 + i * 1.0
            yaw = -74.0 + i * 2.6
            d = a.step(Marker(pitch, yaw, .90, False), age=.08, observed_at=i * 0.25)
            self.assertNotEqual(d.status, 'abort', f'false abort at step {i}: {d}')
            self.assertEqual(d.status, 'pulse')
        # Pure yaw rate must not be inflated to bogus 50+ deg/s by coupled roll motion
        self.assertLess(a.rate['yaw'], 15.0)

        # Genuinely frozen target during roll still aborts with no_progress
        a_stuck = SmoothAlignmentLab(enter=1.0, exit=.65, enable_roll=True)
        aborted = None
        for i in range(20):
            d = a_stuck.step(Marker(20.0, -60.0, .90, False), age=.08, observed_at=i * 0.25)
            if d.status == 'abort':
                aborted = d.source
                break
        self.assertEqual(aborted, 'no_progress')

    def test_unconfirmed_forward_target_aborts_at_max_bad_frames_instead_of_infinite_loop(self):
        """Regression for live-20270101-022600: when compass is dead-center on a planet-occluded
        jump target (weak/missing dashed HUD reticle), self.bad must increment to max_bad_frames
        and abort with unconfirmed_forward_target instead of resetting to 0 forever.
        """
        a = SmoothAlignmentLab(max_bad_frames=12, enter=3.0, exit=2.2)
        for i in range(11):
            weak_tgt = Marker(0.2, 0.9, 0.49, False) if i % 2 else None
            d = a.step(Marker(0.6, -0.6, 0.90, False), weak_tgt, age=.05, observed_at=i * 0.16, require_target=True)
            self.assertEqual(d.status, 'hold')
            self.assertEqual(d.source, 'unconfirmed_forward_target')
            self.assertEqual(a.bad, i + 1)
        d_last = a.step(Marker(0.6, -0.6, 0.90, False), None, age=.05, observed_at=11 * 0.16, require_target=True)
        self.assertEqual(d_last.status, 'abort')
        self.assertEqual(d_last.source, 'unconfirmed_forward_target')

if __name__=='__main__':unittest.main()



