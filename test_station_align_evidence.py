import json,tempfile,time,types,unittest,sys
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import patch
from EDAP_data import FlagsInMainShip,FlagsSupercruise,FlagsOverHeating,FlagsFsdCharging,Flags2FsdScoActive,Flags2SupercruiseAssistActive
from station_align_evidence import StationProof,StationStatus,verify_local_station_target,station_context_ok,station_status_state,station_handoff_probe
from trade_snapshot_adapter import Rejected
from jump_validation_lab import System
from test_cli_gui_bridge import methods, CliGuiTests
from test_alignment_integration import functions, Integration, StopTest

SYSTEM=System('Current system',123456);DEST={'System':SYSTEM.address,'Body':21,'Name':'Verified local station'}

def tt(seconds=0):return datetime.fromtimestamp(time.time()+seconds,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
def rec(event,**fields):return dict(timestamp=tt(-2),event=event,**fields)

class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.j=self.root/'Journal.2026-12-27T190000.01.log'
        self.location=rec('FSDJump',StarSystem=SYSTEM.name,SystemAddress=SYSTEM.address)
        self.signal=rec('FSSSignalDiscovered',SystemAddress=SYSTEM.address,SignalName=DEST['Name'],SignalType='StationONeilCylinder',IsStation=True)
        self.write_j(self.location,self.signal);self.status()
    def tearDown(self):self.tmp.cleanup()
    def write_j(self,*events):
        self.j.write_text('\n'.join(json.dumps(x) for x in (rec('LoadGame',Ship='type9',ShipID=6),*events))+'\n')
    def status(self,**changes):
        data=rec('Status',Flags=FlagsInMainShip|FlagsSupercruise,Flags2=0,GuiFocus=0,Destination=DEST.copy());data.update(changes);(self.root/'Status.json').write_text(json.dumps(data))
    def proof(self):return verify_local_station_target(self.root,DEST,foreground=True)
    def test_exact_station(self):
        p=self.proof();self.assertEqual(p.identity,(SYSTEM.address,21,DEST['Name']));self.assertTrue(station_context_ok(self.root,p,foreground=True))
    def test_real_arrival_signal_before_fsdjump_same_second(self):
        s=dict(self.signal,timestamp=self.location['timestamp']);self.write_j(s,self.location);self.assertEqual(self.proof().system,SYSTEM)
    def test_older_signal_before_arrival_not_reused(self):
        self.write_j(dict(self.signal,timestamp=tt(-3)),self.location)
        with self.assertRaises(Rejected):self.proof()
    def test_wrong_system_or_nonstation(self):
        for s in (dict(self.signal,SystemAddress=99),dict(self.signal,IsStation=False),dict(self.signal,SignalName='Another station')):
            self.write_j(self.location,s)
            with self.assertRaises(Rejected):self.proof()
    def test_optional_bodyid_mismatch(self):
        self.write_j(self.location,dict(self.signal,BodyID=22))
        with self.assertRaises(Rejected):self.proof()
    def test_target_change_or_heat_releases_context(self):
        p=self.proof();self.status(Destination=dict(DEST,Body=22));self.assertFalse(station_context_ok(self.root,p,foreground=True))
        self.status(Flags=FlagsInMainShip|FlagsSupercruise|FlagsOverHeating);self.assertFalse(station_context_ok(self.root,p,foreground=True))
    def test_no_supercruise_or_charging_or_focus(self):
        for flags,flags2,focus in ((FlagsInMainShip,0,0),(FlagsInMainShip|FlagsSupercruise|FlagsFsdCharging,0,0),(FlagsInMainShip|FlagsSupercruise,Flags2FsdScoActive,0),(FlagsInMainShip|FlagsSupercruise,0,2)):
            self.status(Flags=flags,Flags2=flags2,GuiFocus=focus)
            with self.assertRaises(Rejected):self.proof()
    def test_native_sca_exact_target_releases_align_guard(self):
        p=self.proof();self.status(Flags2=Flags2SupercruiseAssistActive)
        self.assertEqual(station_status_state(self.root,p,foreground=True).kind,'native_sca_handoff')
        self.assertFalse(station_context_ok(self.root,p,foreground=True))
        self.assertEqual(station_handoff_probe(self.root,p,foreground=lambda:True).kind,'native_sca_handoff')
    def test_sca_wrong_target_or_unsafe_not_handoff(self):
        p=self.proof()
        for changes in ({'Flags2':Flags2SupercruiseAssistActive,'Destination':dict(DEST,Body=22)},{'Flags2':Flags2SupercruiseAssistActive,'Flags':FlagsInMainShip|FlagsSupercruise|FlagsOverHeating},{'Flags2':Flags2SupercruiseAssistActive|Flags2FsdScoActive}):
            self.status(**changes);self.assertEqual(station_status_state(self.root,p,foreground=True).kind,'blocked')
    def test_handoff_probe_transient_reread_only(self):
        p=self.proof()
        with patch('station_align_evidence.station_status_state',side_effect=[StationStatus('transient','torn write'),StationStatus('native_sca_handoff')]) as state:
            self.assertEqual(station_handoff_probe(self.root,p,foreground=lambda:True).kind,'native_sca_handoff');self.assertEqual(state.call_count,2)
        with patch('station_align_evidence.station_status_state',return_value=StationStatus('blocked','wrong target')) as state:
            self.assertEqual(station_handoff_probe(self.root,p,foreground=lambda:True).kind,'blocked');state.assert_called_once()
    def test_pending_journal_rejected(self):
        with self.j.open('a') as f:f.write('{')
        with self.assertRaises(Rejected):self.proof()

class CliAndWorkerTests(unittest.TestCase):
    def proof(self):return StationProof(SYSTEM,21,DEST['Name'],'StationONeilCylinder','fixture:1',1,1,1)
    def make_cli(self):
        ui,data,events=CliGuiTests().make();ui.ed_ap.jn=types.SimpleNamespace(current_log='C:/fake/Journal.log');data.update(flags=FlagsInMainShip|FlagsSupercruise,destination=DEST.copy());return ui,data,events
    def test_cli_align_station_requires_verified_journal_and_no_jump(self):
        ui,data,events=self.make_cli()
        with patch('station_align_evidence.verify_local_station_target',return_value=self.proof()) as verify:
            result=methods()['cli_start'](ui,'align')
        self.assertTrue(result['accepted']);self.assertEqual(ui.ed_ap._rt_cli_station_proof,self.proof());verify.assert_called_once()
        ui,data,events=self.make_cli()
        with patch('station_align_evidence.verify_local_station_target') as verify:
            result=methods()['cli_start'](ui,'jump')
        self.assertFalse(result['accepted']);verify.assert_not_called();self.assertFalse(events)
    def test_cli_unverified_station_no_start(self):
        ui,data,events=self.make_cli()
        with patch('station_align_evidence.verify_local_station_target',side_effect=Rejected('not a station')):
            result=methods()['cli_start'](ui,'align')
        self.assertFalse(result['accepted']);self.assertFalse(events)
    def test_cli_local_outside_supercruise_no_start(self):
        ui,data,events=self.make_cli();data['flags']=FlagsInMainShip
        self.assertFalse(methods()['cli_start'](ui,'align')['accepted']);self.assertFalse(events)
    def make_worker(self,mode='align',proof=True):
        ap,data,calls=Integration().make_ap();ap.jn=types.SimpleNamespace(current_log='C:/fake/Journal.log');ap._rt_cli_mode=mode;ap._rt_cli_station_proof=self.proof() if proof else None
        data.update(Flags=FlagsInMainShip|FlagsSupercruise,Flags2=0,Destination_System=SYSTEM.address,Destination_Body=21,Destination_Name=DEST['Name'])
        return ap,data,calls
    def test_station_worker_only_align_then_stop(self):
        f=functions();ap,data,calls=self.make_worker();ap.realtime_align=lambda r:f['realtime_align'](ap,r)
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}),patch('station_align_evidence.verify_local_station_target',return_value=self.proof()),patch('station_align_evidence.station_status_state',return_value=StationStatus('align')),patch('station_align_evidence.station_handoff_probe',return_value=StationStatus('align')):
            with self.assertRaises(StopTest):f['mnvr_to_target'](ap,None)
        self.assertIn(('throttle',0),calls);self.assertNotIn(('throttle',100),calls);self.assertFalse(any(c[0]=='key' for c in calls));self.assertEqual(ap._rt_cli_result,'alignment_confirmed')
    def test_station_worker_missing_proof_or_jump_mode_no_input(self):
        for mode,proof in (('align',False),('jump',True)):
            f=functions();ap,data,calls=self.make_worker(mode,proof)
            with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}):self.assertFalse(f['realtime_align'](ap,None))
            self.assertFalse(any(c[0] in ('throttle','key') for c in calls))
    def test_station_worker_guard_lost_no_input(self):
        f=functions();ap,data,calls=self.make_worker()
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}),patch('station_align_evidence.verify_local_station_target',return_value=self.proof()),patch('station_align_evidence.station_status_state',return_value=StationStatus('blocked','unsafe state')),patch('station_align_evidence.station_handoff_probe',return_value=StationStatus('blocked','unsafe state')):self.assertFalse(f['realtime_align'](ap,None))
        self.assertFalse(any(c[0] in ('throttle','key') for c in calls))

    def test_native_sca_before_zero_throttle_stops_with_handoff(self):
        f=functions();ap,data,calls=self.make_worker();ap.realtime_align=lambda r:f['realtime_align'](ap,r)
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}),patch('station_align_evidence.verify_local_station_target',return_value=self.proof()),patch('station_align_evidence.station_status_state',return_value=StationStatus('native_sca_handoff')),patch('station_align_evidence.station_handoff_probe',return_value=StationStatus('native_sca_handoff')):
            with self.assertRaises(StopTest):f['mnvr_to_target'](ap,None)
        self.assertEqual(ap._rt_cli_result,'native_sca_handoff');self.assertFalse(any(c[0] in ('throttle','key') for c in calls))
    def test_native_sca_during_lease_stops_then_probe(self):
        f=functions();ap,data,calls=self.make_worker();ap.config['RealtimeSmooth']=True;ap.jn.ship_state=lambda:{};ap.realtime_align=lambda r:f['realtime_align'](ap,r)
        ap.get_nav_offset=lambda *_a,**_k:{'pit':10.,'yaw':8.,'z':1,'confidence':.95}
        ap.get_target_offset=lambda *_a,**_k:{'pit':10.,'yaw':8.,'occ':False,'confidence':.95}
        history=[]
        class FakeLeases:
            def __init__(self,*a):pass
            def update(self,p):history.append('lease_rejected');return False
            def close(self):history.append('released')
        class FakeWatchdog:
            def __init__(self,*a):pass
            def __enter__(self):history.append('watchdog')
            def __exit__(self,*a):history.append('watchdog_end')
        f['realtime_align'].__globals__.update(KeyLeases=FakeLeases,LeaseWatchdog=FakeWatchdog)
        def probe(*a,**k):
            self.assertEqual(history[-1],'released');history.append('read_only_probe');return StationStatus('native_sca_handoff')
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}),patch('station_align_evidence.verify_local_station_target',return_value=self.proof()),patch('station_align_evidence.station_status_state',return_value=StationStatus('align')),patch('station_align_evidence.station_handoff_probe',side_effect=probe):
            with self.assertRaises(StopTest):f['mnvr_to_target'](ap,None)
        self.assertEqual(ap._rt_cli_result,'native_sca_handoff');self.assertEqual(history,['watchdog','lease_rejected','released','read_only_probe','watchdog_end'])
        self.assertEqual([x for x in calls if x[0]=='throttle'],[('throttle',0)]);self.assertFalse(any(x[0]=='key' for x in calls))
    def test_unsafe_probe_not_handoff(self):
        f=functions();ap,data,calls=self.make_worker()
        with patch.dict(sys.modules,{'win32gui':types.SimpleNamespace(FindWindow=lambda *a:1,GetForegroundWindow=lambda:1)}),patch('station_align_evidence.verify_local_station_target',return_value=self.proof()),patch('station_align_evidence.station_status_state',return_value=StationStatus('transient','torn')),patch('station_align_evidence.station_handoff_probe',return_value=StationStatus('blocked','wrong target')):
            self.assertFalse(f['realtime_align'](ap,None))
        self.assertFalse(ap._rt_native_sca_handoff);self.assertFalse(any(c[0] in ('throttle','key') for c in calls))

if __name__=='__main__':unittest.main()
