"""Offline-only checks for the narrow native departure entry point."""
import json,tempfile,unittest
from argparse import Namespace
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch
import departure_live_once as live
from trade_snapshot_adapter import Rejected

class NativeDeparturePreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.route={'timestamp':'2026-12-27T20:36:50Z','event':'NavRoute','Route':[
          {'StarSystem':live.TARGET.current.name,'SystemAddress':live.TARGET.current.address},
          {'StarSystem':live.TARGET.next_system.name,'SystemAddress':live.TARGET.next_system.address}]}
        self.status={'timestamp':'2026-12-27T20:37:11Z','GuiFocus':0,
          'Destination':{'System':live.TARGET.next_system.address,'Name':live.TARGET.next_system.name}}
    def invoke(self):
        (self.root/'NavRoute.json').write_text(json.dumps(self.route),encoding='utf-8')
        with patch.object(live,'DIR',self.root),patch.object(live,'status_snapshot',return_value=self.status):
            return live.route_status()
    def test_exact_route(self):
        self.assertEqual(self.invoke(),(self.route,self.status))
    def test_route_clear(self):
        self.route['event']='NavRouteClear';self.route['Route']=[]
        with self.assertRaises(Rejected):self.invoke()
    def test_stale_recalculated_wrong_hops(self):
        self.route['Route'].insert(1,{'StarSystem':'other','SystemAddress':1})
        with self.assertRaises(Rejected):self.invoke()
    def test_same_name_wrong_id(self):
        self.status['Destination']['System']=1
        with self.assertRaises(Rejected):self.invoke()
    def test_focus_map(self):
        self.status['GuiFocus']=6
        with self.assertRaises(Rejected):self.invoke()
    def test_stale_status(self):
        self.status['timestamp']='2026-12-27T20:36:04Z'
        with self.assertRaises(Rejected):self.invoke()
    def test_ocr_retry_is_read_only_bounded(self):
        b=object(); result=object()
        with patch.object(live,'capture',side_effect=[Rejected('exact selected Auto Launch OCR missing'),result]) as cap,patch.object(live,'baseline',return_value=(b,None)):
            self.assertIs(live.capture_with_retry(None,b),result);self.assertEqual(cap.call_count,2)
        with patch.object(live,'capture',side_effect=Rejected('exact selected Auto Launch OCR missing')) as cap,patch.object(live,'baseline',return_value=(b,None)):
            with self.assertRaises(Rejected):live.capture_with_retry(None,b)
            self.assertEqual(cap.call_count,3)
        with patch.object(live,'capture',side_effect=Rejected('route/status/window changed during OCR')) as cap:
            with self.assertRaises(Rejected):live.capture_with_retry(None,b)
            self.assertEqual(cap.call_count,1)
    def test_ocr_retry_never_crosses_baseline(self):
        b=object()
        with patch.object(live,'capture',side_effect=Rejected('exact selected Auto Launch OCR missing')) as cap,patch.object(live,'baseline',return_value=(object(),None)):
            with self.assertRaises(Rejected):live.capture_with_retry(None,b)
            self.assertEqual(cap.call_count,1)
    def test_direct_path_rejects_uncalibrated_identity_before_capture(self):
        b=SimpleNamespace(target=live.TARGET,ship_id=live.TARGET.ship_id)
        with patch.object(live,'live_frame') as capture:
            with self.assertRaises(Rejected):live.capture_direct_hennepin(None,b)
            capture.assert_not_called()
    def test_explicit_target_type6_only(self):
        a=Namespace(origin_system='Anandini',origin_address=5581209342674,station='Hennepin Terminal',market_id=3226702336,next_system='Pegasi Sector ID-G a12-3',next_address=58129697753944)
        t=live.explicit_target(a)
        self.assertEqual((t.ship_id,t.ship_type,t.ship_ident),(12,'type6','DEMO-T6'))
        self.assertEqual(t.current.name,'Anandini');self.assertEqual(t.next_system.address,58129697753944)
        a.next_address=None
        with self.assertRaises(Rejected):live.explicit_target(a)
    def test_explicit_target_invalid_identity(self):
        a=Namespace(origin_system='A',origin_address=1,station='B',market_id=3,next_system='C',next_address=1)
        with self.assertRaises(Rejected):live.explicit_target(a)
    def test_exclusive_checkpoint(self):
        p=self.root/'claim.json';live.write_once(p,{'phase':'issued'})
        with self.assertRaises(FileExistsError):live.write_once(p,{'phase':'retry'})
        self.assertEqual(json.loads(p.read_bytes()),{'phase':'issued'})
if __name__=='__main__':unittest.main()
