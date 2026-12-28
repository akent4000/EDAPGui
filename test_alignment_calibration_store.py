import tempfile,unittest,json
from pathlib import Path
from alignment_calibration_store import *
class CacheTests(unittest.TestCase):
    def setUp(self):
        self.ship={'type':'type9','ship_id':6,'alignment_loadout':'abc','cargo_capacity':784}
        self.status={'Flags':0,'Pips':{'engine':4},'Cargo':0}
    def test_isolation(self):
        key=profile_key(self.ship,self.status)
        for change in ({'ship_id':7},{'alignment_loadout':'xyz'}):
            self.assertNotEqual(key,profile_key({**self.ship,**change},self.status))
        for change in ({'Flags':16},{'Cargo':784},{'Pips':{'engine':2}}):
            self.assertNotEqual(key,profile_key(self.ship,{**self.status,**change}))
        self.assertIsNone(profile_key({'type':'type9'},self.status))
        self.assertEqual(key,profile_key(self.ship,{'Flags':0,'pips':{'engine':4},'Pips':None,'Cargo':0}))
    def test_fingerprint_reacts_to_thruster_and_mass(self):
        a={'UnladenMass':948.9,'Modules':[{'Slot':'MainEngines','Item':'a'}]}
        self.assertEqual(loadout_fingerprint(a),loadout_fingerprint({**a,'ShipID':1}))
        self.assertNotEqual(loadout_fingerprint(a),loadout_fingerprint({**a,'UnladenMass':1000}))
        self.assertNotEqual(loadout_fingerprint(a),loadout_fingerprint({**a,'Modules':[{'Slot':'MainEngines','Item':'b'}]}))
    def test_roundtrip_corruption_and_replacement(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'cache.json';k=profile_key(self.ship,self.status)
            self.assertIsNone(load_calibration(p,k));self.assertTrue(save_calibration(p,k,{'rate':4}))
            self.assertEqual(load_calibration(p,k),{'rate':4});self.assertTrue(save_calibration(p,k,{'rate':8}))
            self.assertEqual(load_calibration(p,k),{'rate':8});self.assertFalse(list(Path(td).glob('*.tmp')))
            p.write_text('{');self.assertIsNone(load_calibration(p,k))
    def test_bounded_profiles(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'cache.json'
            for i in range(70):save_calibration(p,str(i),{'x':i})
            self.assertEqual(len(json.loads(p.read_text())['profiles']),64)
            self.assertIsNone(load_calibration(p,'0'))
