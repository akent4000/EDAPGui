import json,tempfile,unittest
from dataclasses import replace
from pathlib import Path
import numpy as np
from station_service_runtime import *
from trade_snapshot_adapter import initial_cursor
from station_service_recognition import REFUEL_LABEL,REPAIR_LABEL,RESTOCK_LABEL

S=Station("Pegasi Sector ID-G a12-3","Havilland's Inheritance",4262249475);ADDR=58129697753944;B=215329149
DOCK={"timestamp":"2026-12-27T19:22:37Z","event":"Docked","StationName":S.name,"StarSystem":S.system,"SystemAddress":ADDR,"MarketID":S.market_id,"Taxi":False,"Multicrew":False,"StationServices":["refuel","repair","rearm"]}
W=Window(11,99,"Elite - Dangerous (CLIENT)","EliteDangerous64.exe",True,True,False,(0,0,2560,1600))

class TestRuntime(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.file=self.root/"Journal.20261227.01.log";self.add(DOCK)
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
        self.add({"timestamp":"2026-12-27T19:43:36Z","event":kind,"Cost":cost,**(extra or {})});self.status["Balance"]=balance
    def buy(self):
        p=self.runtime.preview();return self.runtime.execute_one(p,approved=True,send_select=self.select,persist_checkpoint=self.checkpoints.append)
    def test_preview_is_read_only(self):
        p=self.runtime.preview();self.assertEqual(p.cost,224);self.assertEqual(self.calls,[]);self.assertEqual(self.runtime.gate.phase,Phase.READY)
    def test_actual_historical_sequence(self):
        for action,cost,event,bal,extra in [("refuel",224,"RefuelAll",215328925,{"Amount":4.463666}),("repair",11022,"RepairAll",215317904,{}),("restock",25,"BuyAmmo",215317879,{})]:
            self.action=action;self.cost=cost;self.assertTrue(self.buy()["sent"]);self.assertEqual(self.checkpoints[-1]["pending"]["state"],"pending_dispatch")
            self.event(event,cost,bal,extra);self.now+=.2;self.runtime.poll(persist_checkpoint=self.checkpoints.append)
        self.assertEqual(self.runtime.gate.phase,Phase.COMPLETE);self.assertEqual(self.runtime.gate.total,11271);self.assertEqual(self.runtime.gate.actual_total,11270);self.assertEqual(len(self.calls),3)
    def test_no_implicit_input(self):
        p=self.runtime.preview()
        with self.assertRaises(RuntimeBlocked):self.runtime.execute_one(p,persist_checkpoint=self.checkpoints.append,send_select=self.select)
        self.assertEqual(self.calls,[])
    def test_changed_quote(self):
        p=self.runtime.preview();self.cost=225
        with self.assertRaises(RuntimeBlocked):self.runtime.execute_one(p,approved=True,send_select=self.select,persist_checkpoint=self.checkpoints.append)
        self.assertEqual(self.calls,[])
    def test_stale_preview(self):
        p=self.runtime.preview();self.now+=3
        with self.assertRaises(RuntimeBlocked):self.runtime.execute_one(p,approved=True,send_select=self.select,persist_checkpoint=self.checkpoints.append)
    def test_focus_lost(self):
        p=self.runtime.preview();self.window=replace(W,foreground=False)
        with self.assertRaises(RuntimeBlocked):self.runtime.execute_one(p,approved=True,send_select=self.select,persist_checkpoint=self.checkpoints.append)
        self.assertEqual(self.calls,[])
    def test_checkpoint_before_input(self):
        def fail(_):raise RuntimeError("cannot persist")
        p=self.runtime.preview()
        with self.assertRaises(RuntimeBlocked):self.runtime.execute_one(p,approved=True,send_select=self.select,persist_checkpoint=fail)
        self.assertEqual(self.calls,[])
    def test_slow_checkpoint_no_input(self):
        p=self.runtime.preview()
        def slow(_):self.now+=2
        with self.assertRaises(RuntimeBlocked):self.runtime.execute_one(p,approved=True,send_select=self.select,persist_checkpoint=slow)
        self.assertEqual(self.calls,[])
    def test_callback_failure_uncertain(self):
        p=self.runtime.preview()
        def fail():self.calls.append("select");raise RuntimeError("unknown")
        with self.assertRaises(RuntimeBlocked):self.runtime.execute_one(p,approved=True,send_select=fail,persist_checkpoint=self.checkpoints.append)
        self.assertTrue(self.runtime.uncertain);self.assertEqual(len(self.calls),1)
        with self.assertRaises(RuntimeBlocked):self.runtime.preview()
    def test_no_duplicate_while_pending(self):
        self.buy()
        with self.assertRaises(RuntimeBlocked):self.runtime.preview()
        self.assertEqual(len(self.calls),1)
    def test_wrong_service_event_uncertain(self):
        self.buy();self.event("RestockVehicle",224,B-224);self.now+=1
        self.runtime.poll(persist_checkpoint=self.checkpoints.append);self.assertTrue(self.runtime.uncertain)
    def test_journal_pending_blocks(self):
        with self.file.open("ab") as f:f.write(b'{')
        with self.assertRaises(RuntimeBlocked):self.runtime.preview()
        self.assertEqual(self.calls,[])
    def test_full_noop_requires_independent_same_frame_proof(self):
        self.full=True
        with self.assertRaises(RuntimeBlocked):self.runtime.preview()
        proof=lambda img,action:FullProof(action,0,Text(FULL_LABELS["refuel"],.99),frame_digest(img),True,True)
        self.runtime=self.make(full_detector=proof);p=self.runtime.preview();self.assertTrue(p.already_full)
        r=self.runtime.execute_one(p,approved=True,persist_checkpoint=self.checkpoints.append);self.assertFalse(r["sent"]);self.assertEqual(self.calls,[]);self.assertEqual(self.runtime.gate.results["refuel"]["cost"],0)
    def test_conflicting_payable_quote_cannot_be_full(self):
        proof=lambda img,action:FullProof(action,0,Text(FULL_LABELS["refuel"],.99),frame_digest(img),True,True)
        self.runtime=self.make(full_detector=proof,recognizer=lambda *a:{"verified":False,"quote_candidate":{"label":"refuel","cost":224}})
        with self.assertRaisesRegex(RuntimeBlocked,"conflicting_payable_quote"):self.runtime.preview()
    def test_full_wrong_frame_rejected(self):
        self.full=True;self.runtime=self.make(full_detector=lambda img,action:FullProof(action,0,Text(FULL_LABELS["refuel"],.99),"bad",True,True))
        with self.assertRaises(RuntimeBlocked):self.runtime.preview()
    def test_budget(self):
        self.runtime=self.make(budget=200)
        with self.assertRaises(RuntimeBlocked):self.runtime.preview()
    def test_exact_dock_checkpoint(self):
        with self.assertRaises(ValueError):ServiceRuntime(S,ADDR,replace(self.record,data=dict(DOCK,MarketID=1)),self.cursor,B,capture=None,foreground_reader=None,status_reader=None,journal_reader=None)
    def test_timeout_uncertain(self):
        self.buy();self.now+=11;self.runtime.poll(persist_checkpoint=self.checkpoints.append);self.assertTrue(self.runtime.uncertain)
    def test_unrelated_event_changes_approved_cursor(self):
        p=self.runtime.preview();self.add({"timestamp":"2026-12-27T19:23:00Z","event":"ReceiveText"})
        with self.assertRaises(RuntimeBlocked):self.runtime.execute_one(p,approved=True,send_select=self.select,persist_checkpoint=self.checkpoints.append)
        self.assertEqual(self.calls,[])


class TestDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.file=self.root/"Journal.20261227.01.log"
        from trade_snapshot_adapter import timestamp
        self.wall=timestamp(DOCK["timestamp"])+10
    def tearDown(self):self.tmp.cleanup()
    def add(self,event):
        with self.file.open("a",encoding="utf-8") as f:f.write(json.dumps(event)+"\n")
    def test_exact_checkpoint_and_tail(self):
        self.add(DOCK);self.add({"timestamp":"2026-12-27T19:22:38Z","event":"Music"})
        r,c=discover_docked_checkpoint(self.root,S,ADDR,now_utc=self.wall)
        b=read_events(self.root,c);self.assertEqual(r.sequence,1);self.assertEqual([x.data["event"] for x in b.records],["Music"])
    def test_location_docked_only_rejected(self):
        self.add(dict(DOCK,event="Location",Docked=True))
        with self.assertRaisesRegex(RuntimeBlocked,"location_docked_only"):discover_docked_checkpoint(self.root,S,ADDR,now_utc=self.wall)
    def test_new_session_not_old_dock(self):
        self.add(DOCK);self.add({"timestamp":"2026-12-27T19:22:38Z","event":"LoadGame"});self.add(dict(DOCK,event="Location",Docked=True))
        with self.assertRaisesRegex(RuntimeBlocked,"location_docked_only"):discover_docked_checkpoint(self.root,S,ADDR,now_utc=self.wall)
    def test_already_serviced_not_replayed(self):
        self.add(DOCK);self.add({"timestamp":"2026-12-27T19:22:38Z","event":"RefuelAll","Cost":224,"Amount":4.46})
        with self.assertRaisesRegex(RuntimeBlocked,"post_dock_transaction"):discover_docked_checkpoint(self.root,S,ADDR,now_utc=self.wall)
    def test_stale(self):
        self.add(DOCK)
        with self.assertRaisesRegex(RuntimeBlocked,"docked_checkpoint_stale"):discover_docked_checkpoint(self.root,S,ADDR,now_utc=self.wall+1801)
    def test_partial(self):
        self.add(DOCK)
        with self.file.open("ab") as f:f.write(b'{')
        with self.assertRaisesRegex(RuntimeBlocked,"journal_not_complete"):discover_docked_checkpoint(self.root,S,ADDR,now_utc=self.wall)
if __name__=="__main__":unittest.main()
