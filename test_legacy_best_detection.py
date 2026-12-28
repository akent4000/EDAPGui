from __future__ import annotations
import ast
from dataclasses import dataclass
from itertools import permutations
import math
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import legacy_best_detection as selector

HERE = Path(__file__).resolve().parent
CLASSES=('compass','navpoint','navpoint-behind','target','target-occluded')

@dataclass
class Quad:
    left: float=0
    top: float=0
    right: float=0
    bottom: float=0
    @property
    def width(self):
        return self.right-self.left
    @property
    def height(self):
        return self.bottom-self.top
    def to_list(self):
        return [[self.left,self.top], [self.right,self.top], [self.right,self.bottom], [self.left,self.bottom]]
    @classmethod
    def from_rect(cls,rect):
        return cls(*rect)

def detection(label,score,rect=(10,20,30,40)):
    return SimpleNamespace(class_name=label,match_pct=score,bounding_quad=Quad(*rect))

def select(items, classes=CLASSES):
    return selector.select_legacy_detections(items,(100,100,3),classes)

class TestSelection(unittest.TestCase):
    def test_best_per_class_permuted(self):
        for label in CLASSES:
            with self.subTest(label=label):
                low, best, medium = (detection(label,.2), detection(label,.9,(1,1,4,4)), detection(label,.5))
                for sequence in permutations((low,best,medium)):
                    self.assertEqual(select(sequence),[best])
    def test_all_classes_independent(self):
        items=[detection(label,.5) for label in CLASSES]
        for sequence in permutations(items):
            result=select(sequence)
            self.assertEqual([x.class_name for x in result],sorted(CLASSES))
    def test_equal_geometry_duplicates_and_lower_ties(self):
        for label in CLASSES:
            for sequence in permutations((detection(label,.9),detection(label,.9),detection(label,.2),detection(label,.2,(1,1,4,4)))):
                selected=select(sequence)
                self.assertEqual(len(selected),1)
                self.assertEqual(selected[0].bounding_quad,Quad(10,20,30,40))
    def test_conflicting_top_tie_holds(self):
        for label in CLASSES:
            for sequence in permutations((detection(label,.9),detection(label,.9,(3,3,7,7)),detection(label,.1))):
                self.assertIsNone(select(sequence))
    def test_higher_score_resolves_lower_conflict(self):
        for label in CLASSES:
            high=detection(label,.95)
            for sequence in permutations((detection(label,.9),detection(label,.9,(3,3,7,7)),high)):
                self.assertEqual(select(sequence),[high])
    def test_invalid_scores(self):
        for score in (float('nan'),float('inf'),float('-inf'),0,-1,1.1,True,'0.8',None):
            with self.subTest(score=score):
                good=detection('target',.2)
                self.assertEqual(select((detection('target',score),good)),[good])
                self.assertEqual(select([detection('target',score)]),[])
    def test_invalid_boxes(self):
        for box in ((-1,2,30,40),(1,-1,30,40),(1,3,101,40),(1,3,80,101),(10,2,10,20),(10,20,30,20),(30,1,10,20),(1,20,30,10),(float('nan'),1,30,40),(1,1,float('inf'),40)):
            with self.subTest(box=box):
                good=detection('navpoint',.2)
                self.assertEqual(select((good,detection('navpoint',.99,box))),[good])
    def test_hidden_nonfinite_vertex_and_bad_quad(self):
        item=detection('target',.9)
        for points in ([[10,20],[30,20],[30,float('nan')],[10,40]],[[10,20],[30,20],[20,30],[10,40]],[[10,20]]):
            item.bounding_quad.to_list=lambda points=points:points
            self.assertEqual(select([item]),[])
    def test_edge_boundary_and_unknown_class(self):
        edge=detection('compass',1,(0,0,100,100))
        self.assertEqual(select([edge,detection('foreign',1),object()],('compass',)),[edge])
        self.assertEqual(select(None),[])

def ed_functions(source):
    tree=ast.parse(source)
    return {f.name:f for f in ast.walk(tree) if isinstance(f,ast.FunctionDef) and f.name in ('get_nav_offset','get_target_offset')}

def normalized(tree):
    return ast.dump(tree,include_attributes=False)

class TestIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.after=(HERE/'ED_AP.py').read_text(encoding='utf8')
        cls.funcs=ed_functions(cls.after)
        # Execute ONLY the two extracted HUD maths functions, with fake screen and
        # model. No ED_AP import, no detector, no OS/game API access.
        model=SimpleNamespace(Compass='compass',Target='target')
        image=SimpleNamespace(size=100*100*4,shape=(100,100,4))
        cls.region=SimpleNamespace(reg={'compass':{'rect':(0,0,100,100)},'target':{'rect':(0,0,100,100)}},capture_region_percent=lambda *_:image)
        namespace={'Quad':Quad,'ModelType':model,'cv2':SimpleNamespace(COLOR_BGRA2BGR=1,cvtColor=lambda frame,_:frame),'math':math}
        namespace.update({name:getattr(math,name) for name in ('degrees','atan','tan','radians')})
        nodes=list(ast.parse('from __future__ import annotations').body)+list(cls.funcs.values())
        module=ast.fix_missing_locations(ast.Module(body=nodes,type_ignores=[]))
        exec(compile(module,'candidate HUD maths','exec'),namespace)
        cls.namespace=namespace
    def run_hud(self,name,items,provider=None):
        screen=SimpleNamespace(screen_width=100,screen_height=100,aspect_ratio=1)
        core=SimpleNamespace(scr=screen,mach_learn=SimpleNamespace(model_predict=lambda *_:items),debug_images=False,debug_overlay=False,cv_view=False,hor_fov=90,ver_fov=60)
        return self.namespace[name](core,self.region,provider=provider)
    def test_legacy_selector_is_only_in_provider_none_branch(self):
        for function in self.funcs.values():
            imports=[x for x in ast.walk(function) if isinstance(x,ast.ImportFrom) and x.module=='legacy_best_detection']
            self.assertEqual(len(imports),1)
            guards=[x for x in function.body if isinstance(x,ast.If) and normalized(x.test)==normalized(ast.parse('provider is None',mode='eval').body)]
            self.assertTrue(any(imports[0] in list(ast.walk(g)) for g in guards))
        self.assertEqual(len(self.funcs),2)
    def test_nav_order_independence_and_no_invalid_denom(self):
        c=detection('compass',.9,(10,10,90,90))
        weak_c=detection('compass',.2,(20,20,70,70))
        nav=detection('navpoint',.8,(45,40,55,50))
        weak_nav=detection('navpoint',.1,(15,15,20,20))
        behind=detection('navpoint-behind',.5,(15,15,25,25))
        expected=self.run_hud('get_nav_offset',[c,nav,behind])
        self.assertEqual(expected['confidence'],.8)
        self.assertEqual(expected['z'],1)
        for seq in permutations((c,weak_c,nav,weak_nav,behind)):
            self.assertEqual(self.run_hud('get_nav_offset',seq),expected)
        self.assertIsNone(self.run_hud('get_nav_offset',[c,detection('navpoint',.8,(10,10,90,90))]))
        self.assertIsNone(self.run_hud('get_nav_offset',[c,detection('navpoint',.8,(0,0,100,100))]))
    def test_target_order_independence(self):
        target=detection('target',.8,(50,30,60,40))
        target_weak=detection('target',.1,(20,30,30,40))
        occ=detection('target-occluded',.85,(65,30,75,40))
        occ_weak=detection('target-occluded',.2,(5,30,15,40))
        expected=self.run_hud('get_target_offset',[target,occ])
        self.assertTrue(expected['occ'])
        self.assertEqual(expected['confidence'],.85)
        for seq in permutations((target,target_weak,occ,occ_weak)):
            self.assertEqual(self.run_hud('get_target_offset',seq),expected)
        self.assertIsNone(self.run_hud('get_target_offset',[detection('target',.9,(0,0,100,100))]))
    def test_ambiguity_fails_closed_even_with_alternative_class(self):
        c=detection('compass',.9,(10,10,90,90))
        nav1=detection('navpoint',.8,(45,40,55,50))
        nav2=detection('navpoint',.8,(18,18,28,28))
        self.assertIsNone(self.run_hud('get_nav_offset',[c,nav1,nav2,detection('navpoint-behind',.5)]))
        self.assertIsNone(self.run_hud('get_target_offset',[detection('target',.8),detection('target',.8,(20,20,30,30)),detection('target-occluded',.5)]))
    def test_provider_target_not_filtered(self):
        # The real-time provider's contract may intentionally order results.
        # It must bypass the legacy selector entirely.
        target=detection('target',.8,(50,30,60,40))
        target_weak=detection('target',.1,(20,30,30,40))
        provider=SimpleNamespace(model_predict=lambda *_:[target,target_weak])
        with patch.object(selector,'select_legacy_detections',side_effect=AssertionError('legacy selector called')):
            result=self.run_hud('get_target_offset',[],provider)
        self.assertEqual(result['confidence'],.1)
    def test_provider_navigation_not_filtered(self):
        import sys
        c=detection('compass',.9,(10,10,90,90))
        nav=detection('navpoint',.8,(45,40,55,50))
        weak=detection('navpoint',.1,(15,15,20,20))
        provider=SimpleNamespace(model_predict=lambda *_:[c,nav,weak])
        # Stub the pure projection to isolate this exact branch contract.
        with patch.dict(sys.modules,{'compass_geometry':SimpleNamespace(compass_error=lambda *_:(0,0))}),patch.object(selector,'select_legacy_detections',side_effect=AssertionError('legacy selector called')):
            result=self.run_hud('get_nav_offset',[],provider)
        self.assertEqual(result['confidence'],.1)

if __name__=='__main__':
    unittest.main(verbosity=2)
