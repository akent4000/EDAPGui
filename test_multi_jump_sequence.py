import datetime,json,unittest
from dataclasses import replace
from jump_validation_lab import System,Observation
from jump_runtime_adapter import Evidence,loadout_from_event
from trade_snapshot_adapter import Batch,Cursor,Record,Rejected
from EDAP_data import FlagsInMainShip,FlagsFsdCharging,FlagsFsdJump,FlagsFsdCooldown
from multi_jump_sequence import (AlignmentProof,ClearanceProof,select_remaining_route,run_sequence)

A=System('Anandini',5581209342674);B=System('Pegasi Sector GI-G a12-1',22945325796184);C=System('Pegasi Sector ID-G a12-3',58129697753944);D=System('Other',23890)
ROUTE=(A,B,C);BASE=Cursor('Journal.test.log',100,10,'anchor')
TS='2026-12-27T18:21:54Z';WALL=datetime.datetime.fromisoformat(TS.replace('Z','+00:00')).timestamp()
LOADOUT=loadout_from_event({'Ship':'type9','ShipID':6,'FuelCapacity':{'Main':64},'Modules':[{'Slot':'FrameShiftDrive','Item':'int_hyperdrive_overcharge_size6_class5','Value':19415437}]})

def obs(cur=A,tar=B,raw=ROUTE,flags=0,fuel=62.46):
    return Observation(cur,tar,raw,FlagsInMainShip|flags,0,0,True,.01,fuel,64)
def evidence(o,cur=BASE,events=(),pending=False):
    seq=cur.sequence;off=cur.offset;records=[]
    for event in events:
        seq+=1;records.append(Record(cur.file,off,seq,{'timestamp':TS,**event}));off+=100
    c=Cursor(cur.file,off,seq,'anchor')
    return Evidence(o,Batch(tuple(records),c,pending),LOADOUT,5.,5.,500.,20.,True,o.target is not None,WALL,0.)
def start(s):return {'event':'StartJump','JumpType':'Hyperspace','StarSystem':s.name,'SystemAddress':s.address,'Taxi':False}
def target(s):return {'event':'FSDTarget','Name':s.name,'SystemAddress':s.address}
def arrival(s,used=.20846,level=62.25154):return {'event':'FSDJump','StarSystem':s.name,'SystemAddress':s.address,'Taxi':False,'Multicrew':False,'FuelUsed':used,'FuelLevel':level}
def first_leg_steps():
    return [(obs(),()),(obs(flags=FlagsFsdCharging),()),(obs(flags=FlagsFsdJump),(start(B),)),(obs(B,C,flags=FlagsFsdCooldown,fuel=62.25154),(target(C),arrival(B))),(obs(B,C,fuel=62.25154),()),(obs(B,C,fuel=62.25154),()),(obs(B,C,fuel=62.25154),())]
def second_leg_steps():
    return [(obs(B,C,fuel=62.25154),()),(obs(B,C,flags=FlagsFsdCharging,fuel=62.25154),()),(obs(B,C,flags=FlagsFsdJump,fuel=62.25154),(start(C),)),(obs(C,None,(),FlagsFsdCooldown,61.25),({'event':'NavRouteClear'},arrival(C,1.00154,61.25))),(obs(C,None,(),fuel=61.25),()),(obs(C,None,(),fuel=61.25),()),(obs(C,None,(),fuel=61.25),())]

