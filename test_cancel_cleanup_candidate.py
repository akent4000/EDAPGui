import unittest,sys
from pathlib import Path
from dataclasses import replace
from gated_jump_sequence_cancel_candidate import run_one_jump
from gated_jump_cleanup_candidate import Scope,Owner,Fresh,OneShotZero,bind_cleanup
from trade_snapshot_adapter import Batch,Cursor,Record
from jump_validation_lab import System,JumpGate,Observation
from EDAP_data import FlagsInMainShip,FlagsFsdCharging,FlagsFsdJump,Flags2SupercruiseAssistActive,FlagsHardpointsDeployed
from datetime import datetime,timezone

A=System("Fake origin",1);B=System("Fake target",2);C=System("Wrong",3);ROUTE=(A,B)
BASE=Cursor("fake",10,0,"anchor");W=1000.
def obs(**changes):
    return replace(Observation(A,B,ROUTE,FlagsInMainShip|FlagsFsdCharging,0,0,True,.01,60,64,True,True),**changes)

class Tests(unittest.TestCase):
    def make(self):
        scope=Scope("run",A,B,ROUTE,6,11,22,BASE,False)
        owner=Owner("run",11,22,True,False,True,False,True)
        sample=Fresh(obs(),6,11,22,.1,.1,0.,Batch((),BASE),True,True)
        calls=[]
        return scope,owner,sample,calls
    def permit(self,scope,owner,sample,calls,clock=lambda:0.,send=None):
        return OneShotZero(scope,lambda:owner,lambda:sample,send or (lambda proof:(calls.append("zero") or True)),clock)
    def runner(self,cleanup=None,*,raise_after_max=False,foreground=True):
        t=[0.];calls=[];logs=[];active=[True];gate=JumpGate(ROUTE,max_fuel_per_jump=8.3)
        def max_cmd():
            calls.append("max");active[0]=False
            if raise_after_max:raise RuntimeError("fake async cancellation after delivery")
        def normal_zero():calls.append("ordinary zero")
        try:
            r=run_one_jump(gate,obs(flags=FlagsInMainShip),BASE,poll=lambda c:(Batch((),c),obs()),
                active=lambda:active[0] and foreground,jump_once=lambda:calls.append("jump"),throttle_max=max_cmd,
                throttle_zero=normal_zero,monotonic=lambda:t[0],wall_time=lambda:W,
                sleep=lambda s:t.__setitem__(0,t[0]+s),cancel_cleanup=cleanup,log=logs.append)
        except RuntimeError as exc:
            self.assertTrue(raise_after_max);self.assertIn("fake async",str(exc));r=None
        return r,calls,logs
    def test_explicit_cooperative_cancel_after_max_requests_once(self):
        s,o,f,c=self.make();p=self.permit(s,o,f,c)
        r,calls,logs=self.runner(p)
        self.assertFalse(r.success);self.assertEqual(r.reason,"context_changed")
        self.assertEqual(calls,["jump","max"]);self.assertEqual(c,["zero"])
        self.assertFalse(p());self.assertEqual(c,["zero"])
    def test_without_capability_no_cleanup_after_cancel(self):
        r,calls,logs=self.runner()
        self.assertEqual(calls,["jump","max"]);self.assertTrue(any("manual intervention" in x for x in logs))
    def test_async_after_delivery_before_python_max_sent(self):
        s,o,f,c=self.make();p=self.permit(s,o,f,c)
        r,calls,_=self.runner(p,raise_after_max=True)
        self.assertIsNone(r);self.assertEqual(calls,["jump","max"]);self.assertEqual(c,["zero"])
    def test_manual_takeover_or_wrong_game_revokes(self):
        s,o,f,c=self.make()
        for bad in (replace(o,manual_takeover=True),replace(o,cooperative_cancel=False),replace(o,foreground=False),
                    replace(o,pid=44),replace(o,hwnd=44),replace(o,other_assists=True),replace(o,own_exclusive_control=False)):
            self.assertFalse(self.permit(s,bad,f,c)())
        self.assertEqual(c,[])
    def test_bad_fresh_game_context_never_zero(self):
        s,o,f,c=self.make()
        cases=(replace(f,status_mtime_age=.51),replace(f,status_event_age=2.1),replace(f,ship_id=7),
               replace(f,tail_unchanged=False),replace(f,independently_validated=False),replace(f,hwnd=33),
               replace(f,observation=obs(target=C)),replace(f,observation=obs(current=C)),
               replace(f,observation=obs(gui_focus=2)),replace(f,observation=obs(foreground=False)),
               replace(f,observation=obs(flags=FlagsInMainShip|FlagsFsdJump)),
               replace(f,observation=obs(flags2=Flags2SupercruiseAssistActive)),
               replace(f,observation=obs(flags=FlagsInMainShip|FlagsHardpointsDeployed)),
               replace(f,observation=obs(age=.51)))
        for bad in cases:
            with self.subTest(bad=bad):self.assertFalse(self.permit(s,o,bad,c)())
        self.assertEqual(c,[])
    def test_journal_startjump_during_cleanup_never_zero(self):
        s,o,f,c=self.make()
        row=Record("fake",10,1,dict(event="StartJump",JumpType="Hyperspace"))
        self.assertFalse(self.permit(s,o,replace(f,batch=Batch((row,),Cursor("fake",20,1,"anchor"))),c)())
        self.assertEqual(c,[])
    def test_owner_revoked_between_observation_and_sink(self):
        s,o,f,c=self.make();owners=iter((o,replace(o,manual_takeover=True)))
        p=OneShotZero(s,lambda:next(owners),lambda:f,lambda x:c.append("zero"),lambda:0.)
        self.assertFalse(p());self.assertEqual(c,[])
    def test_uncertain_zero_never_replay(self):
        s,o,f,c=self.make()
        def bad(_):c.append("possibly delivered");raise RuntimeError()
        p=self.permit(s,o,f,c,send=bad);r,calls,logs=self.runner(p)
        self.assertEqual(c,["possibly delivered"]);self.assertFalse(p());self.assertEqual(p.outcome,"delivery_uncertain")
        self.assertTrue(any("manual intervention" in x for x in logs))
    def test_bind_only_exact_run_scope(self):
        s,o,f,c=self.make();p=self.permit(s,o,f,c)
        args=dict(run_id=s.run_id,origin=A,target=B,route=ROUTE,ship_id=6,hwnd=11,pid=22,baseline=BASE,supercruise=False)
        self.assertIs(bind_cleanup(p,**args),p);self.assertIsNone(bind_cleanup(p,**{**args,"run_id":"old"}))
        p();self.assertIsNone(bind_cleanup(p,**args))
    def test_staged_sequence_loaded_not_production(self):
        import gated_jump_sequence
        self.assertEqual(Path(gated_jump_sequence.__file__).resolve().parent,Path(__file__).resolve().parent)
if __name__=="__main__":unittest.main()
