"""Mock actual one-leg ED_AP method; no ED_AP import, HWND or game keys."""
import ast,pathlib,types,sys,unittest
from unittest.mock import patch
from test_multi_jump_sequence import A,B,C,D,ROUTE,BASE,WALL,evidence,obs,start,arrival
from EDAP_data import FlagsFsdCharging,FlagsFsdJump,FlagsFsdCooldown


def method():
    p=ast.parse(pathlib.Path('ED_AP.py').read_text(encoding='utf-8'))
    f=next(n for n in ast.walk(p) if isinstance(n,ast.FunctionDef) and n.name=='gated_jump_test')
    scope={'EDAP_Interrupt':RuntimeError}
    exec(compile(ast.Module(body=[f],type_ignores=[]),'mock-one-leg','exec'),scope)
    return scope['gated_jump_test']


def timeline():
    return [(obs(B,C),()),(obs(B,C),()),(obs(B,C,flags=FlagsFsdCharging),()),(obs(B,C,flags=FlagsFsdJump),(start(C),)),(obs(C,None,(),FlagsFsdCooldown,61.25),({'event':'NavRouteClear'},arrival(C,1.21,61.25))),(obs(C,None,(),fuel=61.25),())]

class GatedMethodTests(unittest.TestCase):
    def run_case(self,steps,*,proof_valid=True,active=True):
        calls=[];logs=[];now=[0.];items=iter(steps)
        state={'last':obs(B,C)}
        class FakeAdapter:
            def __init__(self,path):self.cursor=BASE
            def initialize(self):pass
            def poll(self,*,foreground,aligned=False,unobstructed=False):
                o,ev=next(items,(state['last'],()));state['last']=o
                from dataclasses import replace
                e=evidence(replace(o,foreground=foreground,aligned=aligned,unobstructed=unobstructed),self.cursor,ev)
                self.cursor=e.cursor
                return e
        bindings={k:{'key':i,'mods':[]} for i,k in enumerate(('HyperSuperCombination','SetSpeed100','SetSpeedZero'))}
        ap=types.SimpleNamespace(fsd_assist_enabled=True,jn=types.SimpleNamespace(current_log='C:/fake/Journal.log'),keys=types.SimpleNamespace(activate_window=False,keys=bindings,send=lambda key,**kwargs:calls.append((key,kwargs))),ap_ckb=lambda _tag,msg:logs.append(msg),jump_cnt=0)
        def align(_):
            ap._rt_last_alignment=(now[0],'target',types.SimpleNamespace(behind=False),types.SimpleNamespace(occluded=not proof_valid));return True
        ap.realtime_align=align
        fake_clock=types.SimpleNamespace(monotonic=lambda:now[0],time=lambda:WALL,sleep=lambda sec:now.__setitem__(0,now[0]+sec))
        fake_win=types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1 if active else 2)
        import jump_runtime_adapter
        error=None
        with patch.object(jump_runtime_adapter,'JumpEvidenceAdapter',FakeAdapter),patch.dict(sys.modules,{'time':fake_clock,'win32gui':fake_win}):
            try:r=method()(ap,None)
            except Exception as exc:r=False;error=str(exc)
        presses=[key for key,kw in calls if kw.get('hold') is not None]
        return r,error,presses,ap,logs
    def test_retained_prefix_one_final_jump(self):
        r,err,presses,ap,_=self.run_case(timeline());self.assertTrue(r,err);self.assertEqual(presses,['HyperSuperCombination','SetSpeed100','SetSpeedZero']);self.assertEqual(ap.jump_cnt,1);self.assertEqual(ap._rt_cli_result,'arrival_confirmed')
    def test_trimmed_prefix_during_alignment(self):
        s=timeline();s[1]=(obs(B,C,(B,C)),())
        r,err,presses,ap,_=self.run_case(s);self.assertTrue(r,err);self.assertEqual(presses.count('HyperSuperCombination'),1)
    def test_changed_route_prearm_no_input(self):
        s=timeline();s[1]=(obs(B,D,(A,B,D)),())
        r,err,presses,ap,_=self.run_case(s);self.assertFalse(r);self.assertFalse(presses);self.assertEqual(ap.jump_cnt,0)
    def test_hidden_route_change_even_restored_rejected(self):
        s=timeline();s[1]=(obs(B,C),({'event':'NavRoute'},))
        r,err,presses,ap,_=self.run_case(s);self.assertFalse(r);self.assertIn('unexpected event',err);self.assertFalse(presses)
    def test_hidden_uncommanded_start_rejected(self):
        s=timeline();s[1]=(obs(B,C),(start(C),))
        r,err,presses,ap,_=self.run_case(s);self.assertFalse(r);self.assertFalse(presses)
    def test_obstructed_proof_no_input(self):
        r,err,presses,ap,_=self.run_case(timeline(),proof_valid=False);self.assertFalse(r);self.assertFalse(presses)
    def test_wrong_window_no_input(self):
        r,err,presses,ap,_=self.run_case(timeline(),active=False);self.assertFalse(r);self.assertFalse(presses)
    def test_final_clear_before_authorized_start_rejected(self):
        s=timeline();s[1]=(obs(B,C,()),({'event':'NavRouteClear'},))
        r,err,presses,ap,_=self.run_case(s);self.assertFalse(r);self.assertFalse(presses)

if __name__=='__main__':unittest.main()
