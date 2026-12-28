import unittest,types
from dataclasses import replace
from gated_jump_cleanup_candidate import collect_fresh
import test_cancel_cleanup_candidate as cleanup_fixture
from test_cancel_cleanup_candidate import A,B,BASE,ROUTE,obs
from game_hud_diagnostic import Window
from trade_snapshot_adapter import Batch,Rejected,Cursor
from EDAP_data import FlagsInMainShip,FlagsFsdCharging

class CollectorTests(unittest.TestCase):
    def make(self):
        scope,owner,_,_=cleanup_fixture.Tests().make()
        w=Window(11,22,"Elite - Dangerous (CLIENT)","EliteDangerous64.exe",True,True,False,(0,0,100,100))
        e=types.SimpleNamespace(cursor=BASE,observation=obs(),loadout=types.SimpleNamespace(ship_id=6),
                                status_matches_journal_target=True,status_after_location=True)
        a=types.SimpleNamespace(initialize=lambda:None,poll=lambda **kw:e)
        raw=dict(event="Status",timestamp="1970-01-01T00:16:40Z",Flags=FlagsInMainShip|FlagsFsdCharging,
                 Flags2=0,GuiFocus=0,Destination=dict(Body=0,System=B.address,Name=B.name))
        args=dict(window_reader=lambda:w,adapter_factory=lambda d:a,stable_read=lambda p:(raw,1000.),
                  read_events=lambda d,c,**kw:Batch((),BASE),wall=lambda:1000.,mono=lambda:1.)
        return scope,owner,raw,e,args
    def test_exact_fresh_raw_and_original_journal(self):
        s,o,r,e,args=self.make();f=collect_fresh(s,"fake",**args)
        self.assertTrue(f.independently_validated and f.tail_unchanged)
        self.assertEqual(f.batch.cursor,BASE);self.assertEqual(f.observation.target,B)
    def test_changed_raw_target_rejected(self):
        s,o,r,e,args=self.make();r["Destination"]["Body"]=12
        with self.assertRaises(Rejected):collect_fresh(s,"fake",**args)
    def test_mtime_future_or_stale_rejected(self):
        s,o,r,e,args=self.make()
        for stamp in (999.,1000.1):
            args["stable_read"]=lambda p:(r,stamp)
            with self.assertRaises(Rejected):collect_fresh(s,"fake",**args)
    def test_journal_before_and_after_must_match(self):
        s,o,r,e,args=self.make();seq=iter((Batch((),BASE),Batch((),Cursor("fake",20,1,"other"))))
        args["read_events"]=lambda *a,**k:next(seq)
        with self.assertRaises(Rejected):collect_fresh(s,"fake",**args)
    def test_target_proof_required(self):
        s,o,r,e,args=self.make();e.status_matches_journal_target=False
        with self.assertRaises(Rejected):collect_fresh(s,"fake",**args)
if __name__=="__main__":unittest.main()
