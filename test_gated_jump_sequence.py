import unittest
from jump_validation_lab import System,Observation,JumpGate
from gated_jump_sequence import run_one_jump
from trade_snapshot_adapter import Cursor,Record,Batch
from EDAP_data import FlagsInMainShip,FlagsFsdCharging,FlagsFsdJump,FlagsFsdCooldown,FlagsHardpointsDeployed
import datetime
A=System('A',1);B=System('B',2);C=System('C',3);ROUTE=(A,B,C);BASE=Cursor('Journal.test.log',10,0,'anchor')
TS='2026-12-27T18:00:00Z';WALL=datetime.datetime.fromisoformat(TS.replace('Z','+00:00')).timestamp()
def obs(cur=A,tar=B,flags=0,fuel=60,aligned=False):return Observation(cur,tar,ROUTE,FlagsInMainShip|flags,0,0,True,0.01,fuel,64,aligned,aligned)
def batch(cur,items):
    records=[];seq=cur.sequence;off=cur.offset
    for data in items:
        seq+=1;records.append(Record(cur.file,off,seq,{'timestamp':TS,**data}));off+=10
    return Batch(tuple(records),Cursor(cur.file,off,seq,'anchor'))
class RunnerTests(unittest.TestCase):
    def run_case(self,steps,initial=None,activate=True):
        t=[0];calls=[];gate=JumpGate(ROUTE,max_fuel_per_jump=8.3);it=iter(steps)
        def poll(cur):
            data,o=next(it,([],obs()));return batch(cur,data),o
        r=run_one_jump(gate,initial or obs(aligned=True),BASE,poll=poll,active=lambda:activate,jump_once=lambda:calls.append('jump'),throttle_max=lambda:calls.append('max'),throttle_zero=lambda:calls.append('zero'),monotonic=lambda:t[0],wall_time=lambda:WALL,sleep=lambda sec:t.__setitem__(0,t[0]+sec))
        return r,calls
    def test_exact_arrival_one_leg(self):
        steps=[([],obs(flags=FlagsFsdCharging)),([{'event':'StartJump','JumpType':'Hyperspace','StarSystem':'B','SystemAddress':2}],obs(flags=FlagsFsdJump)),([{'event':'FSDTarget','Name':'C','SystemAddress':3},{'event':'FSDJump','StarSystem':'B','SystemAddress':2,'FuelUsed':1.2,'FuelLevel':58.8}],obs(B,C,FlagsFsdCooldown,58.8)),([],obs(B,C,0,58.8))]
        r,calls=self.run_case(steps);self.assertTrue(r.success);self.assertEqual(calls,['jump','max','zero'])
    def test_no_retry_when_no_charge(self):
        r,calls=self.run_case([]);self.assertFalse(r.success);self.assertEqual(r.reason,'charging_not_confirmed');self.assertEqual(calls,['jump'])
    def test_hardpoints_block_before_input(self):
        r,calls=self.run_case([],obs(flags=FlagsHardpointsDeployed,aligned=True));self.assertFalse(r.success);self.assertEqual(calls,[])
    def test_wrong_arrival_never_jumps_again(self):
        steps=[([],obs(flags=FlagsFsdCharging)),([{'event':'StartJump','JumpType':'Hyperspace','StarSystem':'B','SystemAddress':2}],obs(flags=FlagsFsdJump)),([{'event':'FSDJump','StarSystem':'C','SystemAddress':3,'FuelUsed':1.,'FuelLevel':59.}],obs(C,None,0,59))]
        r,calls=self.run_case(steps);self.assertFalse(r.success);self.assertEqual(calls,['jump','max','zero'])
    def test_cancel_before_input(self):
        r,calls=self.run_case([],activate=False);self.assertFalse(r.success);self.assertEqual(calls,[])
