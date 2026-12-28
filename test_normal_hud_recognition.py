import unittest
from dataclasses import replace
import cv2,numpy as np
from normal_hud_recognition import *
T="Havilland's Inheritance"; SYS="Pegasi Sector ID-G a12-3"; ADDR=58129697753944; MID=4262249475
C=NormalContext(SYS,ADDR,T,MID,{"Flags":MAIN,"GuiFocus":0,"Destination_System":ADDR,"Destination_Name":T},{"status":"in_space","cur_star_system":SYS},{"event":"SupercruiseDestinationDrop","MarketID":MID,"Threat":0,"Type":T},{"event":"SupercruiseExit","SystemAddress":ADDR,"StarSystem":SYS,"BodyType":"Station","Body":T,"Taxi":False,"Multicrew":False},True,True,10)
N=Text(T,.99); D=Text("8,92KM",.89); S=Text("0",.96)
class FakeOCR:
    def image_ocr(self,img,name):return [{"rec_texts":["Inheritance","Havilland's"],"rec_scores":[.99,.98],"rec_boxes":[[102,10,200,40],[5,18,95,48]]}],[]
class TestNormalHUD(unittest.TestCase):
    def test_exact_context(self):self.assertTrue(context_ok(C,10.5))
    def test_context_negatives(self):
        for c in [replace(C,foreground=False),replace(C,journal_sequence_verified=False),replace(C,captured_at=5),replace(C,status=dict(C.status,Flags=MAIN|(1<<4))),replace(C,status=dict(C.status,Destination_Name="Witt Town")),replace(C,exit=dict(C.exit,BodyType="Planet")),replace(C,drop=dict(C.drop,MarketID=1))]:self.assertFalse(context_ok(c,10.5))
    def test_consensus(self):
        r=combine(T,N,N,D,Text("8,92\u043a\u043c",.99),S,True);self.assertTrue(r["verified"]);self.assertEqual(r["distance_km"],8.92);self.assertEqual(r["speed_mps"],0)
    def test_distance_disagreement(self):self.assertFalse(combine(T,N,N,D,Text("8,82KM",.99),S,True)["verified"])
    def test_speed_requires_context(self):self.assertIsNone(combine(T,N,N,D,D,S,False)["speed_mps"])
    def test_wrong_name(self):self.assertFalse(combine(T,N,Text("Witt Town",.99),D,D,S,True)["verified"])
    def test_low_confidence(self):self.assertFalse(combine(T,N,N,D,D,Text("0",.4),True)["verified"])
    def test_ambiguous_quantities(self):
        for text in ("953cB.C","> 1,01MM","8,92","8,92k\u043c","3:30"):
            self.assertIsNone(quantity_km(Text(text,.99)))
        for text in ("35 km/s","0 m/s","3:30","O","35.0"):
            self.assertIsNone(bare_speed(Text(text,.99)))
    def test_sort_left_name_by_geometry(self):self.assertEqual(read_left_name(FakeOCR(),np.zeros((20,40,3),np.uint8)).text,T)
    def test_wrong_layout(self):self.assertFalse(inspect(np.zeros((1080,1920,3),np.uint8),None,T)["verified"])

if __name__=="__main__":unittest.main()
