import json,tempfile,unittest
from dataclasses import replace
from pathlib import Path
import numpy as np
from station_service_runtime import *
from trade_snapshot_adapter import initial_cursor
from jump_runtime_adapter import TransientSnapshot,Rejected
from station_service_recognition import REFUEL_LABEL,REPAIR_LABEL,RESTOCK_LABEL

S=Station("Example System","Example Terminal",1001);ADDR=42;B=10000000
DOCK={"timestamp":"2026-01-01T10:00:00Z","event":"Docked","StationName":S.name,"StarSystem":S.system,"SystemAddress":ADDR,"MarketID":S.market_id,"Taxi":False,"Multicrew":False,"StationServices":["refuel","repair","rearm"]}
W=Window(11,99,"Elite - Dangerous (CLIENT)","EliteDangerous64.exe",True,True,False,(0,0,2560,1600))

class SyntheticService(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.file=self.root/"Journal.20260101.01.log";self.add(DOCK)
        batch=read_events(self.root,initial_cursor(self.root));self.record=batch.records[0];self.cursor=batch.cursor
        self.now=10.;self.window=W;self.calls=[];self.checkpoints=[];self.image=np.zeros((1600,2560,3),np.uint8)
        self.status={"Flags":DOCKED|MAIN,"GuiFocus":0,"Flags2":0,"Balance":B,"Destination":{"Name":S.name,"System":ADDR,"Body":21}}
        self.action="refuel";self.cost=224;self.full=False;self.runtime=self.make()
    def tearDown(self):self.tmp.cleanup()
    def add(self,event):
        with self.file.open("a",encoding="utf-8") as f:f.write(json.dumps(event)+"\n")
    def rec(self,img,ocr):
        if self.full:return {"verified":False}
        l,idx=VERIFIED_LABELS[self.action];return {"verified":True,"action":self.action,"highlight":idx,"cost":self.cost,"quote_candidate":{"label":normalized(l),"cost":self.cost}}
    def make(self,**kwargs):
        opts=dict(capture=lambda:(self.image,self.now,self.window),foreground_reader=lambda:self.window,status_reader=lambda:dict(self.status),journal_reader=lambda c:read_events(self.root,c),recognizer=self.rec,clock=lambda:self.now,allow_verified_repair_rounding=True);opts.update(kwargs)
        return ServiceRuntime(S,ADDR,self.record,self.cursor,B,**opts)
    def select(self):self.calls.append("select")
    def event(self,kind,cost,balance,extra=None):
        self.add({"timestamp":"2026-01-01T10:01:00Z","event":kind,"Cost":cost,**(extra or {})});self.status["Balance"]=balance
    def buy(self):
        p=self.runtime.preview();return self.runtime.execute_one(p,approved=True,send_select=self.select,persist_checkpoint=self.checkpoints.append)
class PendingRace(SyntheticService):
    def test_transient_wait_then_commit_refuel(self):
        self.buy(); self.event("RefuelAll",224,B-224,{"Amount":4.3}); self.now+=.2
        def torn():raise TransientSnapshot("synthetic")
        self.runtime.status_reader=torn
        res=self.runtime.poll(persist_checkpoint=self.checkpoints.append)
        self.assertFalse(res["uncertain"])
        self.assertEqual(self.runtime.gate.phase,Phase.WAIT_BALANCE)
        with self.assertRaises(RuntimeBlocked):self.runtime.preview()
        self.runtime.status_reader=lambda:dict(self.status)
        self.now+=.2
        res=self.runtime.poll(persist_checkpoint=self.checkpoints.append)
        self.assertEqual(self.runtime.gate.phase,Phase.READY)
        self.assertFalse(res["uncertain"])
        self.assertIsNone(self.runtime.pending)
        self.assertEqual(len(self.calls),1)

    def test_transient_deadline_is_terminal(self):
        self.buy(); self.now+=11
        def torn():raise TransientSnapshot("synthetic")
        self.runtime.status_reader=torn
        res=self.runtime.poll(persist_checkpoint=self.checkpoints.append)
        self.assertTrue(res["uncertain"])
        self.assertEqual(self.runtime.gate.phase,Phase.FAILED)
        self.assertEqual(len(self.calls),1)

    def test_transient_then_foreground_loss_is_terminal(self):
        self.buy(); self.now+=.1
        def torn():
            self.window=replace(W,foreground=False)
            raise TransientSnapshot("synthetic")
        self.runtime.status_reader=torn
        res=self.runtime.poll(persist_checkpoint=self.checkpoints.append)
        self.assertTrue(res["uncertain"])
        self.assertEqual(len(self.calls),1)

    def test_rejected_nontransient_is_terminal(self):
        self.buy(); self.now+=.1
        def torn():raise Rejected("old corrupt")
        self.runtime.status_reader=torn
        res=self.runtime.poll(persist_checkpoint=self.checkpoints.append)
        self.assertTrue(res["uncertain"])
        self.assertEqual(len(self.calls),1)

if __name__=="__main__":
    unittest.main()
