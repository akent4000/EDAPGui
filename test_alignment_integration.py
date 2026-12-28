"""Mocked integration tests: no game inputs, even if game is running."""
import ast, pathlib, types, sys, unittest, logging, __future__
from unittest.mock import patch
from alignment_lab import AlignmentLab, Marker
from alignment_lab_candidate import AlignmentLab as DualAlignmentLab
from smooth_alignment_candidate import SmoothAlignmentLab
from contextlib import nullcontext
from alignment_hold_adapter import KeyLeases, LeaseWatchdog

class StopTest(Exception): pass

def functions():
    p=ast.parse(pathlib.Path('ED_AP.py').read_text(encoding='utf-8'))
    names={'realtime_align','mnvr_to_target','fsd_assist'}
    nodes=[n for n in ast.walk(p) if isinstance(n,ast.FunctionDef) and n.name in names]
    scope={'AlignmentLab':AlignmentLab,'DualAlignmentLab':DualAlignmentLab,'SmoothAlignmentLab':SmoothAlignmentLab,'KeyLeases':KeyLeases,'LeaseWatchdog':LeaseWatchdog,'nullcontext':nullcontext,'Marker':Marker,'logger':logging.getLogger('test'),'EDAP_Interrupt':StopTest}
    exec(compile(ast.Module(body=nodes,type_ignores=[]),'mocked_edap','exec',flags=__future__.annotations.compiler_flag),scope)
    return scope

class Integration(unittest.TestCase):
    def make_ap(self,navs=None,targets=None):
        calls=[]
        mode={'RealtimeAlignment':True,'RealtimeAlignmentTestOnly':True}
        data={'Flags':1<<24,'GuiFocus':0,'Destination_System':123,'Destination_Body':0,'Destination_Name':'Test system'}
        navs=iter(navs or [{'pit':1.,'yaw':1.,'z':1,'confidence':.95}]*3)
        targets=iter(targets or [{'pit':1.,'yaw':1.,'occ':False,'confidence':.9}]*3)
        ap=types.SimpleNamespace(config=mode,status=types.SimpleNamespace(get_cleaned_data=lambda:data),keys=types.SimpleNamespace(send=lambda *a,**k:calls.append(('key',a,k))),set_throttle_0=lambda:calls.append(('throttle',0)),set_throttle_100=lambda:calls.append(('throttle',100)),fsd_assist_enabled=True,_rt_models=object(),scr=types.SimpleNamespace(get_screen_full=lambda:types.SimpleNamespace(size=1)),get_nav_offset=lambda *_a,**_k:next(navs),get_target_offset=lambda *_a,**_k:next(targets),ap_ckb=lambda *a:calls.append(('log',a)))
        return ap,data,calls
    def test_alignment_only_never_jumps(self):
        f=functions(); ap,data,calls=self.make_ap(); ap.realtime_align=lambda r:f['realtime_align'](ap,r)
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}):
            with self.assertRaises(StopTest):f['mnvr_to_target'](ap,None)
        self.assertIn(('throttle',0),calls);self.assertNotIn(('throttle',100),calls)
        self.assertFalse(any(c[0]=='key' for c in calls))
    def test_wrong_window_no_keys_or_throttle(self):
        f=functions();ap,data,calls=self.make_ap()
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:2)}):
            self.assertFalse(f['realtime_align'](ap,None))
        self.assertFalse(any(c[0] in ('throttle','key') for c in calls))
    def test_short_pulse_and_release(self):
        f=functions(); valid={'pit':1.,'yaw':1.,'z':1,'confidence':.95}; tar={'pit':1.,'yaw':1.,'occ':False,'confidence':.95}; ap,data,calls=self.make_ap([{'pit':145.,'yaw':80.,'z':-1,'confidence':.95}]+[valid]*3,[tar]*3)
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}):
            self.assertTrue(f['realtime_align'](ap,None))
        keys=[c for c in calls if c[0]=='key']; self.assertEqual(len(keys),2); self.assertLessEqual(keys[0][2]['hold'],.18);self.assertEqual(keys[1][2]['state'],0)
    def test_no_forward_target_never_jumps(self):
        f=functions();ap,data,calls=self.make_ap(navs=[{'pit':1.,'yaw':1.,'z':1,'confidence':.95}]*12,targets=[None]*12);ap.realtime_align=lambda r:f['realtime_align'](ap,r)
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}):
            with self.assertRaisesRegex(Exception,'jump not started'):f['mnvr_to_target'](ap,None)
        self.assertNotIn(('throttle',100),calls)
    def test_dual_mode_same_frame_and_both_pulses(self):
        f=functions(); ap,data,calls=self.make_ap(); ap.config['RealtimeDualAxis']=True
        nv=iter([10.,1.,1.,1.]); captures=[]; p=[]
        def nav(*a,**k):
            captures.append(k['frame']); x=next(nv);return {'pit':x,'yaw':x,'z':1,'confidence':.95}
        def target(*a,**k):
            captures.append(k['frame']);return {'pit':10. if len(captures)==2 else 1.,'yaw':10. if len(captures)==2 else 1.,'occ':False,'confidence':.95}
        ap.get_nav_offset=nav;ap.get_target_offset=target
        f['realtime_align'].__globals__['apply_pulses']=lambda keys,pulses,guard:p.append(pulses) or True
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}):
            self.assertTrue(f['realtime_align'](ap,None))
        self.assertEqual(len(p),1);self.assertEqual({q.axis for q in p[0]},{'pitch','yaw'})
        self.assertTrue(all(captures[i] is captures[i+1] for i in range(0,len(captures),2)))
    def test_smooth_mode_releases_on_settle(self):
        f=functions(); ap,data,calls=self.make_ap();ap.config['RealtimeSmooth']=True;history=[]; n=iter([10.,10.]+[.8]*30); samples=[]
        def nav(*a,**k):
            x=next(n);samples.append(x);return {'pit':x,'yaw':x,'z':1,'confidence':.95}
        def target(*a,**k):return {'pit':samples[-1],'yaw':samples[-1],'occ':False,'confidence':.95}
        ap.get_nav_offset=nav;ap.get_target_offset=target
        class FakeLeases:
            def __init__(self,*a):pass
            def update(self,p):history.append(tuple(p));return True
        class FakeWatchdog:
            def __init__(self,*a):pass
            def __enter__(self):history.append('start')
            def __exit__(self,*a):history.append('closed')
        f['realtime_align'].__globals__.update(KeyLeases=FakeLeases,LeaseWatchdog=FakeWatchdog)
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}):
            self.assertTrue(f['realtime_align'](ap,None))
        self.assertEqual(history[0],'start');self.assertEqual(history[-1],'closed');self.assertEqual(len(history[1]),2);self.assertEqual(history[-2],())
    def test_fsd_test_only_bypasses_legacy_route(self):
        f=functions();ap,data,calls=self.make_ap();ap.jn=types.SimpleNamespace(ship_state=lambda:{'target':'Test system'});ap.mnvr_to_target=lambda r:(_ for _ in ()).throw(StopTest())
        with self.assertRaises(StopTest): f['fsd_assist'](ap,None)

if __name__=='__main__':unittest.main()
