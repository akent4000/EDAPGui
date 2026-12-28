"""Synthetic filesystem, fake window/frame/clock only; never calls Windows capture."""
from pathlib import Path
from datetime import datetime,timezone
from dataclasses import replace,asdict
import sys,tempfile,json,time,unittest,os
from windows_quantity_adapter import *
from quantity_reviewer import Result
from trade_task_runtime import Ledger
from trade_task_orchestrator import prepare,claim,observe
from test_trade_task_orchestrator import fixture as trade_fixture,after as trade_after
from test_quantity_reviewer import PROFILE,NOW,CAP,BALANCE,MODEL_PRICE,STATION,SYSTEM,MARKET,frame,calibration,order
from trade_dialog_recognition import Text

HERE=Path(__file__).resolve().parent
ADDRESS=10001
WIN=Window(101,102,'Elite - Dangerous (CLIENT)','EliteDangerous64.exe',True,True,False,(0,0,2560,1600))

def row(t,event,**d):
    return {'timestamp':datetime.fromtimestamp(int(t),timezone.utc).isoformat(),'event':event,**d}

class FakeHarness:
    def __init__(self,root,q=21):
        self.root=root;self.journal=root/'journal';self.journal.mkdir()
        self.reg=root/'registry';self.reg.mkdir()
        self.clock=0.;self.wall_offset=0.;self.calls=0;self.ocr_calls=0;self.station_reads=0
        self.win=WIN;self.profile=PROFILE;self.scope=Scope(PROFILE,SYSTEM,ADDRESS,STATION,MARKET)
        self.order=order();self.frame=frame(q);self.cal=calibration(frame(0))
        self.universe=LedgerUniverse('generation-1','independent-fake-review-lease',self.reg,(),True,True)
        self.pending=PendingGuard(self.reg,lambda:self.universe)
        self.log=self.journal/'Journal.20000101000000.01.log'
        self.market_stamp=NOW-5;self.make_journal()
        self.write(self.journal/'Market.json',self.market_data)
        self.write(self.journal/'Cargo.json',row(NOW-7,'Cargo',Vessel='Ship',Inventory=[],Count=0))
        self.write(self.journal/'Status.json',row(NOW,'Status',Flags=DOCKED|MAIN,Flags2=0,GuiFocus=5,Cargo=0,Balance=BALANCE))
        labels=[
            Text(STATION,.95),Text('\u041a\u0443\u043f\u0438\u0442\u044c \u0442\u043e\u0432\u0430\u0440',.95),
            Text('\u0417\u043e\u043b\u043e\u0442\u043e',.95),Text(f'{q}/{CAP}',.95),
            Text(f'\u0417\u0430 \u0435\u0434\u0438\u043d\u0438\u0446\u0443: {MODEL_PRICE} KP.',.95),
            Text(f'{BALANCE} KP.',.95),Text('0/784',.95)]
        if q:labels.append(Text(f'{q*MODEL_PRICE} KP.',.95))
        labels.append(Text('\u041a\u0443\u043f\u0438\u0442\u044c',.95))
        self.labels=iter(labels)
        self.capture_hook=None;self.ocr_hook=None
    def write(self,path,obj):
        path.write_text(json.dumps(obj),encoding='utf8')
        if path.parent==self.journal:os.utime(path,(NOW,NOW))
    def make_journal(self):
        base=dict(StarSystem=SYSTEM,SystemAddress=ADDRESS,StationName=STATION,MarketID=MARKET)
        self.market_data=row(self.market_stamp,'Market',**base,Items=[dict(Name='gold',BuyPrice=MODEL_PRICE,SellPrice=1,Stock=CAP,Demand=1)])
        events=[row(NOW-40,'Fileheader',language='Russian/RU'),row(NOW-39,'LoadGame',Ship='type9',ShipID=6),
                row(NOW-38,'Loadout',Ship='type9',ShipID=6,ShipIdent='TEST',CargoCapacity=784),
                row(NOW-35,'Docked',**base),self.market_data]
        self.log.write_text(''.join(json.dumps(x)+'\n' for x in events),encoding='utf8')
    def append(self,event):
        with self.log.open('a',encoding='utf8') as f:f.write(json.dumps(row(NOW+self.clock,event))+'\n')
    def wall(self):return NOW+self.clock+self.wall_offset
    def mono(self):return self.clock+10
    def grab(self):
        self.calls+=1
        self.clock+=.01
        stamp=self.mono()
        self.clock+=.05
        if self.capture_hook:return self.capture_hook(self.frame,stamp,self.win)
        return self.frame.copy(),stamp,self.win
    def ocr(self,img):
        self.ocr_calls+=1;self.clock+=.3
        if self.ocr_hook:self.ocr_hook()
        return next(self.labels)
    def station(self,img):
        self.station_reads+=1;self.clock+=.25
        return Text(STATION,.95)
    def adapter(self,**changes):
        args=dict(order=self.order,scope=self.scope,directory=self.journal,graphics=self.root,pending_guard=self.pending,
                  window_reader=lambda:self.win,frame_reader=self.grab,
                  profile_resolver=lambda *_:self.profile,wall=self.wall,mono=self.mono,dpi_initializer=lambda:True)
        args.update(changes)
        return WindowsQuantityAdapter(**args)
    def run(self,**changes):
        a=self.adapter(**changes)
        r=a.run(zero_cal=self.cal,reader=self.ocr,station_reader=self.station)
        assert type(r) is Result and r.diagnostic_only and not r.navigation_permit and not r.submission_permit and not r.action_authorized
        assert r.action_enabled is None
        return r,a

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(self.tmp.cleanup)
        self.h=FakeHarness(Path(self.tmp.name))
    def test_dpi_precedes_first_window_read_and_failure_blocks(self):
        h=self.h;calls=[]
        def w():calls.append('window');return h.win
        def ok():calls.append('dpi');return True
        a=h.adapter(window_reader=w,dpi_initializer=ok);a.prepare()
        self.assertEqual(calls[0],'dpi');self.assertIn('window',calls)
        calls.clear()
        for bad in (lambda:False,lambda:None,None):
            r,_=h.run(window_reader=w,dpi_initializer=bad)
            self.assertFalse(r.reviewed);self.assertEqual(calls,[]);self.assertEqual(h.calls,0)
    def test_verified_dpi_readback_not_set_return(self):
        class Fn:
            def __init__(self,f):self.f=f
            def __call__(self,*args):return self.f(*args)
        class API:
            def __init__(self,accept):
                self.active=0;self.accept=accept
                self.GetThreadDpiAwarenessContext=Fn(lambda:self.active)
                self.AreDpiAwarenessContextsEqual=Fn(lambda a,b:int(a==b.value))
                self.SetProcessDpiAwarenessContext=Fn(self.set)
            def set(self,b):
                if self.accept:self.active=b.value
                return 1 # misleading success still requires exact readback
        self.assertTrue(initialize_verified_standalone_dpi(API(True)))
        self.assertFalse(initialize_verified_standalone_dpi(API(False)))
        self.assertFalse(initialize_verified_standalone_dpi(object()))
    def test_slow_final_profile_evidence_expires_capture(self):
        h=self.h
        def slow(*_):
            if h.calls==2:h.clock+=1.51
            return h.profile
        result,_=h.run(profile_resolver=slow)
        self.assertFalse(result.reviewed)
        self.assertEqual(h.calls,2)
    def test_synthetic_real_journal_parsers_fake_capture_pass(self):
        h=self.h;r,a=h.run()
        self.assertTrue(r.reviewed,r.reason)
        self.assertEqual(h.calls,2);self.assertEqual(h.station_reads,1)
        self.assertEqual(r.fields.quantity,21)
        self.assertEqual(len(a.issued),2)
        self.assertEqual(len(a.attested),2)
        self.assertGreater(r.captured_at,NOW+1.5)
        self.assertLess(h.wall()-r.captured_at,1.5)
    def test_missing_authority_or_false_exclusive_never_captures(self):
        h=self.h
        h.pending=PendingGuard(h.reg,None)
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,0)
        h.pending=PendingGuard(h.reg,lambda:replace(h.universe,exclusive_review=False))
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,0)
    def test_unknown_checkpoint_or_busy_lock_blocks_preflight(self):
        h=self.h;p=h.reg/'unknown.json';p.write_text('{}')
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,0)
        p.rename(h.reg/'unknown.lock')
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,0)
    def test_real_trade_store_terminal_vs_pending(self):
        h=self.h
        o,e=trade_fixture(where=(101,'Synthetic Station','Synthetic System'),side='buy',item='gold',unit=100,qty=1)
        prep=prepare(o,e,100)
        issued=claim(prep,e,100)
        done=observe(issued,*trade_after(issued),102)
        self.assertEqual(done.phase,Phase.COMMITTED)
        p=h.reg/'synthetic.json'
        h.universe=replace(h.universe,checkpoints=(p.name,))
        for task,consumed,seen,allowed in (
          (prep,(),(),False),(issued,(issued.token,),(),False),
          (replace(issued,phase=Phase.WAITING),(issued.token,),(),False),
          (replace(issued,phase=Phase.BLOCKED),(issued.token,),(),False),
          (done,(done.token,),(done.event_id,),True)):
            h.write(p,asdict(Ledger(task,consumed,seen)))
            if allowed:self.assertEqual(len(h.pending.snapshot()[1]),1)
            else:
                with self.assertRaises(AdapterBlocked):h.pending.snapshot()
        # Existing lock file always fails; never deleted.
        lock=h.reg/'synthetic.json.lock';lock.write_text('')
        with self.assertRaises(AdapterBlocked):h.pending.snapshot()
        self.assertTrue(lock.exists())
    def test_wrong_window_profile_and_torn_status_no_capture(self):
        h=self.h
        h.win=replace(WIN,process='foreign.exe')
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,0)
        h.win=WIN;h.profile='0'*64
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,0)
        h.profile=PROFILE;(h.journal/'Status.json').write_text('{')
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,0)
    def test_stale_market_event_refuses_preflight(self):
        h=self.h;h.market_stamp=NOW-30
        # Both event and Market snapshot stale, not just inconsistent.
        h.make_journal();h.write(h.journal/'Market.json',h.market_data)
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,0)
    def test_future_or_predock_status_file_mtime_refused(self):
        for stamp in (NOW+10,NOW-3600):
            os.utime(self.h.journal/'Status.json',(stamp,stamp))
            self.assertFalse(self.h.run()[0].reviewed)
            self.assertEqual(self.h.calls,0)
    def test_capture_time_is_measured_before_grab_not_after(self):
        h=self.h;a=h.adapter();a.prepare()
        before=h.wall();r=a.capture();after=h.wall()
        self.assertEqual(r.screenshot.captured_at,before)
        self.assertGreater(after,r.screenshot.captured_at)
        # Cannot prove arbitrary cloned record/capture ID or re-attest same capture.
        with self.assertRaises(AdapterBlocked):a.attest(replace(r))
        self.assertEqual(a.attest(r).capture_id,r.capture_id)
        with self.assertRaises(AdapterBlocked):a.attest(r)
    def test_cached_monotonic_stamp_refused(self):
        h=self.h;h.capture_hook=lambda img,stamp,w:(img,stamp-1,w)
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,1)
    def test_wall_jump_refuses_no_forged_time(self):
        h=self.h
        def hook(img,stamp,w):
            h.wall_offset+=1
            return img,stamp,w
        h.capture_hook=hook
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,1)
    def test_mid_capture_foreground_change_refuses(self):
        h=self.h
        def hook(img,stamp,w):
            h.win=replace(w,foreground=False)
            return img,stamp,w
        h.capture_hook=hook
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,1)
    def test_journal_advance_during_ocr_refuses_second_capture(self):
        h=self.h;h.ocr_hook=lambda:h.append('CrewWage') if h.ocr_calls==1 else None
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,1)
    def test_registry_generation_change_refuses_second_capture(self):
        h=self.h
        def hook():
            if h.ocr_calls==1:h.universe=replace(h.universe,generation='changed')
        h.ocr_hook=hook
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,1)
    def test_pending_authority_lost_or_profile_change_refuses_second_capture(self):
        h=self.h
        def hook():
            if h.ocr_calls==1:h.universe=replace(h.universe,exclusive_review=False);h.profile='0'*64
        h.ocr_hook=hook
        self.assertFalse(h.run()[0].reviewed);self.assertEqual(h.calls,1)

if __name__=='__main__':unittest.main(verbosity=2)
