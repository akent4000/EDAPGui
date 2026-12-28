import unittest
from dataclasses import replace
from unittest.mock import patch
import cv2,numpy as np
import type6_normal_hud_recognition as m
from normal_hud_recognition import NormalContext,MAIN,Text
T='Hennepin Terminal';SYS='Anandini';ADDR=5581209342674;MID=3226702336
C=NormalContext(SYS,ADDR,T,MID,{'Flags':MAIN,'GuiFocus':0,'Destination_System':ADDR,'Destination_Name':T},{'status':'in_space','cur_star_system':SYS},{'event':'SupercruiseDestinationDrop','MarketID':MID,'Threat':0,'Type':T},{'event':'SupercruiseExit','SystemAddress':ADDR,'StarSystem':SYS,'BodyType':'Station','Body':T,'Taxi':False,'Multicrew':False},True,True,10)
class TestType6(unittest.TestCase):
 def setUp(self):self.img=np.zeros((1600,2560,3),np.uint8)
 def inspect(self,d=7.42,d2=None,s='0',ctx=C,name=T,confidence=.95):
  vals=[Text(T,.99),Text(name,.99),Text(f'{d:.2f}km',confidence),Text(f'{d if d2 is None else d2:.2f}km',.99),Text(s,.99)]
  with patch.object(m,'read',side_effect=vals):return m.inspect(self.img,None,T,ctx,10.5)
 def test_valid_distance_gate(self):self.assertTrue(self.inspect()['docking_distance_evidence'])
 def test_outside_range_negative(self):
  r=self.inspect(8.74);self.assertTrue(r['verified']);self.assertFalse(r['docking_distance_evidence'])
 def test_no_context(self):self.assertFalse(self.inspect(ctx=None)['docking_distance_evidence'])
 def test_wrong_target(self):self.assertFalse(self.inspect(name='Other')['verified'])
 def test_distance_disagreement(self):self.assertFalse(self.inspect(d2=7.49)['verified'])
 def test_low_confidence(self):self.assertFalse(self.inspect(confidence=.81)['verified'])
 def test_moving(self):self.assertFalse(self.inspect(s='35')['docking_distance_evidence'])
 def test_wrong_market(self):self.assertFalse(self.inspect(ctx=replace(C,drop=dict(C.drop,MarketID=42)))['verified'])
 def test_old_context(self):self.assertFalse(self.inspect(ctx=replace(C,captured_at=5))['verified'])
 def test_layout(self):self.assertFalse(m.inspect(np.zeros((10,20,3),np.uint8),None,T)['verified'])
if __name__=='__main__':unittest.main()
