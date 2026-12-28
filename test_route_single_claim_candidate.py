"""Synthetic public fixture replay plus actual Runtime/Registry, no real game."""
import tempfile,unittest,datetime,json
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
from route_single_claim_candidate import Bridge,Context,checkpoint_bytes,digest
from route_registry_candidate import Registry,Migration
from trade_task_runtime import ScreenshotFixture,DialogProof,ForegroundProof,Ledger
from trade_task_orchestrator import Phase as TradePhase
from route_task_orchestrator import Phase
from trade_snapshot_adapter import Batch,Record,Rejected
import test_route_task_orchestrator as route_tests
from test_route_registry_candidate import png

class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        (self.root/'ledgers').mkdir();self.reg=Registry(self.root);self.reg.initialize()
        self.reg.reconcile(Migration(self.reg.current_generation(),self.reg.inspect(),True,True,True,True))
        case=route_tests.TestRoute();self.a=case.make(True,enable_trade=True);case.finish(self.a)
        self.e,self.before,self.wall=case.trade_fixture(self.a)
        self.now=475;self.clock=self.wall;self.status=self.e.status_json;self.foreground=True
        self.calls=[];self.post=None;self.reads=0
        self.path=self.root/'route-checkpoint.json'
        self.base=checkpoint_bytes(self.a,0);self.path.write_bytes(self.base)
        self.owner=self.reg.open_route('synthetic-route',self.a.task.digest,0,digest(self.base))
        self.bridge=self.make_bridge()
    def tearDown(self):self.temp.cleanup()
    def make_bridge(self,registry=None):
        outer=self
        class Reader:
            def evidence(self,preview):
                outer.reads+=1;return replace(outer.e,preview=preview)
            def post(self,baseline):return outer.post
        def verify(f):
            p=self.e.preview;d=self.e.market_record.data
            return DialogProof(f.digest,f.window_id,f.captured_at,'EliteDangerous64.exe',
                   True,True,p.market,d['StationName'],d['StarSystem'],p.side,p.commodity,p.amount,p.unit_price,p.total)
        return Bridge(self.a,registry or self.reg,self.owner,0,Reader(),
                      read_before_batch=lambda cur:self.before,
                      context=lambda:Context(route_tests.rs(self.now,self.status['Fuel']['FuelMain'],self.status['Balance']),self.now,self.foreground),
                      dialog_verifier=verify,foreground_verifier=lambda:ForegroundProof(12,'EliteDangerous64.exe',self.foreground,self.clock),
                      clock=lambda:self.clock)
    def shot(self):return ScreenshotFixture(png(200,100),self.clock,12,200,100)
    def prepare(self):return self.bridge.prepare(self.shot())
    def fake(self,permit):
        l=self.bridge.store.load()
        self.assertEqual(l.task.phase,TradePhase.ISSUED)
        self.assertEqual(l.task.token,permit.token)
        self.assertEqual(self.a.trade_task,l.task)
        self.calls.append(permit.token)
    def submit(self):return self.bridge.submit_once(self.shot(),self.fake)
    def receipt(self,**changes):
        self.now=476;self.clock=self.wall+1
        stamp=datetime.datetime.fromtimestamp(self.clock,datetime.timezone.utc).isoformat()
        c=self.e.cursor
        d={'event':'MarketBuy','timestamp':stamp,'MarketID':self.e.context.market,'Type':'silver','Count':1,'BuyPrice':100,'TotalCost':100}
        d.update(changes)
        rec=Record(c.file,c.offset,c.sequence+1,d)
        batch=Batch((rec,),replace(c,offset=c.offset+100,sequence=rec.sequence))
        self.status=dict(self.e.status_json,timestamp=stamp,Balance=self.e.status_json['Balance']-100,Cargo=1)
        cargo=dict(self.e.cargo_json,timestamp=stamp,Inventory=[{'Name':'silver','Count':1,'Stolen':0}],Count=1)
        self.post=(batch,self.status,cargo)
        return rec
    def test_exact_single_actual_claim_and_receipt(self):
        import trade_task_runtime as runtime
        with patch.object(self.a,'authorize_trade',side_effect=AssertionError('parallel claim')),              patch.object(self.a,'observe_trade',side_effect=AssertionError('parallel observe')),              patch.object(runtime,'claim',wraps=runtime.claim) as claim,              patch.object(runtime,'prepare',wraps=runtime.prepare) as prepare,              patch.object(runtime,'observe',wraps=runtime.observe) as observe:
            p=self.prepare();i=self.submit();rec=self.receipt();c=self.bridge.observe_once()
            self.assertEqual((prepare.call_count,claim.call_count,observe.call_count),(1,1,1))
        self.assertEqual(self.calls,[p.task.token]);self.assertEqual(i.task.token,c.task.token)
        self.assertEqual(c.task.event_id,rec.identity);self.assertEqual(self.a.phase,Phase.COMPLETE)
        self.assertEqual(self.a.trade_commits[0]['task']['event_id'],rec.identity)
        self.assertEqual(self.a.trade_commits[0]['task']['token'],p.task.token)
        self.assertEqual(self.path.read_bytes(),checkpoint_bytes(self.a,1))
        self.assertEqual(self.reg._read()['route']['checkpoint_digest'],digest(self.path.read_bytes()))
        self.assertEqual(self.reg._read()['route']['checkpoint_revision'],1)
        self.assertGreaterEqual(self.reads,3)
        with self.assertRaises(Rejected):self.submit()
        self.assertEqual(len(self.calls),1)
    def test_wrong_dock_and_market_refused(self):
        self.e=replace(self.e,dock_record=replace(self.e.dock_record,data={'event':'Docked'}))
        with self.assertRaises(Rejected):self.prepare()
        self.assertEqual(self.calls,[]);self.assertIsNone(self.reg._read()['active'])
        self.assertEqual(self.a.phase,Phase.UNCERTAIN)
    def test_changed_cursor_prevents_submit(self):
        self.prepare();self.e=replace(self.e,cursor=replace(self.e.cursor,offset=self.e.cursor.offset+1))
        with self.assertRaises(Rejected):self.submit()
        self.assertEqual(self.calls,[]);self.assertEqual(self.bridge.store.inner.load().task.phase,TradePhase.PREPARED)
    def test_wait_read_only_then_commit(self):
        self.prepare();self.submit();self.post=None
        self.assertEqual(self.bridge.observe_once().task.phase,TradePhase.WAITING)
        self.assertEqual(self.a.index,3);self.receipt()
        self.assertEqual(self.bridge.observe_once().task.phase,TradePhase.COMMITTED);self.assertEqual(len(self.calls),1)
    def test_wrong_receipt_blocks(self):
        self.prepare();self.submit();self.receipt(Count=2)
        self.assertEqual(self.bridge.observe_once().task.phase,TradePhase.BLOCKED)
        self.assertEqual(self.a.phase,Phase.UNCERTAIN);self.assertEqual(self.a.index,3)
        with self.assertRaises(Rejected):self.bridge.observe_once()
    def test_forged_returned_committed_receipt_rejected(self):
        self.prepare();self.submit();self.receipt()
        actual=self.bridge.runtime.observe_once
        def wrong():
            l=actual();return replace(l,task=replace(l.task,event_id='not-in-batch'),seen_events=('not-in-batch',))
        with patch.object(self.bridge.runtime,'observe_once',side_effect=wrong):
            with self.assertRaises(Rejected):self.bridge.observe_once()
        self.assertEqual(self.a.index,3);self.assertEqual(self.path.read_bytes(),self.base)
    def test_foreground_revoked_after_issuance(self):
        self.prepare()
        original=self.bridge.store.load;issued_reads=[]
        def revoked():
            l=original()
            if l.task.phase==TradePhase.ISSUED:
                issued_reads.append(l)
                if len(issued_reads)==2:self.foreground=False
            return l
        with patch.object(self.bridge.store,'load',side_effect=revoked):
            with self.assertRaises(Rejected):self.submit()
        self.assertEqual(self.calls,[]);self.assertEqual(self.bridge.store.inner.load().task.phase,TradePhase.ISSUED)
    def test_callback_exception_no_retry(self):
        self.prepare()
        def failed(p):self.fake(p);raise RuntimeError('uncertain fake result')
        with self.assertRaises(Rejected):self.bridge.submit_once(self.shot(),failed)
        self.assertEqual(len(self.calls),1);self.assertEqual(self.bridge.store.inner.load().task.phase,TradePhase.ISSUED)
        with self.assertRaises(Rejected):self.submit()
        self.assertEqual(self.a.phase,Phase.UNCERTAIN)
    def test_restart_after_prepare_rejected(self):
        self.prepare()
        self.assertEqual(self.path.read_bytes(),self.base)
        with self.assertRaises(Rejected):self.make_bridge(Registry(self.root))
        with self.assertRaises(Rejected):self.reg.begin_review(self.owner)
    def test_restart_after_submit_rejected(self):
        self.prepare();self.submit()
        with self.assertRaises(Rejected):self.make_bridge(Registry(self.root))
        self.assertEqual(len(self.calls),1)
    def test_checkpoint_mutation_blocks_submission(self):
        self.prepare();self.path.write_bytes(self.base+b' ')
        with self.assertRaises(Rejected):self.submit()
        self.assertEqual(len(self.calls),0)
    def test_commit_crash_between_file_and_manifest_blocks(self):
        self.prepare();self.submit();self.receipt()
        with patch.object(self.reg,'advance_route',side_effect=RuntimeError('synthetic crash before manifest CAS')):
            with self.assertRaises(RuntimeError):self.bridge.observe_once()
        self.assertNotEqual(self.path.read_bytes(),self.base)
        self.assertEqual(self.reg._read()['route']['checkpoint_revision'],0)
        self.assertEqual(self.a.phase,Phase.UNCERTAIN);self.assertEqual(self.a.index,3)
        with self.assertRaises(Rejected):self.reg.begin_review(self.owner)
        with self.assertRaises(Rejected):self.submit()
        self.assertEqual(len(self.calls),1)
    def test_malformed_runtime_phase_rejected(self):
        self.prepare();self.submit();self.receipt()
        with patch.object(self.bridge.runtime,'observe_once',return_value=self.bridge.ledger):
            with self.assertRaises(Rejected):self.bridge.observe_once()
        self.assertEqual(self.a.phase,Phase.UNCERTAIN)
    def test_concurrent_reentrant_bridge_denied(self):
        self.prepare()
        def once(p):
            self.fake(p)
            with self.assertRaises(Rejected):self.submit()
        self.bridge.submit_once(self.shot(),once)
        self.assertEqual(len(self.calls),1)


    def test_final_foreground_blocked_mirrors_exact_durable_state(self):
        self.prepare()
        original=self.bridge.runtime.store.cas
        def revoked(expected,task):
            l=original(expected,task)
            if task.phase==TradePhase.ISSUED:self.foreground=False
            return l
        with patch.object(self.bridge.runtime.store,'cas',side_effect=revoked):
            l=self.submit()
        self.assertEqual(l.task.phase,TradePhase.BLOCKED)
        self.assertEqual(l,self.bridge.store.inner.load())
        self.assertEqual(self.a.trade_task,l.task)
        self.assertEqual(self.a.phase,Phase.UNCERTAIN);self.assertEqual(self.calls,[])
    def test_cargo_changed_after_durable_issue_blocks_fake_callback(self):
        self.prepare()
        original=self.bridge.store.load
        def changed():
            l=original()
            if l.task.phase==TradePhase.ISSUED:
                self.e=replace(self.e,status_json=dict(self.e.status_json,Cargo=1),
                    cargo_json=dict(self.e.cargo_json,Count=1,Inventory=[{'Name':'waterpurifiers','Count':1,'Stolen':0}]))
                self.status=self.e.status_json
            return l
        with patch.object(self.bridge.store,'load',side_effect=changed):
            with self.assertRaises(Rejected):self.submit()
        self.assertEqual(self.a.trade_task,self.bridge.store.inner.load().task)
        self.assertEqual(self.a.trade_task.phase,TradePhase.ISSUED);self.assertEqual(self.calls,[])
    def test_wrong_order_in_durable_return_rejected(self):
        old=self.bridge.store.create
        def wrong(task):
            l=old(task);return replace(l,task=replace(l.task,order=replace(l.task.order,amount=2)))
        with patch.object(self.bridge.store,'create',side_effect=wrong):
            with self.assertRaises(Rejected):self.prepare()
        self.assertTrue(self.bridge.terminal);self.assertEqual(self.a.index,3)
        self.assertEqual(self.calls,[])
        with self.assertRaises(Rejected):self.reg.begin_review(self.owner)
    def test_two_bridges_same_route_cannot_both_claim(self):
        second=self.make_bridge()
        self.prepare()
        with self.assertRaises(Rejected):second.prepare(self.shot())
        self.assertEqual(self.calls,[]);self.assertEqual(self.a.phase,Phase.TRADE_PENDING)
        self.submit();self.assertEqual(len(self.calls),1)
    def test_async_interruption_after_callback_terminal(self):
        self.prepare()
        def interrupted(p):
            self.fake(p);raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):self.bridge.submit_once(self.shot(),interrupted)
        self.assertEqual(self.a.phase,Phase.UNCERTAIN)
        self.assertEqual(self.a.trade_task.phase,TradePhase.ISSUED)
        with self.assertRaises(Rejected):self.bridge.observe_once()
        self.assertEqual(len(self.calls),1)

if __name__=='__main__':unittest.main()
