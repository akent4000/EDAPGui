import hashlib,unittest
from unittest.mock import patch
import numpy as np
import cv2
from historical_station_bridge import HistoricalStationBridge
from historical_station_evidence import HistoricalStationProof
from game_hud_diagnostic import Window,TITLE
from trade_snapshot_adapter import Rejected
from test_historical_station_evidence import TestHistory,D,NAME,MID

class TestBridge(TestHistory):
    def setUp(self):
        super().setUp();self.bridge=HistoricalStationBridge();self.t=10
        self.frame=np.zeros((1600,2560,4),dtype=np.uint8);self.frame[0,0]=255
        self.w=Window(1,2,TITLE,'EliteDangerous64.exe',True,True,False,(0,0,2560,1600))
        self.rec['frame_id']=hashlib.sha256(cv2.cvtColor(self.frame,cv2.COLOR_BGRA2BGR).tobytes()).hexdigest()
    def prepare(self):
        return self.bridge.prepare(self.root,D,capture=lambda:(self.frame,10,self.w),window_reader=lambda:self.w,inspect=lambda *_:self.rec,ocr=None,clock=lambda:self.t)
    def consume(self):
        self.status(0);return self.bridge.consume(self.root,D,window_reader=lambda:self.w,clock=lambda:self.t)
    def test_exact_one_shot(self):
        self.assertEqual(self.prepare()['market_id'],MID);self.t=13
        self.assertIsInstance(self.consume(),HistoricalStationProof)
        with self.assertRaisesRegex(Rejected,'missing'):self.consume()
    def test_hash_mismatch(self):
        self.rec['frame_id']='a'*64
        with self.assertRaisesRegex(Rejected,'digest'):self.prepare()
        self.assertIsNone(self.bridge.pending)
    def test_late_capture(self):
        self.t=13
        with self.assertRaisesRegex(Rejected,'stale'):self.prepare()
    def test_expired_consumption_one_shot(self):
        self.prepare();self.t=26
        with self.assertRaisesRegex(Rejected,'expired'):self.consume()
        self.assertIsNone(self.bridge.pending)
    def test_wrong_game_instance(self):
        from dataclasses import replace
        self.prepare();self.w=replace(self.w,pid=99)
        with self.assertRaisesRegex(Rejected,'instance changed'):self.consume()
    def test_invalid_new_prepare_clears_previous(self):
        self.prepare();self.rec['frame_id']='a'*64
        with self.assertRaises(Rejected):self.prepare()
        self.assertIsNone(self.bridge.pending)

if __name__=='__main__':unittest.main()