class SequenceTests(unittest.TestCase):
    def run_case(self,steps,*,initial=None,hops=2,blocked_clearance=False,blocked_align=False,gap=False):
        now=[0.];calls=[];checkpoints=[];it=iter(steps)
        last=[initial.observation if initial else obs()]
        def poll(cursor):
            o,events=next(it,(last[0],()));last[0]=o
            value=evidence(o,cursor,events)
            if gap:return replace(value,batch=replace(value.batch,cursor=replace(value.cursor,sequence=value.cursor.sequence+1)))
            return value
        def align(expected,e):
            calls.append('align:'+expected.name)
            return AlignmentProof(expected,now[0],True,not blocked_align,'test HUD')
        def clear(arrived,e):
            calls.append('clear:'+arrived.name)
            return ClearanceProof(arrived,now[0],not blocked_clearance,blocked_clearance,'test HUD','blocked star' if blocked_clearance else '')
        r=run_sequence(initial or evidence(obs()),requested_hops=hops,poll=poll,align=align,clearance=clear,active=lambda:True,
            jump_once=lambda:calls.append('jump'),throttle_max=lambda:calls.append('max'),throttle_zero=lambda:calls.append('zero'),monotonic=lambda:now[0],wall_time=lambda:WALL,sleep=lambda sec:now.__setitem__(0,now[0]+sec),checkpoint=lambda r:checkpoints.append(r))
        return r,calls,checkpoints
    def test_exact_remaining_prefix(self):
        p=select_remaining_route(evidence(obs(B,C)),1);self.assertEqual(p.remaining,(B,C));self.assertEqual(p.original,ROUTE)
    def test_wrong_address_or_selected_target_rejected(self):
        for o in (obs(System(B.name,99),C),obs(B,System(C.name,99)),obs(B,A)):
            with self.assertRaises(Rejected):select_remaining_route(evidence(o),1)
    def test_more_than_two_remaining_rejected(self):
        with self.assertRaises(Rejected):select_remaining_route(evidence(obs(raw=(A,B,C,D))),2)
    def test_two_confirmed_legs_real_event_shape(self):
        r,calls,cp=self.run_case(first_leg_steps()+second_leg_steps())
        self.assertEqual(r.status,'complete',r.reason);self.assertEqual(r.attempted_hops,2);self.assertEqual(tuple(x.target for x in r.completed),(B,C));self.assertEqual(r.pending,());self.assertEqual(calls.count('jump'),2)
        self.assertEqual(calls,['align:'+B.name,'jump','max','zero','clear:'+B.name,'align:'+C.name,'jump','max','zero','clear:'+C.name])
        self.assertTrue(all(x.journal_event for x in r.completed));self.assertFalse(cp[-1]['automatic_resume']);json.dumps(cp[-1])
    def test_one_of_two_stops_with_pending(self):
        r,calls,_=self.run_case(first_leg_steps(),hops=1);self.assertEqual(r.status,'complete',r.reason);self.assertEqual(r.pending,(C,));self.assertEqual(calls.count('jump'),1)
    def test_after_first_real_jump_prefix_remaining(self):
        r,calls,_=self.run_case(second_leg_steps(),initial=evidence(obs(B,C,fuel=62.25154)),hops=1)
        self.assertEqual(r.status,'complete',r.reason);self.assertEqual(r.completed[0].origin,B);self.assertEqual(r.completed[0].target,C);self.assertEqual(calls.count('jump'),1)
    def test_clearance_obstructed_stops_after_first(self):
        r,calls,_=self.run_case(first_leg_steps(),blocked_clearance=True)
        self.assertEqual(r.status,'blocked');self.assertEqual(len(r.completed),1);self.assertEqual(r.pending,(C,));self.assertIn('clearance',r.reason);self.assertEqual(calls.count('jump'),1)
    def test_alignment_obstructed_no_jump(self):
        r,calls,_=self.run_case([],blocked_align=True);self.assertEqual(r.status,'blocked');self.assertEqual(calls.count('jump'),0)
    def test_route_changed_no_jump(self):
        r,calls,_=self.run_case([(obs(raw=(A,B,D)),())]);self.assertEqual(r.status,'blocked');self.assertEqual(calls.count('jump'),0)
    def test_cursor_gap_no_jump(self):
        r,calls,_=self.run_case([],gap=True);self.assertEqual(r.status,'blocked');self.assertEqual(calls.count('jump'),0)
    def test_charge_uncertain_never_retries(self):
        r,calls,_=self.run_case([]);self.assertEqual(r.status,'uncertain');self.assertEqual(r.uncertain_target,B);self.assertEqual(calls.count('jump'),1);self.assertEqual(r.completed,());self.assertEqual(r.pending,(B,C))
    def test_uncommanded_jump_during_alignment(self):
        r,calls,_=self.run_case([(obs(),(start(B),))]);self.assertEqual(r.status,'blocked');self.assertEqual(calls.count('jump'),0)
    def test_raw_route_trim_after_first(self):
        steps=first_leg_steps();steps=[(replace(o,route=(B,C)) if o.current==B else o,ev) for o,ev in steps]
        r,calls,_=self.run_case(steps,hops=1);self.assertEqual(r.status,'complete',r.reason);self.assertEqual(calls.count('jump'),1)

if __name__=='__main__':unittest.main()
