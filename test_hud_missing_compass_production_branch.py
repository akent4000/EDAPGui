"""Execute only the exact proposed/current production scheduling branch.

No ED_AP import, no controller, no capture/window/keys. Before patch deployment
compile the exact two-line proposed branch in memory; after deployment compile
current source directly. Ordinary planner used only as pure offline validator.
"""
import ast,textwrap,unittest,types
from functools import lru_cache
from pathlib import Path
from smooth_alignment_candidate import SmoothAlignmentLab
ROOT=Path(__file__).resolve().parent
OLD='''                        need_target=not far
                        if not target_captured and not far:
'''
NEW='''                        # No target can influence a missing compass observation.
                        # Keep the next capture narrow and enter the ordinary
                        # invalid-frame planner path (including its age/bad limit).
                        need_target=nav is not None and not far
                        if not target_captured and need_target:
'''

@lru_cache(maxsize=1)
def branch_source():
    s=(ROOT/'ED_AP.py').read_text(encoding='utf-8-sig')
    if OLD in s:
        assert s.count(OLD)==1;s=s.replace(OLD,NEW,1)
    else:assert s.count(NEW)==1
    tree=ast.parse(s);matches=[]
    for node in ast.walk(tree):
        if isinstance(node,ast.If) and isinstance(node.test,ast.Name) and node.test.id=='region_mode':
            assigns=[x for x in node.body if isinstance(x,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='far' for t in x.targets)]
            if assigns:matches.append(node)
    assert len(matches)==1;return textwrap.dedent(ast.get_source_segment(s,matches[0]))


def run_branch(nav,*,target_captured,far,planner=None):
    events=[]
    class Planner:
        def hold_for_target(self,*_a):events.append('hold_for_target');return types.SimpleNamespace(status='hold')
    class Lease:
        def update(self,p):events.append(('release',p));return True
    fake=types.SimpleNamespace(ap_ckb=lambda *a:events.append('log'),ver_fov=57.609428,scr=types.SimpleNamespace(aspect_ratio=1.6))
    scope={'nav':nav,'target_captured':target_captured,'region_mode':True,'target_outside_influence':lambda *a:far,'target_rect':(512,240,2048,1200),'shape':(1600,2560),'self':fake,'clock':types.SimpleNamespace(monotonic=lambda:3.),'captured':2.,'start':1.9,'nav_ms':150.,'planner':planner or Planner(),'leased':Lease(),'local_station':False,'events':events}
    body='def instrumented():\n    for _ in range(1):\n'+textwrap.indent(branch_source(),'        ')+'\n        events.append(\'ordinary_planner_step\')\n    return need_target\n'
    exec(compile(body,'ED_AP_proposed_branch','exec'),scope);return scope['instrumented'](),events

class BranchRegression(unittest.TestCase):
    def test_missing_narrow_goes_ordinary_planner(self):
        need,e=run_branch(None,target_captured=False,far=False);self.assertFalse(need);self.assertEqual(e,['ordinary_planner_step'])
    def test_missing_paired_next_narrow(self):
        need,e=run_branch(None,target_captured=True,far=False);self.assertFalse(need);self.assertEqual(e,['ordinary_planner_step'])
    def test_weak_present_still_holds_for_target(self):
        need,e=run_branch({'confidence':.51},target_captured=False,far=False);self.assertTrue(need);self.assertEqual(e,['hold_for_target',('release',[]),'log'])
    def test_valid_far_stays_narrow(self):
        need,e=run_branch({'confidence':.9},target_captured=False,far=True);self.assertFalse(need);self.assertEqual(e,['ordinary_planner_step'])
    def test_valid_present_pair_unchanged(self):
        need,e=run_branch({'confidence':.9},target_captured=True,far=False);self.assertTrue(need);self.assertEqual(e,['ordinary_planner_step'])
    def test_repeated_missing_preserves_bad_limit_and_age(self):
        for age,reason in ((.296,'stale_compass_frame'),(.1,'missing_or_weak_compass')):
            p=SmoothAlignmentLab(max_bad_frames=12)
            for i in range(12):
                need,e=run_branch(None,target_captured=False,far=False);self.assertFalse(need);self.assertEqual(e,['ordinary_planner_step']);d=p.step(None,None,age=age,observed_at=1+i*.4,confirmed_context=True,require_target=True);self.assertEqual(len(d.pulses),0)
            self.assertEqual(d.status,'abort');self.assertEqual(d.source,reason)
if __name__=='__main__':unittest.main()
