import tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import live_hud_profile as h
from trade_snapshot_adapter import Rejected

class LiveProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.profile_file=Path(self.tmp.name)/'profiles.json'
        self.profile_file.write_text('{"schema_version":1,"profiles":[]}',encoding='utf-8')
        self.rows=[{'event':'Fileheader','language':'Russian/RU'},{'event':'LoadGame','ShipID':12},
                   {'event':'Loadout','Ship':'type6','ShipID':12,'ShipIdent':'DEMO-T6'}]
        self.adapter=SimpleNamespace(cursor='x',initialize=lambda:SimpleNamespace(ship_id=12,loadout=SimpleNamespace(ship='type6')))
        self.layout={'width':2560,'height':1600,'language':'Russian/RU'}
    def run_profile(self,shape=(1600,2560),cursor='x'):
        batch=SimpleNamespace(cursor=cursor,pending_line=False,capped=False,records=[SimpleNamespace(data=d) for d in self.rows])
        with patch.object(h,'JumpEvidenceAdapter',return_value=self.adapter),patch.object(h,'_latest_session_cursor',return_value='start'),patch.object(h,'read_events',return_value=batch),patch.object(h,'read_graphics_layout',return_value=self.layout),patch.object(h,'PROFILE_FILE',self.profile_file),patch.object(h,'select_profile',return_value={'profile_id':'exact'}) as sel:
            result=h.resolve_profile(Path('.'),Path('.'),shape)
            sel.assert_called_once()
            self.assertEqual(sel.call_args[0][1],{'type':'type6','id':12,'ident':'DEMO-T6'})
            return result
    def test_exact(self):self.assertEqual(self.run_profile(),'exact')
    def test_changed_journal(self):
        with self.assertRaises(Rejected):self.run_profile(cursor='different')
    def test_wrong_ship(self):
        self.rows[-1]['ShipID']=6
        with self.assertRaises(Rejected):self.run_profile()
    def test_missing_header(self):
        self.rows.pop(0)
        with self.assertRaises(Rejected):self.run_profile()
    def test_wrong_frame_size(self):
        with self.assertRaises(Rejected):self.run_profile((1066,1706))
if __name__=='__main__':unittest.main()
