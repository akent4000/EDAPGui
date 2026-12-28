import unittest
from types import SimpleNamespace
from threading import RLock,Event
from trade_snapshot_adapter import Batch,Cursor,Record
from station_release_telemetry_candidate import snapshot_release,finalize_idle

class ReleaseTelemetryTests(unittest.TestCase):
    def make(self,alive=False,held=None,error=None,closed=True):
        stop=Event();stop.set()
        return SimpleNamespace(thread=SimpleNamespace(is_alive=lambda:alive),
            leases=SimpleNamespace(lock=RLock(),closed=closed,held=held or {}),error=error,stop=stop)
    def sample(self,m):
        return snapshot_release(m,run_id="run",destination=(123,5,"station"),window=12,
            probe=dict(reason="torn status",kind="align",detail="not active",elapsed=4.0),now_mono=1.,now_wall=1000.)
    def test_release_snapshot(self):
        r=self.sample(self.make())
        self.assertTrue(r["watchdog_joined"] and r["tracked_keys_empty"])
        self.assertFalse(r["authorizes_input"])
    def test_alive_or_pending_or_error(self):
        for m in (self.make(alive=True),self.make(held={"pitch":1}),self.make(error=Exception()),self.make(closed=False)):
            self.assertIsNone(self.sample(m))
    def test_idle_cursor_stable(self):
        r=self.sample(self.make());c=Cursor("fake",50,1,"fake-hash")
        b=Batch((Record("fake",1,1,{}),),c)
        d=finalize_idle(r,b,Batch((),c),helper_idle=True,other_assists=False,mode=None,now_mono=2.,now_wall=1001.)
        self.assertEqual(d["journal_cursor"]["sequence"],1)
        self.assertFalse(d["authorizes_input"])
    def test_no_idle_or_tail_changed_fails(self):
        r=self.sample(self.make());c=Cursor("fake",50,1,"fake-hash")
        b=Batch((Record("fake",1,1,{}),),c);tail=Batch((),c,pending_line=True)
        for t,other in ((tail,False),(Batch((),c),True)):
            self.assertIsNone(finalize_idle(r,b,t,helper_idle=True,other_assists=other,mode=None,now_mono=2.,now_wall=1001.))
if __name__=="__main__":unittest.main()
