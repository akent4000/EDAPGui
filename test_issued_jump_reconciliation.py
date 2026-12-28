"""Offline regression for terminal game jump reconciliation."""
import unittest
from dataclasses import replace
from jump_validation_lab import System,Observation,JumpGate
from gated_jump_sequence import run_one_jump
from trade_snapshot_adapter import Cursor,Record,Batch
from EDAP_data import FlagsInMainShip,FlagsFsdCharging,FlagsIsInDanger,FlagsFsdJump,FlagsFsdCooldown
from datetime import datetime,timezone

A=System('Pegasi Sector ID-G a12-3',58129697753944);B=System('Anandini',5581209342674);C=System('Other',3)
BASE=Cursor('journal.log',10,0,'anchor');WALL=datetime.fromisoformat('2026-12-27T21:10:05+00:00').timestamp()
ROUTE=(A,B)
def ts(offset):return datetime.fromtimestamp(WALL+offset,timezone.utc).isoformat()
def obs(current=A,target=B,route=ROUTE,flags=0,fuel=16,focus=0):return Observation(current,target,route,FlagsInMainShip|flags,0,focus,True,.01,fuel,16,True,True)
def batch(cur,items):
    records=[];seq=cur.sequence;off=cur.offset
    for d,sec in items:
        seq+=1;records.append(Record(cur.file,off,seq,{'timestamp':ts(sec),**d}));off+=10
    return Batch(tuple(records),Cursor(cur.file,off,seq,'anchor'))
def start(target=B):return {'event':'StartJump','JumpType':'Hyperspace','StarSystem':target.name,'SystemAddress':target.address}
def arrival(target=B,fuel=15.485542,used=.514458):return {'event':'FSDJump','StarSystem':target.name,'SystemAddress':target.address,'FuelUsed':used,'FuelLevel':fuel}

class ReconcileTests(unittest.TestCase):
    def run_case(self,post,*,cancel=False,pre=None):
        t=[0];calls=[];gate=JumpGate(ROUTE,max_fuel_per_jump=3.2)
        ordinary=iter(pre or [([],obs(flags=FlagsFsdCharging)),([],obs(flags=FlagsFsdCharging|FlagsIsInDanger))])
        reconciliation=iter(post)
        def poll(cur):
            data,o=next(ordinary);return batch(cur,data),o
        def repoll(cur):
            calls.append('read_only');data,o=next(reconciliation,([],obs(flags=FlagsIsInDanger)))
            # Records are real observed timestamps inside the one issued deadline.
            t[0]=max(t[0],max([s for _,s in data], default=0))
            return batch(cur,data),o
        r=run_one_jump(gate,obs(),BASE,poll=poll,active=lambda:True,
                        jump_once=lambda:calls.append('jump'),throttle_max=lambda:calls.append('max'),throttle_zero=lambda:calls.append('zero'),
                        monotonic=lambda:t[0],wall_time=lambda:WALL+t[0],sleep=lambda sec:t.__setitem__(0,t[0]+sec),
                        reconcile_poll=repoll,reconcile_continue=lambda:not cancel)
        self.assertEqual(gate.state,'failed');self.assertEqual(gate.reason,'unsafe_game_state')
        self.assertFalse(r.success);self.assertEqual(calls[:3],['jump','max','zero'])
        self.assertTrue(all(c=='read_only' for c in calls[3:]))
        self.assertLessEqual(t[0],90)
        return r,calls
    def test_exact_arrival_still_terminal(self):
        r,calls=self.run_case([([(start(),17)],obs(flags=FlagsFsdJump|FlagsIsInDanger)),(
             [({'event':'NavRouteClear'},24),(arrival(),35)],obs(B,None,(),FlagsIsInDanger,15.485542))])
        self.assertEqual(r.reason,'arrived_but_safety_stop');self.assertTrue(r.arrived)
        self.assertFalse(r.reconciliation.postarrival_safe)
        self.assertFalse(r.reconciliation.automatic_resume)
        self.assertAlmostEqual(r.reconciliation.fuel_used,.514458)
    def test_safe_status_does_not_resume(self):
        r,_=self.run_case([([(start(),17),({'event':'NavRouteClear'},24),(arrival(),35)],obs(B,None,(),0,15.485542))])
        self.assertEqual(r.reason,'arrived_but_safety_stop');self.assertTrue(r.reconciliation.postarrival_safe)
        self.assertFalse(r.success)
    def test_wrong_arrival(self):
        r,_=self.run_case([([(start(),17),(arrival(C),35)],obs(C,None,(),0,15.485542))])
        self.assertEqual(r.reason,'uncertain_after_safety_stop')
        self.assertFalse(r.arrived)
    def test_wrong_fuel_delta(self):
        r,_=self.run_case([([(start(),17),(arrival(fuel=10),35)],obs(B,None,(),0,10))])
        self.assertEqual(r.reconciliation.reason,'arrival_fuel_delta_unverified')
    def test_start_missing(self):
        r,_=self.run_case([([(arrival(),35)],obs(B,None,(),0,15.485542))])
        self.assertFalse(r.arrived)
    def test_conflicting_target(self):
        r,_=self.run_case([([(start(),17),({'event':'FSDTarget','Name':'Other','SystemAddress':3},24),(arrival(),35)],obs(B,None,(),0,15.485542))])
        self.assertEqual(r.reconciliation.reason,'target_changed')
    def test_changed_ship(self):
        r,_=self.run_case([([(start(),17),({'event':'ShipyardSwap'},24),(arrival(),35)],obs(B,None,(),0,15.485542))])
        self.assertEqual(r.reconciliation.reason,'unexpected_event:ShipyardSwap')
    def test_cancel_read_only_immediately(self):
        r,calls=self.run_case([],cancel=True)
        self.assertEqual(r.reason,'uncertain_after_safety_stop');self.assertEqual(calls,['jump','max','zero'])
    def test_observation_timeout(self):
        r,_=self.run_case([])
        self.assertEqual(r.reason,'uncertain_after_safety_stop')

    def test_ast_actual_cli_terminal_result(self):
        import test_gated_jump_method_prefix as method
        b,c=method.B,method.C
        timeline=[(method.obs(b,c),()),(method.obs(b,c),()),
            (method.obs(b,c,flags=FlagsFsdCharging),()),
            (method.obs(b,c,flags=FlagsFsdCharging|FlagsIsInDanger),()),
            (method.obs(b,c,flags=FlagsFsdJump|FlagsIsInDanger),(method.start(c),)),
            (method.obs(c,None,(),FlagsIsInDanger,61.25),({'event':'NavRouteClear'},method.arrival(c,1.21,61.25)))]
        ok,_,presses,ap,_=method.GatedMethodTests().run_case(timeline)
        self.assertFalse(ok);self.assertEqual(ap._rt_cli_result,'arrived_but_safety_stop')
        self.assertEqual(presses,['HyperSuperCombination','SetSpeed100','SetSpeedZero'])
        self.assertEqual(ap.jump_cnt,0)

if __name__=='__main__':unittest.main()
