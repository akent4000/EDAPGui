"""Synthetic-only callback tests. All capture ids, clocks, pixels and evidence invented."""
import unittest,copy
from datetime import datetime,timezone
from dataclasses import replace
from unittest.mock import patch
import cv2,numpy as np
import generic_confirmation_pair as p
from test_generic_market_synthetic import build,P,ST
from trade_task_runtime import ScreenshotFixture
from trade_snapshot_adapter import Record,Cursor,JournalState

NOW=1700000000.
def stamp(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()

class Harness:
    def __init__(self,side='buy',commodity='gold'):
        self.im,self.facts,self.cal,reader=build(side,commodity);self.reader=reader();self.side=side
        self.expected=p.Expected('Synthetic system',ST,7,side,self.facts.commodity_id,4)
        d=dict(MarketID=7,StationName=ST,StarSystem='Synthetic system')
        dr=Record('synthetic-journal',1,1,dict(event='Docked',timestamp=stamp(NOW-5),**d));mr=Record('synthetic-journal',2,2,dict(event='Market',timestamp=stamp(NOW-1),**d))
        name,label=p.visual.COMMODITIES[self.facts.commodity_id]
        good=dict(id=self.facts.commodity_id,Name=f'${name}_name;',Name_Localised=label,BuyPrice=100,SellPrice=100,Stock=4,Demand=100)
        market=dict(mr.data,Items=[good]);status=dict(event='Status',timestamp=stamp(NOW-.5),Flags=p.DOCKED|p.MAIN,Flags2=0,GuiFocus=5,Cargo=self.facts.cargo_count,Balance=10000)
        cargo=dict(event='Cargo',timestamp=stamp(NOW-4),Vessel='Ship',Count=self.facts.cargo_count,Inventory=[] if side=='buy' else [dict(Name=name,Count=4,Stolen=0)])
        self.e=p.Evidence(market,status,cargo,JournalState(7,True,784,1,2,mr.time),Cursor('synthetic-journal',3,2,'synthetic-anchor'),dr,mr,None)
        self.now=NOW;self.calls=0;self.attests=0;self.station_reads=0;self.ocr_calls=0
        self.pixel_hook=lambda a,n:a;self.capture_hook=lambda rec,n:rec;self.context_hook=lambda ctx,n:ctx
        self.ocr_hook=lambda n:None;self.station_text=ST;self.station_score=.99;self.station_delay=.15;self.attest_delay=.1
    def clock(self):return self.now
    def capture(self):
        self.calls+=1;self.now+=.02;im=self.im.copy()
        # Deliberately changed OUTSIDE modal and station to model two distinct
        # synthetic capture calls; not a claim these are actual game frames.
        if self.calls==2:im[100,2000,0]^=1
        im=self.pixel_hook(im,self.calls);ok,raw=cv2.imencode('.png',im);assert ok
        rec=p.Capture(f'synthetic-{self.calls}',P,ScreenshotFixture(raw.tobytes(),self.now,1,2560,1600))
        return self.capture_hook(rec,self.calls)
    def attest(self,rec):
        self.attests+=1;self.now+=self.attest_delay
        ctx=p.Context(rec.capture_id,rec.profile_id,p.ForegroundProof(1,'EliteDangerous64.exe',True,self.now),self.e,self.now,'type9',(NOW-1,NOW-.5,NOW-4))
        return self.context_hook(ctx,self.attests)
    def ocr(self,img):
        self.ocr_calls+=1;self.now+=.28;self.ocr_hook(self.ocr_calls);return self.reader(img)
    def station(self,img):
        self.station_reads+=1;self.now+=self.station_delay;return p.visual.Text(self.station_text,self.station_score)
    def observe(self,**change):
        kwargs=dict(profile=P,calibration=self.cal,reader=self.ocr,station_reader=self.station,capture=self.capture,attest=self.attest,clock=self.clock,simulation=True)
        kwargs.update(change);r=p.observe_pair(self.expected,**kwargs)
        assert r.diagnostic_only and not r.trade_proof and not r.navigation_permit and not r.submission_permit and not r.action_authorized
        return r

class Tests(unittest.TestCase):
    def test_all_four_confirmation_simulations(self):
        for side in ('buy','sell'):
            for commodity in ('gold','silver'):
                h=Harness(side,commodity);r=h.observe();self.assertTrue(r.observed,r);self.assertEqual(r.source_kind,'synthetic_simulation_only');self.assertEqual(h.calls,2);self.assertEqual(h.attests,2);self.assertEqual(h.station_reads,1);self.assertLessEqual(r.final_frame_age,1.5)
                self.assertGreater(h.now-NOW,1.5) # initial OCR can be long; final fresh frame cannot
    def test_every_modal_area_including_sell_extended_edges_refuses(self):
        for side in ('buy','sell'):
            x,y,r,b=p.BODY[side]
            for px,py in [(x,y),(r-1,b-1),(1500,1000),(1100,900),(1200,1100),(800,500),(1750,b-10)]:
                h=Harness(side)
                def hook(a,n):
                    if n==2:a[py,px,0]^=1
                    return a
                h.pixel_hook=hook;self.assertFalse(h.observe().observed,(side,px,py))
    def test_replay_duplicate_old_time_or_reused_id_refused(self):
        for hook in [lambda a,n:Harness().im.copy() if n==2 else a]:
            h=Harness();h.pixel_hook=hook;self.assertFalse(h.observe().observed)
        for changer in [lambda r:replace(r,capture_id='synthetic-1'),lambda r:replace(r,screenshot=replace(r.screenshot,captured_at=NOW+.02)),lambda r:replace(r,screenshot=replace(r.screenshot,window_id=2))]:
            h=Harness();h.capture_hook=lambda rec,n:changer(rec) if n==2 else rec;self.assertFalse(h.observe().observed)
    def test_final_age_and_whole_deadline(self):
        h=Harness();h.station_delay=1.401;self.assertFalse(h.observe().observed)
        h=Harness();h.station_delay=1.3;self.assertTrue(h.observe().observed) # final age 1.4s
        h=Harness();h.ocr_hook=lambda n:setattr(h,'now',h.now+20) if n==1 else None;self.assertFalse(h.observe().observed);self.assertEqual(h.calls,1)
        h=Harness();self.assertFalse(h.observe(max_age=1).observed)
        h=Harness();h.station_delay=1.2;original=p.context_binding;calls=[]
        def delayed(*args):
            value=original(*args);calls.append(1)
            if len(calls)==2:h.now+=.3 # final validation calculation pushes frame age over cap
            return value
        with patch.object(p,'context_binding',delayed):self.assertFalse(h.observe().observed)
    def test_fresh_station_reader_not_assumed_from_modal(self):
        for station,score in [('wrong',.99),(ST,.899)]:
            h=Harness();h.station_text=station;h.station_score=score;self.assertFalse(h.observe().observed);self.assertEqual(h.station_reads,1)
    def test_mutable_context_and_snapshot_changes_after_initial_ocr_refuse(self):
        for change in (lambda h:h.e.status_json.update({'extra':1}),lambda h:h.e.market_json['Items'][0].update({'Demand':101}),lambda h:h.e.cargo_json.update({'extra':1}),lambda h:setattr(h.e.context,'ship_id',2),lambda h:h.e.dock_record.data.update({'extra':1})):
            h=Harness();h.ocr_hook=lambda n:change(h) if n==1 else None;self.assertFalse(h.observe().observed)
        h=Harness();h.context_hook=lambda ctx,n:replace(ctx,snapshot_mtimes=(NOW-.9,NOW-.5,NOW-4)) if n==2 else ctx;self.assertFalse(h.observe().observed)
    def test_exact_identity_flags_timestamp_and_id_mapping(self):
        for change in (lambda h:h.e.status_json.update({'GuiFocus':0}),lambda h:h.e.status_json.update({'timestamp':stamp(NOW+1)}),lambda h:h.e.status_json.update({'timestamp':stamp(NOW-10)}),lambda h:h.e.market_json['Items'][0].update({'Name_Localised':'wrong'}),lambda h:h.e.market_json['Items'][0].update({'id':128049155}),lambda h:h.e.market_json['Items'].append(copy.deepcopy(h.e.market_json['Items'][0])),lambda h:h.e.cargo_json.update({'Count':1})):
            h=Harness();change(h);self.assertFalse(h.observe().observed);self.assertEqual(h.ocr_calls,0)
    def test_independent_attestation_mismatch(self):
        for changer in (lambda ctx:replace(ctx,capture_id='wrong'),lambda ctx:replace(ctx,profile_id='b'*64),lambda ctx:replace(ctx,ship_type='type6'),lambda ctx:replace(ctx,foreground=replace(ctx.foreground,is_foreground=False)),lambda ctx:replace(ctx,checked_at=NOW-1)):
            h=Harness();h.context_hook=lambda ctx,n:changer(ctx) if n==2 else ctx;self.assertFalse(h.observe().observed)
    def test_stored_copy_is_only_pixel_comparison(self):
        h=Harness('sell');r=p.stored_pixel_compare(h.im,h.im.copy(),'sell');self.assertTrue(r['stored_pixels_only']);self.assertTrue(r['body_equal']);self.assertTrue(r['full_equal'])

if __name__=='__main__':unittest.main()
