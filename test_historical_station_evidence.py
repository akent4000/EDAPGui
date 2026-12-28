import json,tempfile,time,unittest
from dataclasses import replace
from pathlib import Path
from datetime import datetime,timezone
from historical_station_evidence import *
SYS=System("Anandini",5581209342674);BODY=13;NAME="Hennepin Terminal";MID=3226702336;D={"System":SYS.address,"Body":BODY,"Name":NAME};ID=(SYS.address,BODY,NAME)
def stamp(t):return datetime.fromtimestamp(t,timezone.utc).isoformat().replace('+00:00','Z')
class TestHistory(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.wall=int(time.time());self.old=self.wall-3600;self.current=self.wall-10
        self.oldfile=self.root/'Journal.2026-01-01T120000.01.log';self.newfile=self.root/'Journal.2026-01-01T130000.01.log'
        self.history=[('LoadGame',0,{}),('FSDJump',1,{'StarSystem':SYS.name,'SystemAddress':SYS.address}),('FSSSignalDiscovered',2,{'SystemAddress':SYS.address,'SignalName':NAME,'SignalType':'StationCoriolis','IsStation':True}),('SupercruiseDestinationDrop',3,{'Type':NAME,'Threat':0,'MarketID':MID}),('SupercruiseExit',5,{'StarSystem':SYS.name,'SystemAddress':SYS.address,'Body':NAME,'BodyID':BODY,'BodyType':'Station','Taxi':False,'Multicrew':False}),('DockingGranted',6,{'StationName':NAME,'MarketID':MID,'LandingPad':32}),('Docked',20,{'StationName':NAME,'StarSystem':SYS.name,'SystemAddress':SYS.address,'MarketID':MID,'StationType':'Coriolis','Taxi':False,'Multicrew':False}),('Shutdown',30,{})]
        self.write_old();self.write_current();self.status(2)
        self.rec={'classification':'navigation_row','exact_target':True,'locked':True,'calibrated_layout':True,'target':NAME,'frame_id':'a'*64,'row':{'text':'< Hennepin Terminal >','confidence':.99}}
    def tearDown(self):self.tmp.cleanup()
    def write(self,path,records,base):
        path.write_text(''.join(json.dumps(dict(d,event=k,timestamp=stamp(base+t)))+'\n' for k,t,d in records),encoding='utf-8')
    def write_old(self):self.write(self.oldfile,self.history,self.old)
    def write_current(self,extra=()):self.write(self.newfile,[('LoadGame',0,{}),('FSDJump',2,{'StarSystem':SYS.name,'SystemAddress':SYS.address}),*extra],self.current)
    def status(self,focus,dest=D):
        (self.root/'Status.json').write_text(json.dumps({'event':'Status','timestamp':stamp(self.wall),'Flags':FlagsInMainShip|FlagsSupercruise,'Flags2':0,'GuiFocus':focus,'Destination':dest}),encoding='utf-8')
    def ui(self,rec=None):return build_locked_ui(self.root,D,self.rec if rec is None else rec,captured_at=10,game_hwnd=1,foreground_hwnd=1,now=11)
    def verify(self,ui=None,now=14):
        ui=ui or self.ui();self.status(0);return verify_historical_station_target(self.root,D,foreground=True,ui=ui,game_hwnd=1,foreground_hwnd=1,now=now)
    def test_exact_hennepin_history(self):
        h=historical_identity(self.root,SYS,BODY,NAME,before=self.current+2);self.assertEqual(h.market_id,MID);self.assertEqual(h.body,13);self.assertEqual(h.signal_type,'StationCoriolis')
    def test_historical_not_current_proof(self):
        p=self.verify();self.assertIsInstance(p,HistoricalStationProof);self.assertLess(p.journal_time,p.location_time);self.assertEqual(p.historical.market_id,MID);self.assertEqual(p.identity,ID)
        q=revalidate_historical_station_target(self.root,D,p,foreground=True,game_hwnd=1,foreground_hwnd=1,now=15);self.assertEqual(p,q)
    def test_unselected_ui_rejected(self):
        with self.assertRaises(Rejected):self.ui(dict(self.rec,locked=False))
    def test_wrong_ui_name_rejected(self):
        with self.assertRaises(Rejected):self.ui(dict(self.rec,target='Witt Town'))
    def marker_rec(self):
        glyph={'verified':True,'xor':3,'core_miss':0,'outside_1px':0}
        return dict(self.rec,selected_row=1,row={'text':'< Hennepin Terminal','confidence':.97},name_ocr={'text':NAME,'confidence':.98},locked_marker_evidence={'method':'calibrated Hennepin Type6 independent left/right glyph masks','left':dict(glyph),'right':dict(glyph)})
    def test_independent_brackets_exact_marker_free(self):
        ui=self.ui(self.marker_rec());self.assertEqual(ui.identity,ID);self.assertEqual(ui.confidence,.97)
    def test_missing_or_damaged_bracket_rejected(self):
        r=self.marker_rec();r['locked_marker_evidence']['right']['xor']=6
        with self.assertRaisesRegex(Rejected,'brackets unverified'):self.ui(r)
    def test_marker_free_name_mismatch_rejected(self):
        r=self.marker_rec();r['name_ocr']['text']='Hennepin TerminaI'
        with self.assertRaisesRegex(Rejected,'brackets unverified'):self.ui(r)
    def test_expired_ui(self):
        ui=self.ui();self.status(0)
        with self.assertRaisesRegex(Rejected,'expired'):self.verify(ui,now=30)
    def test_body_id_mismatch(self):
        self.history[4][2]['BodyID']=99;self.write_old()
        with self.assertRaisesRegex(Rejected,'BodyID'):self.verify()
    def test_market_mismatch(self):
        self.history[6][2]['MarketID']=99;self.write_old()
        with self.assertRaisesRegex(Rejected,'MarketID'):self.verify()
    def test_moving_carrier_not_eligible(self):
        self.history[2][2]['SignalType']='StationFleetCarrier';self.history[6][2]['StationType']='FleetCarrier';self.write_old()
        with self.assertRaisesRegex(Rejected,'fixed orbital station'):self.verify()
    def test_name_only_not_enough(self):
        self.history=[x for x in self.history if x[0] not in ('SupercruiseExit','DockingGranted')];self.write_old()
        with self.assertRaises(Rejected):self.verify()
    def test_no_current_signal_prefer_normal(self):
        self.write_current([('FSSSignalDiscovered',3,{'SystemAddress':SYS.address,'SignalName':NAME,'SignalType':'StationCoriolis','IsStation':True})])
        with self.assertRaisesRegex(Rejected,'ordinary verifier'):self.ui()
    def test_current_destination_changed(self):
        ui=self.ui();self.status(0,dict(D,Body=14))
        with self.assertRaisesRegex(Rejected,'changed'):verify_historical_station_target(self.root,D,foreground=True,ui=ui,game_hwnd=1,foreground_hwnd=1,now=14)
    def test_ui_proof_wrong_visit(self):
        ui=self.ui();self.write_current([('FSDJump',3,{'StarSystem':SYS.name,'SystemAddress':SYS.address})]);self.status(0)
        with self.assertRaisesRegex(Rejected,'different current visit'):self.verify(ui)
    def test_incomplete_journal_rejected(self):
        with self.newfile.open('ab') as f:f.write(b'{')
        with self.assertRaises(Rejected):self.ui()
if __name__=='__main__':unittest.main()
