"""Synthetic fixture-only service review regression; nothing calls real capture."""
from datetime import datetime,timezone
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from type9_service_review_cli import review,_stable_json
from game_hud_diagnostic import Window
from test_type9_full_proof_synthetic import synthetic,FakeOCR
from type9_full_service_candidate import FULL_LABELS
from station_service_recognition import REFUEL_LABEL,TILES
from station_service_runtime import DOCKED,MAIN

PROFILE='a'*64
SYSTEM='Synthetic system'
STATION='Synthetic station'
ADDRESS=1000001
MARKET=1000002
SHIP_ID=1000003
IDENT='TEST-ID'

class Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.log=self.root/'Journal.20000101000000.01.log'
        self.now=time.time()
        self.docked=int(self.now)-7200
        self.clock=20.
        self.scope=self.root/'scope.json'
        self.rawscope=dict(schema_version=1,profile_id=PROFILE,system=SYSTEM,system_address=ADDRESS,
                           station=STATION,market_id=MARKET)
        self.write(self.scope,self.rawscope)
        self.add('Fileheader',self.docked-20,language='Russian/RU')
        self.add('LoadGame',self.docked-19,ShipID=SHIP_ID,Ship='type9')
        self.add('Location',self.docked-18,StarSystem=SYSTEM,SystemAddress=ADDRESS,Docked=False)
        self.add('Loadout',self.docked-17,Ship='type9',ShipID=SHIP_ID,ShipIdent=IDENT,
                 FuelCapacity={'Main':64},Modules=[{'Slot':'FrameShiftDrive','Item':'int_hyperdrive_size6_class5'}])
        self.add('Docked',self.docked,StarSystem=SYSTEM,SystemAddress=ADDRESS,StationName=STATION,
                 MarketID=MARKET,Taxi=False,Multicrew=False)
        # Existing service receipt: observation must not replay it or imply a fresh gate.
        self.add('RefuelAll',self.docked+2,Cost=100)
        self.state=dict(timestamp=self.ts(self.docked+3),Flags=DOCKED|MAIN,Flags2=0,GuiFocus=0,
                        Balance=999999,Destination=dict(System=ADDRESS,Name=STATION,Body=4))
        self.status=self.root/'Status.json'
        self.write_status()
        self.w=Window(101,102,'Elite - Dangerous (CLIENT)','EliteDangerous64.exe',
                      True,True,False,(0,0,2560,1600))
        self.frame=synthetic()
        self.calls={'capture':0,'profile':0,'ocr':0}
    def ts(self,stamp):return datetime.fromtimestamp(stamp,timezone.utc).isoformat()
    def write(self,p,data):p.write_text(json.dumps(data),encoding='utf-8')
    def write_status(self):
        self.write(self.status,self.state)
        os.utime(self.status,(self.docked+3,self.docked+3))
    def add(self,event,stamp=None,**data):
        with self.log.open('a',encoding='utf-8') as f:
            f.write(json.dumps(dict(event=event,timestamp=self.ts(self.docked+4 if stamp is None else stamp),**data))+'\n')
    def capture(self):
        self.calls['capture']+=1
        return self.frame,self.clock,self.w
    def profile(self,*a):
        self.calls['profile']+=1
        return PROFILE
    def call(self,action='refuel',ocr=None,**kwargs):
        return review(action=action,directory=self.root,graphics=self.root,
                      scope_reader=lambda:_stable_json(self.scope),capture=self.capture,
                      window_reader=lambda:self.w,ocr=ocr or FakeOCR(FULL_LABELS[action],'100%'),
                      profile_resolver=kwargs.pop('profile_resolver',self.profile),
                      mono=lambda:self.clock,wall=lambda:self.now,**kwargs)
    def assert_block(self,r,reason=None):
        self.assertTrue(r['diagnostic_only'])
        self.assertFalse(r['authorization'])
        self.assertFalse(r['selected_full_label'])
        if reason:self.assertEqual(r['result'],reason)
    def test_old_unchanged_status_after_actual_dock_and_existing_receipt(self):
        files={p.name:p.read_bytes() for p in self.root.iterdir()}
        r=self.call()
        self.assertTrue(r['selected_full_label'],r)
        self.assertFalse(r['authorization'])
        self.assertEqual(self.calls['capture'],1)
        self.assertEqual(self.calls['profile'],2)
        self.assertEqual(files,{p.name:p.read_bytes() for p in self.root.iterdir()})
        raw=json.dumps(r)
        for private in (PROFILE,SYSTEM,STATION,str(ADDRESS),str(MARKET),IDENT,'999999'):
            self.assertNotIn(private,raw)
    def test_three_actions_current_same_frame_only(self):
        for action in ('refuel','repair','restock'):
            self.frame=synthetic(action)
            r=self.call(action)
            self.assertTrue(r['selected_full_label'],r)
            self.assertFalse(r['authorization'])
    def test_explicit_repair_line_keeps_final_freshness_and_context(self):
        from nav_fixture_recognition import Text
        self.frame=synthetic('repair')
        def line(img):
            return Text(FULL_LABELS['repair'] if img.shape[0]==112 else '100%',.99)
        r=self.call('repair',ocr=FakeOCR(),repair_line=line)
        self.assertTrue(r['selected_full_label'],r)
        self.assertFalse(r['authorization'])
        def slow(img):
            self.clock+=.80
            return line(img)
        self.assert_block(self.call('repair',ocr=FakeOCR(),repair_line=slow),'frame_stale_after_review')
        def change(img):
            self.state['Balance']+=1
            self.write_status()
            return line(img)
        self.assert_block(self.call('repair',ocr=FakeOCR(),repair_line=change),'status_changed')
    def test_nonrepair_review_does_not_invoke_repair_reader(self):
        def bad(img):self.fail('repair reader must not be used')
        self.assertTrue(self.call('refuel',repair_line=bad)['selected_full_label'])
        self.frame=synthetic('restock')
        self.assertTrue(self.call('restock',repair_line=bad)['selected_full_label'])
    def test_cli_repair_flag_rejects_other_action(self):
        import contextlib,io
        from type9_service_review_cli import main
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as exc:
                main(['--live','--journal-dir',str(self.root),'--graphics-dir',str(self.root),
                      '--review-calibration',str(self.scope),'--action','refuel','--repair-line-ocr'])
        self.assertEqual(exc.exception.code,2)

    def test_slow_ocr_refused_even_when_proof_valid(self):
        base=FakeOCR(FULL_LABELS['refuel'])
        def slow(img,name):
            self.clock+=1.51
            return FakeOCR.image_ocr(base,img,name)
        base.image_ocr=slow
        self.assert_block(self.call(ocr=base),'frame_stale_after_review')
    def test_final_profile_resolution_time_counts(self):
        def slow(*args):
            self.calls['profile']+=1
            if self.calls['profile']==2:self.clock+=1.51
            return PROFILE
        self.assert_block(self.call(profile_resolver=slow),'frame_stale_after_review')
    def test_journal_advance_and_rotation(self):
        base=FakeOCR(FULL_LABELS['refuel'])
        def advance(img,name):
            self.add('CrewWage',Cost=1)
            return FakeOCR.image_ocr(base,img,name)
        base.image_ocr=advance
        self.assert_block(self.call(ocr=base),'journal_advanced_or_rotated')
        base=FakeOCR(FULL_LABELS['refuel'])
        def rotate(img,name):
            (self.root/'Journal.20000101000000.02.log').touch()
            return FakeOCR.image_ocr(base,img,name)
        base.image_ocr=rotate
        self.assert_block(self.call(ocr=base),'journal_advanced_or_rotated')
    def test_torn_journal_refused_before_capture(self):
        with self.log.open('ab') as f:f.write(b'{')
        self.assert_block(self.call(),'journal_incomplete_or_changed')
        self.assertEqual(self.calls['capture'],0)
    def test_mismatched_station(self):
        self.state['Destination']['Name']='Different station'
        self.write_status()
        self.assert_block(self.call(),'status_dock_or_cockpit_mismatch')
        self.assertEqual(self.calls['capture'],0)
    def test_wrong_expected_station(self):
        self.rawscope['station']='Different station';self.write(self.scope,self.rawscope)
        self.assert_block(self.call(),'dock_station_mismatch')
    def test_foreign_window(self):
        self.w=replace(self.w,process='foreign.exe')
        self.assert_block(self.call())
        self.assertEqual(self.calls['capture'],0)
    def test_stale_status_predates_actual_dock(self):
        self.state['timestamp']=self.ts(self.docked-1);self.write_status()
        self.assert_block(self.call(),'status_predates_dock_or_future')
        self.assertEqual(self.calls['capture'],0)
    def test_future_status_refused(self):
        self.state['timestamp']=self.ts(self.now+60);self.write_status()
        self.assert_block(self.call(),'status_predates_dock_or_future')
    def test_changed_status_after_ocr(self):
        base=FakeOCR(FULL_LABELS['refuel'])
        def change(img,name):
            self.state['Balance']+=1;self.write_status()
            return FakeOCR.image_ocr(base,img,name)
        base.image_ocr=change
        self.assert_block(self.call(ocr=base),'status_changed')
    def test_profile_missing_or_changed(self):
        self.assert_block(self.call(profile_resolver=lambda *a:None),'current_profile_unreviewed_or_changed')
        self.assertEqual(self.calls['capture'],0)
        def changed(*args):
            self.calls['profile']+=1
            return PROFILE if self.calls['profile']==1 else 'b'*64
        self.assert_block(self.call(profile_resolver=changed),'current_profile_unreviewed_or_changed')
    def test_missing_expected_calibration(self):
        self.scope.unlink()
        self.assert_block(self.call())
        self.assertEqual(self.calls['capture'],0)
    def test_unknown_or_paid_or_wrong_selection(self):
        self.assert_block(self.call(ocr=FakeOCR('unknown')),'selected_full_label_unverified')
        self.frame=synthetic(selected=False)
        l,t,r,b=TILES[0];self.frame[t:b,l:r]=(0,150,240)
        self.assert_block(self.call(ocr=FakeOCR(REFUEL_LABEL+' 60 KP.')),'payable_or_conflicting_quote')
        self.frame=synthetic('restock')
        self.assert_block(self.call('refuel',ocr=FakeOCR(FULL_LABELS['restock'])),'selected_full_label_unverified')
    def test_dock_interruption_and_location_only(self):
        self.add('Undocked')
        self.assert_block(self.call(),'dock_visit_interrupted')
        self.add('LoadGame',Ship='type9',ShipID=SHIP_ID)
        self.add('Location',Docked=True,StarSystem=SYSTEM,SystemAddress=ADDRESS,StationName=STATION,MarketID=MARKET)
        self.assert_block(self.call(),'actual_current_dock_missing')
    def test_ship_changed_after_visit(self):
        self.add('ShipyardSwap',ShipID=42)
        self.assert_block(self.call(),'dock_visit_interrupted')
    def test_foreground_changes_after_capture(self):
        base=FakeOCR(FULL_LABELS['refuel'])
        def move(img,name):
            self.w=replace(self.w,hwnd=103)
            return FakeOCR.image_ocr(base,img,name)
        base.image_ocr=move
        self.assert_block(self.call(ocr=base),'window_changed')

    def test_real_profile_resolver_on_synthetic_graphics_and_journal(self):
        from ship_hud_calibration import read_graphics_layout,profile_id
        from live_hud_profile import resolve_profile
        from xml.etree.ElementTree import Element,SubElement,tostring
        def xml(name,fields,attrs=None):
            top=Element('Graphics',attrs or {})
            for key,val in fields.items():SubElement(top,key).text=str(val)
            (self.root/name).write_bytes(tostring(top))
        xml('Settings.xml',dict(PresetName='Custom',FOV='60',StereoscopicMode=0,
                                GammaOffset='0',DisableGuiEffects='true',DisableCameraShake='true',HeadBobScale='0'))
        xml('DisplaySettings.xml',dict(ScreenWidth=2560,ScreenHeight=1600,FullScreen=0))
        xml('Custom.4.5.fxcfg',dict(AAMode=0,SSAAMultiplier='1',ResolutionSetting=0,
                                   UpscalingQuality=0,GUIColourQuality=0),dict(PresetName='Custom'))
        xml('GraphicsConfigurationOverride.xml',{})
        layout=read_graphics_layout(self.root,'Russian/RU')
        ship={'type':'type9','id':SHIP_ID,'ident':IDENT}
        pid=profile_id(ship,layout)
        profiles=self.root/'profiles.json'
        self.write(profiles,{'schema_version':1,'profiles':[dict(profile_id=pid,ship=ship,layout=layout,regions={},fixtures=[])]})
        self.rawscope['profile_id']=pid;self.write(self.scope,self.rawscope)
        with patch('live_hud_profile.PROFILE_FILE',profiles):
            result=self.call(profile_resolver=resolve_profile)
        self.assertTrue(result['selected_full_label'],result)
        self.assertFalse(result['authorization'])
    def test_dpi_awareness_before_first_live_review_query(self):
        import contextlib,io
        from type9_service_review_cli import main
        local=self.root/'.paddlex'/'official_models'
        for name in ('cyrillic_PP-OCRv5_mobile_rec','PP-OCRv5_mobile_det'):
            d=local/name;d.mkdir(parents=True)
            for filename in ('inference.json','inference.pdiparams'):(d/filename).touch()
        order=[]
        def fake_review(**kwargs):
            order.append('review')
            return {'diagnostic_only':True,'authorization':False,'selected_full_label':True,'result':'synthetic'}
        with patch('pathlib.Path.home',return_value=self.root),patch('type9_service_review_cli.initialize_dpi_awareness',side_effect=lambda:order.append('dpi')),patch('nav_fixture_recognition.standalone_ocr',side_effect=lambda:order.append('ocr')),patch('type9_service_review_cli.review',side_effect=fake_review),contextlib.redirect_stdout(io.StringIO()):
            code=main(['--live','--journal-dir',str(self.root),'--graphics-dir',str(self.root),
                       '--review-calibration',str(self.scope),'--action','refuel'])
        self.assertEqual(code,0)
        self.assertEqual(order,['dpi','ocr','review'])
if __name__=='__main__':unittest.main()
