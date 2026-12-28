"""Offline delayed SCA handoff after station steering release.
Actual JSON/journal fixtures and fake time; no game input or restart.
"""
import json,types,sys,unittest
from unittest.mock import patch
from station_align_evidence import StationStatus,station_handoff_probe
from EDAP_data import FlagsInMainShip,FlagsSupercruise,FlagsOverHeating,Flags2SupercruiseAssistActive
import test_station_align_evidence as fx
import test_historical_station_evidence as hf
from test_alignment_integration import functions,StopTest

class Clock:
    def __init__(self,advance=lambda t:None):self.t=0.;self.advance=advance;self.sleeps=[]
    def monotonic(self):return self.t
    def sleep(self,dt):self.sleeps.append(dt);self.t+=dt;self.advance(self.t)

class DelayedTests(unittest.TestCase):
    def setUp(self):self.fx=fx.EvidenceTests();self.fx.setUp()
    def tearDown(self):self.fx.tearDown()
    def run_probe(self,p,clock,foreground=lambda:True,**kw):
        return station_handoff_probe(self.fx.root,p,foreground=foreground,max_wait=4.,await_activation=True,
                                     monotonic=clock.monotonic,sleep=clock.sleep,**kw)
    def test_torn_then_align_then_native_actual_shape(self):
        p=self.fx.proof();(self.fx.root/'Status.json').write_text('{')
        def advance(t):
            if t<2:self.fx.status()
            else:self.fx.status(Flags2=Flags2SupercruiseAssistActive)
        c=Clock(advance);result=self.run_probe(p,c)
        self.assertEqual(result.kind,'native_sca_handoff',result.reason)
        self.assertGreaterEqual(c.t,2);self.assertLess(c.t,2.2);self.assertIn('original station proof',result.reason)
    def test_changed_target_and_heat_stop_immediately(self):
        p=self.fx.proof()
        for change in ({'Destination':dict(fx.DEST,Body=99)},{'Flags':FlagsInMainShip|FlagsSupercruise|FlagsOverHeating}):
            self.fx.status()
            c=Clock(lambda t:self.fx.status(**change))
            result=self.run_probe(p,c);self.assertEqual(result.kind,'blocked');self.assertLess(c.t,.2)
    def test_focus_loss_stops_without_read_again(self):
        p=self.fx.proof();c=Clock()
        result=self.run_probe(p,c,foreground=lambda:c.t<.15)
        self.assertEqual(result.kind,'blocked');self.assertIn('foreground',result.reason);self.assertLessEqual(c.t,.21)
    def test_align_without_sca_times_out_not_handoff(self):
        p=self.fx.proof();c=Clock();r=self.run_probe(p,c)
        self.assertEqual(r.kind,'align');self.assertIn('not observed',r.reason);self.assertAlmostEqual(c.t,4)
        self.assertLessEqual(len(c.sleeps),50)
    def test_positive_raw_but_changed_current_visit_rejected(self):
        p=self.fx.proof();self.fx.status(Flags2=Flags2SupercruiseAssistActive)
        self.fx.write_j(fx.rec('FSDJump',StarSystem='Other',SystemAddress=98))
        r=self.run_probe(p,Clock())
        self.assertEqual(r.kind,'blocked');self.assertIn('current journal system',r.reason)
    def test_quick_probe_does_not_wait_align(self):
        p=self.fx.proof();c=Clock()
        r=station_handoff_probe(self.fx.root,p,foreground=lambda:True,monotonic=c.monotonic,sleep=c.sleep)
        self.assertEqual(r.kind,'align');self.assertEqual(c.sleeps,[])

class HistoricalDelayedTests(unittest.TestCase):
    def setUp(self):self.fx=hf.TestHistory();self.fx.setUp()
    def tearDown(self):self.fx.tearDown()
    def active(self):
        p=self.fx.root/'Status.json';d=json.loads(p.read_text());d['Flags2']=Flags2SupercruiseAssistActive;p.write_text(json.dumps(d))
    def run_probe(self,p,c):
        return station_handoff_probe(self.fx.root,p,foreground=lambda:True,max_wait=4,await_activation=True,monotonic=c.monotonic,sleep=c.sleep)
    def test_historical_same_visit_delayed_positive(self):
        p=self.fx.verify();c=Clock(lambda t:self.active() if t>=2 else None)
        r=self.run_probe(p,c);self.assertEqual(r.kind,'native_sca_handoff',r.reason);self.assertGreaterEqual(c.t,2)
    def test_historical_original_identity_conflict_rejected(self):
        p=self.fx.verify();self.active();self.fx.history[6][2]['MarketID']=99;self.fx.write_old()
        r=self.run_probe(p,Clock());self.assertEqual(r.kind,'blocked');self.assertIn('MarketID',r.reason)

class WorkerDelayedTests(unittest.TestCase):
    def test_torn_lease_guard_only_delayed_probe_after_close(self):
        scope=functions();ap,data,calls=fx.CliAndWorkerTests().make_worker();ap.config['RealtimeSmooth']=True;ap.jn.ship_state=lambda:{};ap.realtime_align=lambda r:scope['realtime_align'](ap,r)
        ap.get_nav_offset=lambda *_a,**_k:{'pit':10.,'yaw':8.,'z':1,'confidence':.95}
        ap.get_target_offset=lambda *_a,**_k:{'pit':10.,'yaw':8.,'occ':False,'confidence':.95}
        history=[];state=[StationStatus('align')]
        class Leases:
            def __init__(self,_keys,guard):self.guard=guard
            def update(self,p):
                state[0]=StationStatus('transient','Status.json incomplete during recent write')
                self.guard();history.append('lease_stopped');return False
            def close(self):history.append('released')
        class Watchdog:
            def __init__(self,*a):pass
            def __enter__(self):history.append('watchdog')
            def __exit__(self,*a):history.append('watchdog_end')
        scope['realtime_align'].__globals__.update(KeyLeases=Leases,LeaseWatchdog=Watchdog)
        def probe(*a,**kw):
            self.assertEqual(history[-1],'released');self.assertTrue(kw['await_activation']);self.assertEqual(kw['max_wait'],4.)
            history.append('read_only_delayed_probe');return StationStatus('native_sca_handoff')
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}),patch('station_align_evidence.verify_local_station_target',return_value=fx.CliAndWorkerTests().proof()),patch('station_align_evidence.station_status_state',side_effect=lambda *a,**k:state[0]),patch('station_align_evidence.station_handoff_probe',side_effect=probe):
            with self.assertRaises(StopTest):scope['mnvr_to_target'](ap,None)
        self.assertEqual(ap._rt_cli_result,'native_sca_handoff')
        self.assertEqual(history,['watchdog','lease_stopped','released','read_only_delayed_probe','watchdog_end'])
        self.assertEqual([x for x in calls if x[0]=='throttle'],[('throttle',0)])
        self.assertFalse(any(x[0]=='key' for x in calls))
if __name__=='__main__':unittest.main()
