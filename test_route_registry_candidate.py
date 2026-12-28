import tempfile,unittest,threading
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
from route_registry_candidate import Registry,Migration
from trade_snapshot_adapter import Rejected,Cursor,Record,Batch,JournalState
from trade_task_runtime import TradeStore,TradeRuntime,ScreenshotFixture,DialogProof,ForegroundProof
from trade_task_orchestrator import prepare,claim,observe,Phase,Order,Preview,Evidence
from datetime import datetime,timezone
import struct,zlib
from windows_quantity_adapter import PendingGuard,AdapterBlocked

# Fully synthetic, standalone records: no dependency on another test module.
MARKET=123
SYSTEM="Synthetic System"
STATION="Synthetic Station"
FILE="Journal.synthetic.log"
def row(t,event,**values):
    return {"timestamp":datetime.fromtimestamp(t,timezone.utc).isoformat(),"event":event,**values}
def fixture(order_id="order1"):
    order=Order(order_id,SYSTEM,STATION,MARKET,"buy","waterpurifiers",10,20,200,100)
    dock=Record(FILE,0,1,row(90,"Docked",MarketID=MARKET,StationName=STATION,StarSystem=SYSTEM))
    opened=Record(FILE,100,2,row(100,"Market",MarketID=MARKET,StationName=STATION,StarSystem=SYSTEM))
    ctx=JournalState(MARKET,True,20,6,2,100)
    cursor=Cursor(FILE,200,2,"fake-anchor")
    mq=row(100,"Market",MarketID=MARKET,StationName=STATION,StarSystem=SYSTEM,
           Items=[{"Name":"waterpurifiers","BuyPrice":20,"SellPrice":0,"Stock":50,"Demand":0}])
    cargo=row(99,"Cargo",Vessel="Ship",Count=0,Inventory=[])
    status=row(100,"Status",Flags=1,GuiFocus=5,Cargo=0,Balance=2000)
    preview=Preview("fake",100,MARKET,"buy","waterpurifiers",10,20,200,True,True)
    return order,Evidence(mq,status,cargo,ctx,cursor,dock,opened,preview)
def prepared(order_id="order1"):
    o,e=fixture(order_id)
    return prepare(o,e,100),e
def issued(t,e):return claim(t,e,100)
def after(t):
    rec=Record(FILE,200,3,row(101,"MarketBuy",MarketID=MARKET,Type="waterpurifiers",Count=10,BuyPrice=20,TotalCost=200))
    batch=Batch((rec,),Cursor(FILE,300,3,"fake-after"))
    status=row(102,"Status",Flags=1,Cargo=10,Balance=1800)
    cargo=row(101,"Cargo",Vessel="Ship",Count=10,Inventory=[{"Name":"waterpurifiers","Count":10,"Stolen":0}])
    return batch,status,cargo
def committed(t):return observe(t,*after(t),102)
def png(w,h):
    def chunk(t,x):return struct.pack(">I",len(x))+t+x+struct.pack(">I",zlib.crc32(t+x)&0xffffffff)
    return b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",w,h,8,2,0,0,0))+chunk(b"IDAT",zlib.compress((b"\x00"+b"\0"*w*3)*h))+chunk(b"IEND",b"")

