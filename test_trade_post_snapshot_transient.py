from datetime import datetime,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib,json,struct,zlib,unittest,os,time
from unittest.mock import patch
from dataclasses import replace
from trade_task_runtime import *


H=(1001,"Example Terminal","Example System")
def row(t,event,**d):
    return {"timestamp":datetime.fromtimestamp(t,timezone.utc).isoformat(),"event":event,**d}
def png(w,h):
    def chunk(t,x):return struct.pack(">I",len(x))+t+x+struct.pack(">I",zlib.crc32(t+x)&0xffffffff)
    return b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",w,h,8,2,0,0,0))+chunk(b"IDAT",zlib.compress((b"\x00"+b"\0"*w*3)*h))+chunk(b"IEND",b"")


class SyntheticFixture(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.journal=self.root/"Journal.2026-01-01T120000.01.log"
        self.now=100
        self.order=Order("synthetic-buy",H[2],H[1],H[0],"buy","waterpurifiers",784,212,166208,1000000)
        self.append(row(90,"LoadGame",ShipID=6))
        self.append(row(91,"Loadout",ShipID=6,CargoCapacity=784))
        self.append(row(92,"Docked",MarketID=H[0],StationName=H[1],StarSystem=H[2]))
        self.append(row(100,"Market",MarketID=H[0],StationName=H[1],StarSystem=H[2]))
        self.write("Market.json",row(100,"Market",MarketID=H[0],StationName=H[1],StarSystem=H[2],
                    Items=[{"Name":"$waterpurifiers_name;","BuyPrice":212,"SellPrice":0,"Stock":1000,"Demand":0}]))
        self.write("Status.json",row(100,"Status",Flags=1,GuiFocus=5,Cargo=0,Balance=10000000))
        self.write("Cargo.json",row(99,"Cargo",Vessel="Ship",Count=0,Inventory=[]))
        self.fixture=ScreenshotFixture(png(200,100),100,1234,200,100)
        self.reader=SnapshotReader(self.root)
        self.store=TradeStore(self.root/"trade.json")
        self.runtime=TradeRuntime(self.reader,self.store,dialog_verifier=self.verify,
                                  foreground_verifier=self.foreground,clock=lambda:self.now)

    def tearDown(self):self.tmp.cleanup()
    def append(self,data):
        with self.journal.open("ab") as f:f.write((json.dumps(data)+"\n").encode())
    def write(self,name,data):(self.root/name).write_text(json.dumps(data),encoding="utf-8")
    def verify(self,fixture):
        # This is explicitly a synthetic callback. It does not recognize pixels.
        return DialogProof(fixture.digest,fixture.window_id,fixture.captured_at,
            "EliteDangerous64.exe",True,True,H[0],H[1],H[2],"buy","waterpurifiers",784,212,166208)
    def foreground(self):return ForegroundProof(1234,"EliteDangerous64.exe",True,self.now)
    def commit_event(self):
        self.append(row(101,"MarketBuy",MarketID=H[0],Type="waterpurifiers",Count=784,BuyPrice=212,TotalCost=166208))
        self.write("Status.json",row(102,"Status",Flags=1,Cargo=784,Balance=10000000-166208))
        self.write("Cargo.json",row(101,"Cargo",Vessel="Ship",Count=784,Inventory=[{"Name":"waterpurifiers","Count":784,"Stolen":0}]))
        self.now=102

class PostRace(SyntheticFixture):
    def test_recent_malformed_status_wait_then_receipt(self):
        calls=[]
        self.runtime.prepare(self.order,self.fixture); self.runtime.submit_once(self.fixture,lambda x:calls.append(x))
        self.commit_event(); f=self.root/"Status.json"; good=f.read_bytes(); f.write_bytes(b'{')
        with patch("time.time",return_value=f.stat().st_mtime+.10):
            pending=self.runtime.observe_once()
            self.assertEqual(pending.task.phase,Phase.WAITING)
            self.assertIn(pending.task.token,pending.consumed_tokens)
        with self.assertRaises(Rejected):
            self.runtime.submit_once(self.fixture,lambda x:calls.append(x))
        f.write_bytes(good)
        self.assertEqual(self.runtime.observe_once().task.phase,Phase.COMMITTED)
        self.assertEqual(len(calls),1)

    def test_old_corrupt_status_blocks(self):
        self.runtime.prepare(self.order,self.fixture);self.runtime.submit_once(self.fixture,lambda _:None)
        f=self.root/"Status.json";f.write_bytes(b'{');old=time.time()-15;os.utime(f,(old,old))
        self.assertEqual(self.runtime.observe_once().task.phase,Phase.BLOCKED)

    def test_recent_cargo_wait_budget_expires(self):
        self.runtime.prepare(self.order,self.fixture,max_polls=1);self.runtime.submit_once(self.fixture,lambda _:None)
        f=self.root/"Cargo.json";f.write_bytes(b'{')
        with patch("time.time",return_value=f.stat().st_mtime+.10):
            self.assertEqual(self.runtime.observe_once().task.phase,Phase.WAITING)
            self.assertEqual(self.runtime.observe_once().task.phase,Phase.BLOCKED)

    def test_recent_cargo_wait_then_deadline(self):
        self.runtime.prepare(self.order,self.fixture,timeout=5);self.runtime.submit_once(self.fixture,lambda _:None)
        f=self.root/"Cargo.json";f.write_bytes(b'{')
        with patch("time.time",return_value=f.stat().st_mtime+.10):
            self.assertEqual(self.runtime.observe_once().task.phase,Phase.WAITING)
            self.now=106
            self.assertEqual(self.runtime.observe_once().task.phase,Phase.BLOCKED)

if __name__=="__main__":
    unittest.main()
