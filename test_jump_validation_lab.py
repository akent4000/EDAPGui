import unittest
from dataclasses import replace
from jump_validation_lab import System, Observation, JumpGate
from trade_snapshot_adapter import Cursor, Record, Batch
from EDAP_data import FlagsInMainShip, FlagsLowFuel, FlagsIsInDanger, FlagsFsdCooldown, FlagsFsdCharging

A=System('A',1);B=System('B',2);C=System('C',3);D=System('D',4)
ROUTE=(A,B,C);BASE=Cursor('Journal.test.log',100,10,'base')
OBS=Observation(A,B,ROUTE,FlagsInMainShip,0,0,True,.1,60,64,True,True)
WALL=1798387200 # 2026-12-27 16:00 UTC

def event(name,system=None,**extra):
    data={'timestamp':'2026-12-27T16:00:00Z','event':name}
    if system:data.update({'Name' if name=='FSDTarget' else 'StarSystem':system.name,'SystemAddress':system.address})
    data.update(extra);return data

def batch(cursor,*events):
    recs=tuple(Record(cursor.file,cursor.offset+i*100,cursor.sequence+i+1,d) for i,d in enumerate(events))
    return Batch(recs,Cursor(cursor.file,cursor.offset+100*len(events),cursor.sequence+len(events),'next'))

def start(s=B):return event('StartJump',s,JumpType='Hyperspace',Taxi=False)
def arrival(s=B):return event('FSDJump',s,Taxi=False,Multicrew=False,FuelUsed=2.,FuelLevel=58.)

