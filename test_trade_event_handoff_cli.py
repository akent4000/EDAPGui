"""Synthetic journal/window/clock/reader test, sixth trade facts from actual receipts."""
import unittest
from dataclasses import replace
from datetime import datetime,timezone
from trade_snapshot_adapter import Record,Cursor,Batch,timestamp
from trade_event_handoff_cli import collect,Scope,Line,ADDRESS
from type9_mixed_fill_planner import HAV,WITT
from game_hud_diagnostic import Window
from jump_runtime_adapter import TransientSnapshot
from EDAP_data import FlagsInMainShip,FlagsDocked

def fixture():
    rr=[]
    def add(t,e,**d):
        i=len(rr)+1;rr.append(Record("fixture",i*100,i,
            dict(timestamp="2026-12-28T"+t+"Z",event=e,**d)))
    def dock(t,m):add(t,"Docked",MarketID=m.market,StationName=m.station,StarSystem=m.system,SystemAddress=ADDRESS)
    def market(t,m):add(t,"Market",MarketID=m.market,StationName=m.station,StarSystem=m.system)
    def cargo(t,n):add(t,"Cargo",Vessel="Ship",Count=n)
    dock("03:35:05",HAV);add("03:35:06","Loadout",Ship="type9",ShipID=6,CargoCapacity=784)
    market("03:41:12",HAV)
    add("03:42:10","MarketBuy",MarketID=HAV.market,Type="gold",Count=370,BuyPrice=5025,TotalCost=1859250)
    cargo("03:42:13",370)
    add("03:43:27","MarketBuy",MarketID=HAV.market,Type="silver",Count=414,BuyPrice=4194,TotalCost=1736316)
    cargo("03:43:29",784)
    add("03:44:00","Undocked",MarketID=HAV.market,StationName=HAV.station)
    dock("04:07:44",WITT);add("04:08:32","RefuelAll",Cost=21,Amount=.402664)
    market("04:09:20",WITT)
    add("04:10:50","MarketSell",MarketID=WITT.market,Type="gold",Count=370,SellPrice=50635,TotalSale=18734950,AvgPricePaid=5025)
    cargo("04:10:53",414)
    add("04:11:46","MarketSell",MarketID=WITT.market,Type="silver",Count=414,SellPrice=40208,TotalSale=16646112,AvgPricePaid=4194)
    cargo("04:11:49",0)
    c=Cursor("fixture",1600,len(rr),"fake")
    batch=Batch(tuple(rr),c)
    scope=Scope("sixth-sale",rr[3].identity,368321669,"sell",(Line("gold",370,50635),Line("silver",414,40208)),1000000)
    w=Window(11,22,"Elite - Dangerous (CLIENT)","EliteDangerous64.exe",True,True,False,(0,0,2560,1600))
    now=timestamp("2026-12-28T04:11:50Z")
    status=dict(event="Status",timestamp="2026-12-28T04:11:50Z",Flags=FlagsDocked|FlagsInMainShip,Flags2=0,
                GuiFocus=5,Cargo=0,Balance=400107144,Destination={})
    cargo_data=dict(event="Cargo",timestamp="2026-12-28T04:11:49Z",Vessel="Ship",Count=0,Inventory=[])
    market_data=dict(rr[10].data,Items=[])
    nonce="a"*32
    idle=dict(game_foreground=True,running=False,other_assists=False,mode=None,ship_cached="type9",
              cargo_capacity_cached=784,flags=status["Flags"],flags2=0,gui_focus=5,destination={},balance=400107144,cargo=0)
    response=dict(version=1,nonce=nonce,ok=True,result=idle,error=None)
    snapshots={"Status.json":(status,now),"Cargo.json":(cargo_data,now-1),"Market.json":(market_data,now-150)}
    opts=dict(query_idle=True,clock=lambda:now,mono=lambda:1.,window_reader=lambda:w,
              stable_read=lambda p:snapshots[p.name],events=lambda d,c,**k:batch if c.sequence==0 else Batch((),batch.cursor),
              start_cursor=lambda d:Cursor("fixture"),idle_reader=lambda:(nonce,response),expected_balance=400107144)
    return scope,opts,snapshots,response,batch

class HandoffCliTests(unittest.TestCase):
    def run_fixture(self,scope,opts):
        p=collect(scope,"not-read",**opts);self.assertFalse(p.authorizes_input);return p
    def test_exact_sixth_return(self):
        scope,opts,*_=fixture();r=self.run_fixture(scope,opts)
        self.assertEqual((r.state,r.next_station),("departure_preflight",HAV.station));self.assertTrue(r.token)
        self.assertTrue(r.receipt_identity.endswith(":1400:14"));self.assertTrue(r.cargo_ack_identity.endswith(":1500:15"))
    def test_no_query_no_mailbox(self):
        scope,opts,*_=fixture()
        def unexpected():raise AssertionError("mailbox not allowed")
        opts.update(query_idle=False,idle_reader=unexpected)
        self.assertEqual(self.run_fixture(scope,opts).state,"observe_only")
    def test_helper_running(self):
        scope,opts,_,response,_=fixture();response["result"]["running"]=True
        self.assertEqual(self.run_fixture(scope,opts).state,"wait_idle")
    def test_other_assist(self):
        scope,opts,_,response,_=fixture();response["result"]["other_assists"]=True
        self.assertEqual(self.run_fixture(scope,opts).state,"wait_idle")
    def test_wrong_address(self):
        scope,opts,_,_,b=fixture()
        rs=list(b.records);rs[8]=replace(rs[8],data={**rs[8].data,"SystemAddress":99})
        b=replace(b,records=tuple(rs));opts["events"]=lambda d,c,**k:b if not c.sequence else Batch((),b.cursor)
        self.assertEqual(self.run_fixture(scope,opts).state,"blocked")
    def test_status_mismatch(self):
        scope,opts,_,response,_=fixture();response["result"]["balance"]=1
        self.assertEqual(self.run_fixture(scope,opts).state,"blocked")
    def test_stale_status(self):
        scope,opts,snapshots,_,_=fixture();raw,_=snapshots["Status.json"]
        snapshots["Status.json"]=(raw,opts["clock"]()-30)
        self.assertEqual(self.run_fixture(scope,opts).state,"observe_only")
    def test_torn_status(self):
        scope,opts,*_=fixture()
        def torn(p):raise TransientSnapshot("torn fake")
        opts["stable_read"]=torn
        self.assertEqual(self.run_fixture(scope,opts).state,"observe_only")
    def test_tail_race(self):
        scope,opts,_,_,b=fixture()
        opts["events"]=lambda d,c,**k:b if not c.sequence else Batch((b.records[-1],),b.cursor)
        self.assertEqual(self.run_fixture(scope,opts).state,"observe_only")
    def test_mismatched_response_nonce(self):
        scope,opts,_,response,_=fixture();response["nonce"]="b"*32
        self.assertEqual(self.run_fixture(scope,opts).state,"blocked")
    def test_token_replay_no_new_proposal(self):
        scope,opts,*_=fixture();r=self.run_fixture(scope,opts)
        opts["consumed"]={r.token}
        self.assertEqual(self.run_fixture(scope,opts).state,"observe_only")
    def test_inflight_no_mailbox(self):
        scope,opts,*_=fixture();opts["inflight"]={"prior"}
        def unexpected():raise AssertionError("mailbox not allowed")
        opts["idle_reader"]=unexpected
        self.assertEqual(self.run_fixture(scope,opts).state,"wait_idle")
if __name__=="__main__":unittest.main()
