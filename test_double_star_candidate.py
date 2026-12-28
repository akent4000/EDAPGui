"""Synthetic game screenshots/telemetry only; no controller or real capture."""
import unittest
from dataclasses import replace
import cv2,numpy as np
from star_disk_candidate import diagnose
from double_star_candidate import *

def synthetic_disks(two=True):
    im=np.zeros((1600,2560,3),np.uint8)
    if two:
        cv2.circle(im,(1120,800),230,(35,205,255),-1)
        cv2.circle(im,(1700,730),210,(65,225,255),-1)
    return diagnose(im)

class DoubleStarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old_threads=cv2.getNumThreads()
        cv2.setNumThreads(1)
        cls.disk=synthetic_disks();cls.dark=synthetic_disks(False)

    @classmethod
    def tearDownClass(cls):
        cv2.setNumThreads(cls.old_threads)

    def fsm(self):return DoubleStarFSM('synthetic-arrival',6,1001,0.,0)
    def obs(self,i,heat_value,**kw):
        t=i*.4
        data=dict(frame_id=f'frame-{i}',time=t,status_time=t,arrival_id='synthetic-arrival',ship_id=6,system=1001,flags=FlagsInMainShip|FlagsSupercruise,flags2=0,focus=0,foreground=True,manual_takeover=False,hud_visible=True,heat=heat_value,heat_confidence=.97,heat_verified=True,hull=100.,disk=self.disk,hazards=('star-a','star-b'),hazards_complete=True,exits=(Exit('left',(('star-a',30),('star-b',12)),True),Exit('right',(('star-a',24),('star-b',25)),True)),heading_aligned=False,settled=True,throttle_zero_verified=True)
        data.update(kw);return Observation(**data)
    def step(self,f,i,heat_value,events=(),receipt=None,**kw):
        o=self.obs(i,heat_value,**kw);d=f.evaluate(o,Batch(f.cursor,f.cursor+len(events),tuple(events)),o.time+.01,receipt);self.assertFalse(d.live_authorized);self.assertFalse(d.automatic_resume);return d
    def ammo(self,t,clip=1,hopper=2,ship=6):return Ammo(ship,t,(Slot('Tiny1','hpt_heatsinklauncher_turret_tiny',True,1.,clip,hopper),))

    def test_existing_disk_diagnostic_two_components_not_clearance(self):
        components=[c for c in self.disk.components if c.kind=='warm_brilliant_disk'];self.assertGreaterEqual(len(components),2);self.assertFalse(self.disk.clearance_proven);self.assertFalse(self.dark.clearance_proven)

    def test_choose_maximin_over_all_hazards_not_dark_patch(self):
        o=self.obs(1,60);self.assertEqual(choose_exit(o),'right')
        for changes in (dict(hazards_complete=False),dict(disk=self.dark),dict(exits=(Exit('right',(('star-a',30),),True),)),dict(exits=(Exit('dark',(('star-a',99),('star-b',99)),True,'dark_patch'),)),dict(exits=(Exit('a',(('star-a',25),('star-b',25)),True),Exit('b',(('star-a',25),('star-b',25)),True)))):
            self.assertIsNone(choose_exit(replace(o,**changes)))

    def test_three_distinct_disks_all_hazards_must_be_accounted_for(self):
        im=np.zeros((1600,2560,3),np.uint8)
        for center in ((760,600),(1250,800),(1750,550)):cv2.circle(im,center,190,(35,205,255),-1)
        diagnostic=diagnose(im);self.assertGreaterEqual(sum(c.kind=='warm_brilliant_disk' for c in diagnostic.components),3)
        o=self.obs(1,60,disk=diagnostic,hazards=('a','b','c'),exits=(Exit('left',(('a',35),('b',30)),True),Exit('right',(('a',20),('b',22),('c',23)),True)))
        self.assertEqual(choose_exit(o),'right');self.assertIsNone(choose_exit(replace(o,exits=o.exits[:1])))

    def test_full_simulated_turn_move_cool_then_manual_only(self):
        f=self.fsm()
        self.assertEqual(self.step(f,1,55).phase,Phase.OBSERVE);self.assertEqual(self.step(f,2,57).phase,Phase.OBSERVE);self.assertEqual(self.step(f,3,59).phase,Phase.SURVEY)
        d=self.step(f,4,60);self.assertEqual((d.phase,d.exit_label),(Phase.REVIEW_TURN,'right'))
        self.assertEqual(self.step(f,5,61).phase,Phase.PENDING)
        r=Receipt(d.request_id,'turn','frame-4','frame-6',2.3,True,True)
        self.assertEqual(self.step(f,6,62,receipt=r).phase,Phase.OBSERVE)
        self.assertEqual(self.step(f,7,61,heading_aligned=True).phase,Phase.SURVEY)
        d=self.step(f,8,60,heading_aligned=True);self.assertEqual(d.phase,Phase.REVIEW_MOVE)
        r=Receipt(d.request_id,'move','frame-8','frame-9',3.5,True,True)
        self.assertEqual(self.step(f,9,59,receipt=r,heading_aligned=True).phase,Phase.COOLING)
        self.assertEqual(self.step(f,10,57).phase,Phase.COOLING);self.assertEqual(self.step(f,11,55).phase,Phase.READY)
        self.assertEqual(self.step(f,12,54).phase,Phase.READY);self.assertEqual((f.turns,f.moves,f.sinks),(1,1,0))

    def test_no_blind_acceleration_for_incomplete_or_dark_hazards(self):
        for changes in (dict(hazards_complete=False),dict(disk=self.dark),dict(exits=()),dict(throttle_zero_verified=False),dict(settled=False),dict(flags=FlagsSupercruise|FlagsInMainShip|FlagsFsdCooldown)):
            f=self.fsm()
            for i in range(1,6):d=self.step(f,i,60,**changes)
            self.assertEqual(d.phase,Phase.SURVEY);self.assertEqual((f.turns,f.moves),(0,0))

    def test_confirmed_urgent_sink_single_journal_decrement_then_cooling(self):
        f=self.fsm();self.step(f,1,78);self.step(f,2,86)
        a=self.ammo(1.2);d=self.step(f,3,94,events=(Event(1,1.2,'Loadout',a),));self.assertEqual(d.phase,Phase.REVIEW_SINK)
        self.assertEqual(self.step(f,4,97).phase,Phase.PENDING)
        a2=self.ammo(2.,clip=0,hopper=2);d=self.step(f,5,80,events=(Event(2,2.,'Loadout',a2),));self.assertEqual(d.phase,Phase.COOLING);self.assertTrue(f.sink_confirmed)
        self.assertEqual(self.step(f,6,65).phase,Phase.COOLING);self.assertEqual(self.step(f,7,59).phase,Phase.COOLING);self.assertEqual(self.step(f,8,55).phase,Phase.READY);self.assertEqual(f.sinks,1)

    def test_no_sink_for_stable_or_declining_heat(self):
        for heats in ((90,90,90),(94,90,88),(80,81,82)):
            f=self.fsm()
            for i,h in enumerate(heats,1):d=self.step(f,i,h,events=(Event(1,i*.4,'Loadout',self.ammo(i*.4)),) if i==3 else ())
            self.assertNotEqual(d.phase,Phase.REVIEW_SINK);self.assertEqual(f.sinks,0)

    def test_no_sink_without_recent_exact_ammo_or_reserve(self):
        for events in ((),(Event(1,1.2,'Loadout',self.ammo(1.2,1,0)),),(Event(1,1.2,'Loadout',self.ammo(1.2,0,2)),),(Event(1,1.2,'Loadout',self.ammo(1.2,ship=7)),)):
            f=self.fsm();self.step(f,1,78);self.step(f,2,86);d=self.step(f,3,94,events=events);self.assertEqual(d.phase,Phase.STOP);self.assertEqual(f.sinks,0)

    def test_exact_spend_not_generic_receipt_no_repeat(self):
        for hopper in (0,1,3):
            # Start total 3. clip=1 with hopper 0 / 1 / 3 -> delta2/1/-1;
            # make the middle case deliberately wrong ship to reject all.
            f=self.fsm();self.step(f,1,78);self.step(f,2,86);d=self.step(f,3,94,events=(Event(1,1.2,'Loadout',self.ammo(1.2)),));self.assertEqual(d.phase,Phase.REVIEW_SINK)
            bad=self.ammo(1.6,clip=1,hopper=hopper,ship=7 if hopper==1 else 6)
            self.assertEqual(self.step(f,4,98,events=(Event(2,1.6,'Loadout',bad),)).phase,Phase.STOP);self.assertEqual(f.sinks,1)
        f=self.fsm();self.step(f,1,78);self.step(f,2,86);d=self.step(f,3,94,events=(Event(1,1.2,'Loadout',self.ammo(1.2)),));r=Receipt(d.request_id,'sink','frame-3','frame-4',1.5,True,True)
        self.assertEqual(self.step(f,4,98,receipt=r).phase,Phase.STOP)

    def test_pending_sink_timeout_never_resends(self):
        f=self.fsm();self.step(f,1,78);self.step(f,2,86);self.step(f,3,94,events=(Event(1,1.2,'Loadout',self.ammo(1.2)),))
        for i in range(4,8):self.assertEqual(self.step(f,i,99).phase,Phase.PENDING)
        self.assertEqual(self.step(f,9,99).phase,Phase.STOP);self.assertEqual(f.sinks,1)

    def test_stale_uncertain_journal_and_manual_native_stop_latched(self):
        for changes in (dict(heat=None),dict(heat_verified=False),dict(heat_confidence=.7),dict(manual_takeover=True),dict(flags2=Flags2SupercruiseAssistActive),dict(foreground=False),dict(focus=2),dict(status_time=-1),dict(system=1002)):
            f=self.fsm();self.assertEqual(self.step(f,1,60,**changes).phase,Phase.STOP);self.assertEqual(self.step(f,2,60).phase,Phase.STOP)
        f=self.fsm();o=self.obs(1,60);self.assertEqual(f.evaluate(o,Batch(1,1),.41).phase,Phase.STOP)
        f=self.fsm();self.step(f,1,60);self.assertEqual(f.evaluate(o,Batch(0,0),.5).phase,Phase.STOP)
        f=self.fsm();self.assertEqual(self.step(f,1,60,events=(Event(1,.4,'HeatDamage'),)).phase,Phase.STOP)

    def test_motion_pending_heat_warning_preempts_receipt(self):
        f=self.fsm()
        for i in range(1,5):d=self.step(f,i,60)
        self.assertEqual(d.phase,Phase.REVIEW_TURN);r=Receipt(d.request_id,'turn','frame-4','frame-5',1.9,True,True)
        self.assertEqual(self.step(f,5,90,events=(Event(1,2.,'HeatWarning'),),receipt=r).phase,Phase.STOP)

if __name__=='__main__':unittest.main()
