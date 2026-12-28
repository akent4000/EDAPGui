"""Synthetic fixture-only end-to-end warm observation tests, real clocks and profile resolver."""
from dataclasses import replace
from pathlib import Path
import time
import unittest
from unittest.mock import patch
from xml.etree.ElementTree import Element,SubElement,tostring

import test_type9_service_review_cli as review_fixture
from test_type9_service_review_cli import SYSTEM,STATION,ADDRESS,MARKET,SHIP_ID,IDENT
from test_type9_service_neutral import frame as neutral_frame
from test_type9_full_proof_synthetic import synthetic
from trade_dialog_recognition import Text as LineText
from type9_full_service_candidate import FULL_LABELS,ACTIONS
from type9_service_navigation import NEUTRAL_LABEL,ServiceNavigationReview
from station_service_recognition import TILES,REFUEL_LABEL
from ship_hud_calibration import read_graphics_layout,profile_id
from type9_service_review_cli import ReviewBlocked,_stable_json
from type9_service_warm_observer import WarmType9Observer
import live_hud_profile

class Tests(unittest.TestCase):
    def setUp(self):
        self.f=review_fixture.Tests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.root=self.f.root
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
        self.pid=profile_id(ship,layout)
        profiles=self.root/'profiles.json'
        self.f.write(profiles,{'schema_version':1,'profiles':[dict(profile_id=self.pid,ship=ship,layout=layout,regions={},fixtures=[])]})
        self.f.rawscope['profile_id']=self.pid;self.f.write(self.f.scope,self.f.rawscope)
        registry_patch=patch('live_hud_profile.PROFILE_FILE',profiles)
        registry_patch.start();self.addCleanup(registry_patch.stop)
        self.frame=neutral_frame()
        self.action=None
        self.calls={'capture':0,'line':0,'ocr':0}
        self.mutate=None
    def capture(self):
        self.calls['capture']+=1
        return self.frame,time.monotonic(),self.f.w
    def line(self,img):
        self.calls['line']+=1
        if self.mutate:self.mutate()
        if img.shape[:2]==(52,413):return LineText(NEUTRAL_LABEL,.99)
        if img.shape[:2]==(112,720):return LineText(FULL_LABELS['repair'],.99)
        if img.shape[:2]==(52,80):return LineText('100%',.99)
        raise AssertionError('unexpected crop')
    def image_ocr(self,img,name):
        self.calls['ocr']+=1
        if self.mutate:self.mutate()
        return [{'rec_scores':[.99]}],[FULL_LABELS[self.action]]
    def observer(self):
        return WarmType9Observer(directory=self.root,graphics=self.root,scope_reader=lambda:_stable_json(self.f.scope),
                                  capture=self.capture,window_reader=lambda:self.f.w,line=self.line,ocr=self)
    def fresh_status(self):
        self.f.state['timestamp']=self.f.ts(time.time())
        self.f.write(self.f.status,self.f.state)
    def test_complete_real_resolver_and_actual_clocks(self):
        with patch('live_hud_profile.resolve_profile',wraps=live_hud_profile.resolve_profile) as real:
            a=self.observer()
            self.assertEqual(self.calls['capture'],0)
            nav=ServiceNavigationReview(review_id='b'*32,expected_profile=self.pid)
            first=a.observation('neutral')
            self.assertEqual(first.selection,'station_services')
            i=nav.observe(first,time.monotonic());self.assertEqual(i.direction,'up')
            self.assertTrue(nav.consume(i.token,a.current_context(),time.monotonic()))
            for action,direction in (('restock','left'),('repair','left'),('refuel',None)):
                self.action=action;self.frame=synthetic(action)
                self.fresh_status() # genuine fresh, semantics unchanged generation
                obs=a.observation('full')
                self.assertEqual(obs.selection,action)
                self.assertEqual(first.context.identity,obs.context.identity)
                i=nav.observe(obs,time.monotonic())
                if direction:
                    self.assertEqual(i.direction,direction)
                    self.assertTrue(nav.consume(i.token,a.current_context(),time.monotonic()))
                else:self.assertIsNone(i)
            self.assertEqual(nav.phase,'complete')
            self.assertEqual(nav.results,tuple((a,'full_observed_noop') for a in ACTIONS))
            self.assertEqual(real.call_count,1) # no repeated full journal profile parsing
            self.assertEqual(self.calls['capture'],4)
            self.assertEqual(self.calls['line'],3) # neutral + 2 repair lines
            self.assertEqual(self.calls['ocr'],2) # restock/refuel only
            self.assertFalse(a.blocked)
            print('synthetic timing ms',[(s.stage,s.elapsed_ms) for s in a.timings()])
    def test_fresh_coherent_status_rewrite_during_ocr(self):
        a=self.observer();self.mutate=self.fresh_status
        o=a.observation('neutral')
        self.assertEqual(o.selection,'station_services')
        self.assertFalse(a.blocked)
    def test_stale_rewrite_even_if_same_semantics_blocks(self):
        a=self.observer()
        # Rewrite original stale dock-age timestamp, with new mtime.
        self.mutate=lambda:self.f.write(self.f.status,self.f.state)
        with self.assertRaises(ReviewBlocked):a.observation('neutral')
        self.assertTrue(a.blocked)
        with self.assertRaises(ReviewBlocked):a.current_context()
    def test_unrelated_semantic_field_change_blocks(self):
        a=self.observer()
        def changed():
            self.f.state['Fuel']={'FuelMain':42}
            self.fresh_status()
        self.mutate=changed
        with self.assertRaises(ReviewBlocked):a.observation('neutral')
        self.assertTrue(a.blocked)
    def test_actual_slow_ocr_age_blocks(self):
        a=self.observer();self.mutate=lambda:time.sleep(1.55)
        with self.assertRaises(ReviewBlocked):a.observation('neutral')
        self.assertTrue(a.blocked)
    def test_journal_advanced_or_rotated_blocks(self):
        for kind in ('advance','rotate'):
            a=self.observer()
            if kind=='advance':
                self.mutate=lambda:self.f.add('CrewWage',Cost=1)
            else:
                self.mutate=lambda:(self.root/'Journal.20000101000000.02.log').touch()
            with self.assertRaises(ReviewBlocked):a.observation('neutral')
            self.assertTrue(a.blocked)
    def test_foreign_window_changed_after_ocr(self):
        a=self.observer()
        def changed():self.f.w=replace(self.f.w,hwnd=999)
        self.mutate=changed
        with self.assertRaises(ReviewBlocked):a.observation('neutral')
    def test_profile_graphics_generation_change_blocks(self):
        a=self.observer()
        def change():
            p=self.root/'Settings.xml';p.write_bytes(p.read_bytes()+b'\n')
        self.mutate=change
        with self.assertRaises(ReviewBlocked):a.observation('neutral')
    def test_missing_expected_profile_blocks_before_capture(self):
        self.f.rawscope['profile_id']='a'*64;self.f.write(self.f.scope,self.f.rawscope)
        with self.assertRaises(ReviewBlocked):self.observer()
        self.assertEqual(self.calls['capture'],0)
    def test_no_fake_old_capture_timestamp_accepted(self):
        a=self.observer()
        a.capture=lambda:(self.frame,time.monotonic()-1,self.f.w)
        with self.assertRaises(ReviewBlocked):a.observation('neutral')

if __name__=='__main__':unittest.main()