class JumpGateTests(unittest.TestCase):
    def make(self,route=ROUTE):return JumpGate(route,max_fuel_per_jump=8.)
    def armed(self):
        g=self.make();self.assertEqual(g.arm(OBS,BASE,now=0,wall_time=WALL).status,'authorize_once');return g
    def test_exact_two_leg_sequence(self):
        g=self.armed();b=batch(BASE,start(),event('FSDTarget',C),arrival());self.assertEqual(g.ingest(b,now=4,wall_time=WALL+4).status,'arrived')
        post=replace(OBS,current=B,target=C,route=(B,C),fuel_main=58)
        self.assertEqual(g.confirm_arrival(post,now=5).status,'ready')
        self.assertEqual(g.arm(post,b.cursor,now=6,wall_time=WALL).status,'authorize_once')
        b2=batch(b.cursor,start(C),arrival(C));self.assertEqual(g.ingest(b2,now=8,wall_time=WALL+8).status,'arrived')
        self.assertEqual(g.confirm_arrival(replace(post,current=C,target=None,route=()),now=9).status,'complete')
        self.assertEqual(g.arm(post,b2.cursor,now=10,wall_time=WALL).status,'complete')
    def test_wrong_address_same_name(self):
        g=self.make();d=g.arm(replace(OBS,target=System('B',99)),BASE,now=0,wall_time=WALL);self.assertEqual(d.status,'failed')
    def test_preflight_safety_checks(self):
        for ob in (replace(OBS,flags=FlagsInMainShip|FlagsLowFuel),replace(OBS,flags=FlagsInMainShip|FlagsFsdCharging),replace(OBS,flags=FlagsInMainShip|FlagsIsInDanger),replace(OBS,foreground=False),replace(OBS,gui_focus=1),replace(OBS,age=.6),replace(OBS,fuel_main=23),replace(OBS,unobstructed=False),replace(OBS,aligned=False)):
            self.assertEqual(self.make().arm(ob,BASE,now=0,wall_time=WALL).status,'failed')
    def test_duplicate_arm_terminal(self):
        g=self.armed();self.assertEqual(g.arm(OBS,BASE,now=1,wall_time=WALL).status,'failed');self.assertEqual(g.arm(OBS,BASE,now=2,wall_time=WALL).status,'failed')
    def test_arrival_without_start(self):
        g=self.armed();self.assertEqual(g.ingest(batch(BASE,arrival()),now=5,wall_time=WALL+5).status,'failed')
    def test_wrong_start_or_supercruise(self):
        for ev in (start(C),event('StartJump',B,JumpType='Supercruise')):
            self.assertEqual(self.armed().ingest(batch(BASE,ev),now=5,wall_time=WALL+5).status,'failed')
    def test_duplicate_start(self):
        self.assertEqual(self.armed().ingest(batch(BASE,start(),start()),now=5,wall_time=WALL+5).status,'failed')
    def test_wrong_arrival(self):
        self.assertEqual(self.armed().ingest(batch(BASE,start(),arrival(C)),now=5,wall_time=WALL+5).status,'failed')
    def test_wrong_target_after_start(self):
        self.assertEqual(self.armed().ingest(batch(BASE,start(),event('FSDTarget',D)),now=5,wall_time=WALL+5).status,'failed')
    def test_advance_before_start_rejected(self):
        self.assertEqual(self.armed().ingest(batch(BASE,event('FSDTarget',C),start()),now=5,wall_time=WALL+5).status,'failed')
    def test_timeout_start_and_arrival(self):
        g=self.armed();self.assertEqual(g.tick(OBS,now=26).status,'failed')
        g=self.armed();g.ingest(batch(BASE,start()),now=1,wall_time=WALL+1);self.assertEqual(g.tick(OBS,now=47).status,'failed')
    def test_route_changed_or_focus_lost(self):
        for ob in (replace(OBS,route=(A,B,D)),replace(OBS,foreground=False),replace(OBS,flags=FlagsInMainShip|FlagsIsInDanger)):
            self.assertEqual(self.armed().tick(ob,now=1).status,'failed')
    def test_cursor_gap_and_rollback(self):
        g=self.armed();b=batch(BASE,start());bad=replace(b,records=(replace(b.records[0],sequence=12),));self.assertEqual(g.ingest(bad,now=1,wall_time=WALL+1).status,'failed')
        g=self.armed();g.ingest(b,now=1,wall_time=WALL+1);self.assertEqual(g.ingest(b,now=2,wall_time=WALL+2).status,'failed')
    def test_wait_for_arrival_snapshot_and_cooldown(self):
        g=self.armed();g.ingest(batch(BASE,start(),arrival()),now=1,wall_time=WALL+1)
        self.assertEqual(g.confirm_arrival(OBS,now=2).status,'waiting')
        post=replace(OBS,current=B,target=C,flags=FlagsInMainShip|FlagsFsdCooldown,fuel_main=58)
        self.assertEqual(g.confirm_arrival(post,now=3).status,'waiting')
        self.assertEqual(g.confirm_arrival(replace(post,flags=FlagsInMainShip),now=4).status,'ready')
    def test_route_bound(self):
        with self.assertRaises(ValueError):self.make((A,B,C,D))
    def test_disrupting_event(self):
        self.assertEqual(self.armed().ingest(batch(BASE,start(),event('Interdicted')),now=1,wall_time=WALL+1).status,'failed')
    def test_no_retry_after_failure(self):
        g=self.armed();g.tick(OBS,now=26);self.assertEqual(g.arm(OBS,BASE,now=27,wall_time=WALL+27).status,'failed')

    def test_pending_line_blocks_confirmed_arrival(self):
        g=self.armed(); b=batch(BASE,start(),arrival()); pending=replace(b,pending_line=True)
        self.assertEqual(g.ingest(pending,now=1,wall_time=WALL+1).status,'arrived')
        post=replace(OBS,current=B,target=C,fuel_main=58)
        self.assertEqual(g.confirm_arrival(post,now=2).status,'waiting')
        self.assertEqual(g.ingest(Batch((),b.cursor),now=3,wall_time=WALL+3).status,'arrived')
        self.assertEqual(g.confirm_arrival(post,now=4).status,'ready')
    def test_fuel_snapshot_must_reconcile(self):
        g=self.armed();g.ingest(batch(BASE,start(),arrival()),now=1,wall_time=WALL+1)
        self.assertEqual(g.confirm_arrival(replace(OBS,current=B,target=C),now=2).status,'waiting')
        self.assertEqual(g.confirm_arrival(replace(OBS,current=B,target=C,fuel_main=58),now=3).status,'ready')
    def test_malformed_fuel_and_age_fail_closed(self):
        for ob in (replace(OBS,fuel_main=None),replace(OBS,age='unknown')):
            self.assertEqual(self.make().arm(ob,BASE,now=0,wall_time=WALL).status,'failed')

if __name__=='__main__':unittest.main()