class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name);(self.root/"ledgers").mkdir()
        self.r=Registry(self.root)
    def tearDown(self):self.temp.cleanup()
    def migrate(self,**changes):
        proof=Migration(self.r.current_generation(),self.r.inspect(),True,True,True,True)
        return self.r.reconcile(replace(proof,**changes))
    def ready(self):
        self.r.initialize();self.migrate()
        return self.r.open_route("route1","a"*64,0,"b"*64)
    def write_committed(self,name="prior.json",order_id="prior"):
        t,e=prepared(order_id);i=issued(t,e);c=committed(i);s=TradeStore(self.root/"ledgers"/name)
        l=s.create(t);l=s.cas(l,i);s.cas(l,c)
    def complete(self,o):
        t,e=prepared();st=self.r.store(o,"order.json",0,"b"*64)
        l=st.create(t);i=issued(t,e);l=st.cas(l,i);c=committed(i);l=st.cas(l,c)
        self.assertEqual(l.task.phase,Phase.COMMITTED)
        return t
    def test_absence_and_empty_not_authority(self):
        with self.assertRaises(Rejected):self.r.open_route("r","a"*64,0,"b"*64)
        self.r.initialize()
        with self.assertRaises(Rejected):self.r.open_route("r","a"*64,0,"b"*64)
        with self.assertRaises(Rejected):self.migrate(complete_universe=False)
    def test_migration_accepts_only_exact_committed_roster(self):
        self.write_committed()
        self.r.initialize()
        with self.assertRaises(Rejected):self.migrate(entries=())
        self.migrate()
        o=self.r.open_route("r","a"*64,0,"b"*64)
        lease=self.r.begin_review(o)
        guard=PendingGuard(self.r.ledgers,lambda:self.r.authority(lease))
        proof,identities=guard.snapshot()
        self.assertEqual(proof.checkpoints,("prior.json",));self.assertEqual(len(identities),1)
        self.assertFalse(lease.authorizes_input)
    def test_unsettled_existing_checkpoint_rejected(self):
        t,e=prepared();TradeStore(self.r.ledgers/"prior.json").create(t)
        self.r.initialize()
        with self.assertRaises(Rejected):self.migrate()
    def test_route_single_owner_and_replayed_id(self):
        o=self.ready()
        with self.assertRaises(Rejected):self.r.open_route("r2","a"*64,0,"b"*64)
        self.r.close_route(o,worker_idle=True,route_reconciled=True)
        with self.assertRaises(Rejected):self.r.open_route("route1","a"*64,0,"b"*64)
    def test_review_excludes_new_orders_and_other_route(self):
        o=self.ready();lease=self.r.begin_review(o);t,e=prepared()
        with self.assertRaises(Rejected):self.r.store(o,"order.json",0,"b"*64).create(t)
        with self.assertRaises(Rejected):self.r.open_route("r2","a"*64,0,"b"*64)
        with self.assertRaises(Rejected):self.r.begin_review(o)
        self.r.end_review(lease)
        with self.assertRaises(Rejected):self.r.authority(lease)
    def test_active_order_excludes_review_and_second_order(self):
        o=self.ready();t,e=prepared();st=self.r.store(o,"one.json",0,"b"*64);l=st.create(t)
        self.assertEqual(st.load(),l)
        with self.assertRaises(Rejected):self.r.begin_review(o)
        t2,e2=prepared("two")
        with self.assertRaises(Rejected):self.r.store(o,"two.json",0,"b"*64).create(t2)
    def test_commit_and_route_generation_required_before_review_or_next_order(self):
        o=self.ready();t=self.complete(o)
        with self.assertRaises(Rejected):self.r.begin_review(o)
        with self.assertRaises(Rejected):self.r.store(o,"new.json",0,"b"*64).create(prepared("new")[0])
        self.r.advance_route(o,0,"b"*64,1,"c"*64)
        lease=self.r.begin_review(o)
        self.assertEqual(self.r.authority(lease).checkpoints,("order.json",))
        self.r.end_review(lease)
        with self.assertRaises(Rejected):self.r.store(o,"different.json",1,"c"*64).create(t)
        self.assertEqual(self.r.store(o,"next.json",1,"c"*64).create(prepared("order2")[0]).task.phase,Phase.PREPARED)
    def test_stale_cas_denied(self):
        o=self.ready();t,e=prepared();st=self.r.store(o,"one.json",0,"b"*64);l=st.create(t)
        i=issued(t,e);st.cas(l,i)
        with self.assertRaises(Rejected):st.cas(l,i)
    def test_crash_after_manifest_intent_never_auto_replay(self):
        o=self.ready();t,e=prepared();st=self.r.store(o,"one.json",0,"b"*64)
        with patch.object(TradeStore,"create",side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):st.create(t)
        with self.assertRaises(Rejected):st.create(t)
        with self.assertRaises(Rejected):self.r.begin_review(o)
        with self.assertRaises(Rejected):self.migrate()
        with self.assertRaisesRegex(Rejected,"active/write-intent ledger missing"):
            self.migrate(prior_route_owner=o.nonce)
        with self.assertRaises(Rejected):self.r.open_route("r2","e"*64,0,"d"*64)
    def test_unexpected_file_or_stale_lock_denies_authority(self):
        o=self.ready();lease=self.r.begin_review(o)
        (self.r.ledgers/"unknown.lock").write_text("stale")
        with self.assertRaises(Rejected):self.r.authority(lease)
        self.assertTrue((self.r.ledgers/"unknown.lock").exists())
    def test_noncooperating_committed_file_mutation_denied(self):
        self.write_committed();self.r.initialize();self.migrate()
        o=self.r.open_route("r","a"*64,0,"b"*64);lease=self.r.begin_review(o)
        p=self.r.ledgers/"prior.json";p.write_bytes(p.read_bytes()+b" ")
        with self.assertRaises(Rejected):self.r.authority(lease)
    def test_registry_lock_stale_blocks_all_writers_and_review(self):
        o=self.ready();self.r.lock.write_text("stale")
        with self.assertRaises(Rejected):self.r.begin_review(o)
        self.assertTrue(self.r.lock.exists())
    def test_two_concurrent_orders_only_one_reserves(self):
        o=self.ready();t1,e1=prepared("a");t2,e2=prepared("b")
        barrier=threading.Barrier(3);results=[]
        def race(n,t):
            barrier.wait()
            try:self.r.store(o,n+".json",0,"b"*64).create(t);results.append(True)
            except Rejected:results.append(False)
        a=threading.Thread(target=race,args=("a",t1));b=threading.Thread(target=race,args=("b",t2))
        a.start();b.start();barrier.wait();a.join();b.join()
        self.assertEqual(sorted(results),[False,True]);self.assertEqual(len(self.r.inspect()),1)
    def test_restart_review_not_released_automatically(self):
        o=self.ready();lease=self.r.begin_review(o)
        another=Registry(self.root)
        with self.assertRaises(Rejected):another.begin_review(o)
        with self.assertRaises(Rejected):self.migrate(prior_route_owner=o.nonce)
        with self.assertRaises(Rejected):another.authority(lease)
        with self.assertRaises(Rejected):another.end_review(lease)
        proof=Migration(another.current_generation(),another.inspect(),True,True,True,True,o.nonce,lease.lease_id)
        another.reconcile(proof)
        new_owner=another.open_route("new-route","a"*64,0,"b"*64)
        self.assertTrue(another.authority(another.begin_review(new_owner)).exclusive_review)
    def test_actual_trade_runtime_wrapper_fake_callback(self):
        o=self.ready();order,e=fixture("runtime-synthetic")
        st=self.r.store(o,"runtime-order.json",0,"b"*64)
        now=[100.];shot=ScreenshotFixture(png(200,100),100,12,200,100)
        class Reader:
            def evidence(self,preview):return replace(e,preview=preview)
            def post(self,baseline):return after(st.load().task)
        def verify(f):
            return DialogProof(f.digest,f.window_id,f.captured_at,"EliteDangerous64.exe",
                               True,True,MARKET,STATION,SYSTEM,"buy","waterpurifiers",10,20,200)
        runtime=TradeRuntime(Reader(),st,dialog_verifier=verify,
                             foreground_verifier=lambda:ForegroundProof(12,"EliteDangerous64.exe",True,now[0]),clock=lambda:now[0])
        runtime.prepare(order,shot);calls=[]
        def fake_submit(permit):
            calls.append(permit.order_id)
            with self.assertRaises(Rejected):self.r.begin_review(o)
        runtime.submit_once(shot,fake_submit)
        self.assertEqual(calls,[order.order_id]);now[0]=102.
        self.assertEqual(runtime.observe_once().task.phase,Phase.COMMITTED)
        self.r.advance_route(o,0,"b"*64,1,"c"*64)
        self.assertEqual(self.r.authority(self.r.begin_review(o)).checkpoints,("runtime-order.json",))
    def test_duplicate_committed_event_distinct_orders_and_tokens_denied(self):
        self.write_committed("a.json","a")
        self.write_committed("b.json","b")
        a=TradeStore(self.r.ledgers/"a.json").load().task
        b=TradeStore(self.r.ledgers/"b.json").load().task
        self.assertNotEqual(a.order.order_id,b.order.order_id);self.assertNotEqual(a.token,b.token)
        self.assertEqual(a.event_id,b.event_id)
        self.r.initialize()
        with self.assertRaisesRegex(Rejected,"duplicate.*committed event"):self.r.inspect()
        with self.assertRaisesRegex(Rejected,"duplicate.*committed event"):self.migrate()
    def test_duplicate_event_during_finish_leaves_write_intent(self):
        self.write_committed("prior.json","prior")
        self.r.initialize();self.migrate();o=self.r.open_route("new","a"*64,0,"b"*64)
        t,e=prepared("different");store=self.r.store(o,"new.json",0,"b"*64);l=store.create(t)
        i=issued(t,e);l=store.cas(l,i)
        with self.assertRaisesRegex(Rejected,"duplicate.*committed event"):store.cas(l,committed(i))
        with self.assertRaises(Rejected):self.r.begin_review(o)
        self.assertTrue((self.r.ledgers/"prior.json").exists())
    def test_hidden_extra_seen_events_rejected(self):
        import json
        self.write_committed()
        p=self.r.ledgers/"prior.json";v=json.loads(p.read_text())
        v["seen_events"].append("different-hidden-event")
        p.write_text(json.dumps(v))
        self.r.initialize()
        with self.assertRaisesRegex(Rejected,"extra token/event history"):self.r.inspect()
    def test_invalid_review_arg_rejects_cleanly(self):
        o=self.ready();lease=self.r.begin_review(o)
        for bad in (None,{},object(),replace(lease,lease_id="bad")):
            with self.assertRaises(Rejected):self.r.authority(bad)
            with self.assertRaises(Rejected):self.r.end_review(bad)
        self.assertTrue(self.r.authority(lease).exclusive_review)
    def test_wrong_owner_and_route_cas(self):
        o=self.ready()
        with self.assertRaises(Rejected):self.r.begin_review(replace(o,nonce="f"*32))
        with self.assertRaises(Rejected):self.r.advance_route(o,0,"c"*64,1,"d"*64)
if __name__=="__main__":unittest.main()
