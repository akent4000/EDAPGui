import unittest,sys,types,logging
from unittest.mock import patch
import numpy as np
import cv2
sys.modules.setdefault('EDlogger',types.SimpleNamespace(logger=logging.getLogger('test'),logging=logging))
from MachineLearning import RapidMachLearn,ModelType,MachLearnMatch,Quad
from compass_color_fallback import ColorMarker

class HybridTests(unittest.TestCase):
    def setUp(self):
        self.model=RapidMachLearn.__new__(RapidMachLearn);self.im=np.zeros((600,350,3),np.uint8)
    def match(self,kind,confidence,box):return MachLearnMatch(kind,confidence,Quad.from_rect(box))
    def test_missing_marker_uses_color(self):
        c=self.match('compass',.9,[80,200,180,300]);self.model._predict=lambda *a:[c]
        with patch('compass_color_fallback.detect_compass_marker',return_value=ColorMarker((125,244,136,255),'navpoint',.85)):
            r=self.model.model_predict(ModelType.Compass,self.im,'')
        self.assertEqual(len(r),2);self.assertEqual(r[1].class_name,'navpoint');self.assertLessEqual(r[1].match_pct,.79)
    def test_conflict_requires_hold(self):
        c=self.match('compass',.9,[80,200,180,300]);n=self.match('navpoint',.8,[125,244,136,255]);self.model._predict=lambda *a:[c,n]
        with patch('compass_color_fallback.detect_compass_marker',return_value=ColorMarker((125,244,136,255),'navpoint-behind',.8)):
            r=self.model.model_predict(ModelType.Compass,self.im,'')
        self.assertEqual(r,[c]);self.assertEqual(self.model._compass_pair_quality(r),0)
    def test_strong_agreement_retains_model(self):
        c=self.match('compass',.9,[80,200,180,300]);n=self.match('navpoint',.8,[125,244,136,255]);self.model._predict=lambda *a:[c,n]
        with patch('compass_color_fallback.detect_compass_marker',return_value=ColorMarker((125,244,136,255),'navpoint',.8)):
            r=self.model.model_predict(ModelType.Compass,self.im,'')
        self.assertEqual(r,[c,n])
    def test_clipped_ring_rejected(self):
        c=self.match('compass',.9,[0,200,80,300]);n=self.match('navpoint',.8,[33,244,44,255]);self.model._predict=lambda *a:[c,n]
        with patch('compass_color_fallback.detect_compass_marker',return_value=ColorMarker((33,244,44,255),'navpoint',.8)):
            r,_=self.model._complete_compass([c,n],self.im)
        self.assertEqual(r,[])
