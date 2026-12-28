import unittest
from dataclasses import replace
from star_clearance_lab import *


class StarGateTests(unittest.TestCase):
    def setUp(self):
        self.jump=Jump("jump-1",100,22945325796184,58129697753944,"Pegasi Sector ID-G a12-3")
        self.status=Status(101,SUPERCRUISE|IN_MAIN_SHIP,0,0,self.jump.next_target,0)
        self.gate=ClearanceGate(self.jump)
        self.view=View("a",101.1,True,self.jump.next_label,.95,False,.95,False,.95,1,55)

    def check(self,view=None,status=None,now=101.2,**kwargs):
        return self.gate.evaluate(now,status or self.status,view or self.view,**kwargs)

    def test_clear_requires_three_fresh_frames(self):
        self.assertEqual(self.check().decision,Decision.WAIT)
        self.assertEqual(self.check(replace(self.view,frame_id="b",time=101.3),now=101.4).decision,Decision.WAIT)
        self.assertEqual(self.check(replace(self.view,frame_id="c",time=101.5),now=101.6).decision,Decision.CLEAR)
        # Clear isn't a sticky pass; stale evidence cannot be reused.
        self.assertEqual(self.check(replace(self.view,frame_id="d",time=101.5),now=102.5).decision,Decision.WAIT)

    def test_brightness_alone_never_proves_occlusion_or_clearance(self):
        for v in (replace(self.view,bright_percent=60),
                  replace(self.view,bright_percent=0,star_overlap=None),
                  replace(self.view,bright_percent=1,occluded=None)):
            self.assertEqual(self.check(v).decision,Decision.WAIT)
            self.gate=ClearanceGate(self.jump)

    def test_obstruction_positive_beats_brightness(self):
        self.assertEqual(self.check(replace(self.view,occluded=True,bright_percent=0)).decision,Decision.OBSTRUCTED)
        self.gate=ClearanceGate(self.jump)
        self.assertEqual(self.check(replace(self.view,star_overlap=True)).decision,Decision.OBSTRUCTED)

    def test_heat_and_danger_latch_stop(self):
        self.assertEqual(self.check(replace(self.view,heat_percent=90)).decision,Decision.STOP)
        self.assertEqual(self.check().decision,Decision.STOP)
        for flag in (OVERHEATING,INTERDICTED,LOW_FUEL,IN_DANGER):
            self.gate=ClearanceGate(self.jump)
            self.assertEqual(self.check(status=replace(self.status,flags=self.status.flags|flag)).decision,Decision.STOP)

    def test_route_target_and_no_hud(self):
        for s,v in ((replace(self.status,target_body=1), self.view),
                    (replace(self.status,target_system=432),self.view),
                    (self.status,replace(self.view,target_label="wrong")),
                    (self.status,replace(self.view,hud_visible=False))):
            self.gate=ClearanceGate(self.jump)
            self.assertEqual(self.check(v,s).decision,Decision.WAIT)

    def test_unready_transition(self):
        for flag in (FSD_COOLDOWN,FSD_JUMP,FSD_CHARGING,FUEL_SCOOPING,LANDED,FSD_MASS_LOCKED):
            self.assertEqual(self.check(status=replace(self.status,flags=self.status.flags|flag)).decision,Decision.WAIT)
        self.assertEqual(self.check(status=replace(self.status,gui_focus=1)).decision,Decision.WAIT)
        self.assertEqual(self.check(status=replace(self.status,flags2=FSD2_SCO)).decision,Decision.WAIT)

    def test_dedup_and_gap_reset(self):
        self.assertEqual(self.check().clear_frames,1)
        self.assertEqual(self.check().clear_frames,0)
        self.assertEqual(self.check(replace(self.view,frame_id="b",time=101.3),now=101.4).clear_frames,1)
        self.assertEqual(self.check(replace(self.view,frame_id="c",time=102.5),now=102.6).clear_frames,1)

    def test_deadline_and_rotation(self):
        self.assertEqual(self.check(now=131).decision,Decision.STOP)
        self.gate=ClearanceGate(self.jump)
        self.assertEqual(self.check(new_jump_event="jump-2").decision,Decision.STOP)
        self.gate=ClearanceGate(self.jump)
        self.assertEqual(self.check(heat_warning=True).decision,Decision.STOP)

    def test_stale_status_and_frame(self):
        self.assertEqual(self.check(status=replace(self.status,time=99)).decision,Decision.WAIT)
        self.assertEqual(self.check(now=105).decision,Decision.WAIT)
        self.assertEqual(self.check(replace(self.view,time=100.1)).decision,Decision.WAIT)

    def test_budget(self):
        self.gate=ClearanceGate(self.jump,max_frames=2,stable_frames=2)
        self.check()
        self.check(replace(self.view,frame_id="b",time=101.3),now=101.4)
        self.assertEqual(self.check(replace(self.view,frame_id="c",time=101.5),now=101.6).decision,Decision.STOP)


if __name__=="__main__":
    unittest.main()
