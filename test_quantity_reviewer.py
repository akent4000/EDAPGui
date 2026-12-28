"""Synthetic-only tests for callback/evidence/reviewer contract. No game API."""
from dataclasses import replace
from datetime import datetime,timezone
from pathlib import Path
import sys,hashlib,unittest
import cv2,numpy as np
from quantity_reviewer import *
from trade_snapshot_adapter import Record,JournalState,Cursor
from zero_total_visual import topology,row_digest
from test_zero_total_visual_synthetic import synthetic as synthetic_glyphs,ROI as GLYPH_ROI

PROFILE=hashlib.sha256(b'synthetic-profile').hexdigest()
NOW=1000.0
WINDOW=42
MODEL_PRICE=100
CAP=383
BALANCE=1000000
STATION='Synthetic Station'
SYSTEM='Synthetic System'
MARKET=101
ORANGE=(0,140,255)

def frame(q):
    im=np.zeros(NATIVE,np.uint8)
    l,t,r,b=QTY_FILL;im[t:b,l:r]=ORANGE
    if q==0:
        l,t,r,b=GLYPH_ROI
        im[707:767,875:1095]=synthetic_glyphs()[t:b,l:r]
    return im

def png(im):
    ok,encoded=cv2.imencode('.png',im)
    assert ok
    return encoded.tobytes()

def calibration(im):
    roi=(810,693,1200,770)
    r=crop(im,roi);parts,holes=topology(r)
    return ZeroTotalCalibration(PROFILE,NATIVE,roi,row_digest(r),parts,holes)

def row(t,event,**d):
    return {'timestamp':datetime.fromtimestamp(int(t),timezone.utc).isoformat(),'event':event,**d}

def proof(now,capture,order,*,quote_unit=MODEL_PRICE,balance=BALANCE,stock=CAP):
    expected={'MarketID':order.market,'StationName':order.station,'StarSystem':order.system}
    d=Record('Journal.synthetic.log',0,1,row(NOW-10,'Docked',**expected))
    m=Record('Journal.synthetic.log',100,2,row(NOW-5,'Market',**expected))
    e=Evidence(row(NOW-5,'Market',**expected,Items=[dict(Name='gold',BuyPrice=quote_unit,SellPrice=1,Stock=stock,Demand=1)]),
               row(now,'Status',Flags=1,GuiFocus=5,Cargo=0,Balance=balance),
               row(NOW-7,'Cargo',Vessel='Ship',Inventory=[],Count=0),
               JournalState(order.market,True,784,6,2,int(NOW-5)),
               Cursor('Journal.synthetic.log',200,2,'synthetic-anchor'),
               d,m,None)
    return BoundEvidence(capture.capture_id,capture.profile_id,ForegroundProof(capture.screenshot.window_id,'EliteDangerous64.exe',True,now),
                         e,now,True,'type9')

def order():
    return Order('synthetic-only',SYSTEM,STATION,MARKET,'buy','gold',CAP,MODEL_PRICE,CAP*MODEL_PRICE,1000)

class Harness:
    def __init__(self,q=0,*,changes=None,first_img=None,second_img=None,recapture_change=None,attest_change=None,delay=3,station_text=None,station_delay=.25):
        self.now=NOW;self.calls=0;self.attest_calls=0;self.q=q;self.reads=0
        self.order=order();self.first=frame(q) if first_img is None else first_img
        self.second=self.first.copy() if second_img is None else second_img
        self.first_png=png(self.first);self.second_png=png(self.second)
        self.cal=calibration(frame(0))
        self.recapture_change=recapture_change;self.attest_change=attest_change
        self.station_text=station_text if station_text is not None else Text(STATION,.95);self.station_delay=station_delay;self.station_reads=0
        entries={
            'station':Text(STATION,.95),'heading':Text('\u041a\u0443\u043f\u0438\u0442\u044c \u0442\u043e\u0432\u0430\u0440',.95),
            'item':Text('\u0417\u043e\u043b\u043e\u0442\u043e',.95),'qty':Text(f'{q}/{CAP}',.95),
            'unit':Text(f'\u0417\u0430 \u0435\u0434\u0438\u043d\u0438\u0446\u0443: {MODEL_PRICE} KP.',.95),
            'balance':Text(f'{BALANCE} KP.',.95),'cargo':Text('0/784',.95),'total':Text(f'{q*MODEL_PRICE} KP.',.95),
            'buy':Text('\u041a\u0443\u043f\u0438\u0442\u044c',.95)}
        entries.update(changes or {})
        roles=['station','heading','item','qty','unit','balance','cargo']+(['total'] if q else [])+['buy']
        self.entries=iter(entries[k] for k in roles)
        self.delay=delay
    def capture(self):
        self.calls+=1
        if self.calls==2:self.now+=.1
        rec=Capture('synthetic-'+str(self.calls),PROFILE,ScreenshotFixture(self.first_png if self.calls==1 else self.second_png,self.now,WINDOW,2560,1600))
        return self.recapture_change(rec,self.calls) if self.recapture_change else rec
    def attest(self,c):
        self.attest_calls+=1
        p=proof(self.now,c,self.order)
        return self.attest_change(p,self.attest_calls,self) if self.attest_change else p
    def reader(self,img):
        self.reads+=1
        if self.reads==1:self.now+=self.delay
        return next(self.entries)
    def station_reader(self,img):
        self.station_reads+=1;self.now+=self.station_delay
        return self.station_text
    def run(self,**changes):
        kwargs=dict(profile_id=PROFILE,zero_cal=self.cal,reader=self.reader,station_reader=self.station_reader,capture=self.capture,attest=self.attest,clock=lambda:self.now)
        kwargs.update(changes)
        result=review(self.order,**kwargs)
        assert result.diagnostic_only and not result.navigation_permit and not result.submission_permit and not result.action_authorized
        assert result.action_enabled is None
        return result

class ReviewerTests(unittest.TestCase):
    def test_synthetic_zero_and_positive_two_capture_contract(self):
        for q in (0,21,167,293,383):
            with self.subTest(q=q):
                h=Harness(q);r=h.run()
                self.assertTrue(r.reviewed,r.reason)
                self.assertEqual((r.fields.quantity,r.fields.total),(q,q*MODEL_PRICE))
                self.assertEqual(r.capture_id,'synthetic-2')
                self.assertGreater(r.captured_at,NOW+1.5)
                self.assertEqual(h.calls,2);self.assertEqual(h.attest_calls,2);self.assertEqual(h.station_reads,1)
                self.assertEqual(r.fields.total_method,'explicit_exact_zero_raster' if q==0 else 'fixed_positive_total_ocr')
    def test_no_zero_calibration_and_wrong_profile_or_pixel(self):
        self.assertFalse(Harness().run(zero_cal=None).reviewed)
        self.assertFalse(Harness(21).run(zero_cal=None).reviewed)
        h=Harness();self.assertFalse(h.run(zero_cal=replace(h.cal,profile_id='0'*64)).reviewed)
        a=frame(0);a[740,815,0]^=1
        self.assertFalse(Harness(first_img=a).run().reviewed)
    def test_low_confidence_or_wrong_identity_price_quantity_total(self):
        for role,text in (
           ('station',Text('other',.99)),('item',Text('other',.99)),('qty',Text('21/384',.99)),
           ('qty',Text('21/383',.89)),('unit',Text('\u0417\u0430 \u0435\u0434\u0438\u043d\u0438\u0446\u0443: 101 KP.',.99)),
           ('total',Text('2099 KP.',.99)),('balance',Text('999999 KP.',.99)),('cargo',Text('1/784',.99))):
            with self.subTest(role=role):self.assertFalse(Harness(21,changes={role:text}).run().reviewed)
    def test_every_relevant_context_pixel_must_match(self):
        for x,y in ((662,338),(1000,730),(1000,600),(1000,860),(700,400),(1500,1100),(1899,1254)):
            a=frame(21);a[y,x,0]^=1
            r=Harness(21,second_img=a).run()
            self.assertFalse(r.reviewed);self.assertIn('pixels changed',r.reason)
    def test_unrelated_background_animation_accepted(self):
        a=frame(21)
        a[0,0,0]^=1;a[1450,100,2]^=1;a[1000,2559,0]^=1;a[335,1000,1]^=1;a[250,500,0]^=1
        r=Harness(21,second_img=a).run()
        self.assertTrue(r.reviewed,r.reason)
        self.assertEqual(r.fields.station,STATION)
    def test_final_station_independently_reread_and_exact(self):
        for text in (Text('Wrong Station',.99),Text(STATION,.89),Text(STATION,float('nan'))):
            h=Harness(21,station_text=text)
            r=h.run()
            self.assertFalse(r.reviewed)
            self.assertEqual(h.station_reads,1)
        h=Harness(21,station_delay=1.51)
        r=h.run()
        self.assertFalse(r.reviewed)
        self.assertIn('stale screenshot',r.reason)
    def test_station_callback_mandatory(self):
        self.assertFalse(Harness(21).run(station_reader=None).reviewed)
    def test_duplicate_capture_id_or_old_time_or_other_window(self):
        for kind in ('id','timestamp','window','profile'):
            def change(rec,calls):
                if calls==1:return rec
                if kind=='id':return replace(rec,capture_id='synthetic-1')
                if kind=='timestamp':return replace(rec,screenshot=replace(rec.screenshot,captured_at=NOW))
                if kind=='window':return replace(rec,screenshot=replace(rec.screenshot,window_id=WINDOW+1))
                return replace(rec,profile_id='0'*64)
            self.assertFalse(Harness(21,recapture_change=change).run().reviewed)
    def test_final_freshness_enforced_after_evidence_read(self):
        def change(p,calls,h):
            if calls==2:h.now+=1.51
            return p
        r=Harness(21,attest_change=change).run()
        self.assertFalse(r.reviewed);self.assertIn('stale screenshot',r.reason)
    def test_no_snapshot_or_pending_or_quote_reuse(self):
        for kind in ('cursor','balance','quote','focus','foreground','pending','attest_id','stock','wrong_hull','stale_quote'):
            def change(p,calls,h):
                if calls!=2:return p
                e=p.evidence
                if kind=='cursor':return replace(p,evidence=replace(e,cursor=replace(e.cursor,sequence=3)))
                if kind=='balance':return replace(p,evidence=replace(e,status_json={**e.status_json,'Balance':BALANCE-1}))
                if kind=='quote':return replace(p,evidence=replace(e,market_json={**e.market_json,'Items':[{**e.market_json['Items'][0],'BuyPrice':99}]}))
                if kind=='stock':return replace(p,evidence=replace(e,market_json={**e.market_json,'Items':[{**e.market_json['Items'][0],'Stock':CAP+1}]}))
                if kind=='focus':return replace(p,evidence=replace(e,status_json={**e.status_json,'GuiFocus':0}))
                if kind=='foreground':return replace(p,foreground=replace(p.foreground,is_foreground=False))
                if kind=='pending':return replace(p,no_pending_transaction=False)
                if kind=='attest_id':return replace(p,capture_id='synthetic-1')
                if kind=='wrong_hull':return replace(p,ship_type='type6')
                old=NOW-30
                return replace(p,evidence=replace(e,context=replace(e.context,market_open_time=int(old)),dock_record=replace(e.dock_record,data={**e.dock_record.data,'timestamp':row(old-10,'Docked')['timestamp']}),market_record=replace(e.market_record,data={**e.market_record.data,'timestamp':row(old,'Market')['timestamp']}),market_json={**e.market_json,'timestamp':row(old,'Market')['timestamp']}))
                h.now+=12
                return p
            with self.subTest(kind=kind):self.assertFalse(Harness(21,attest_change=change).run().reviewed)
    def test_no_overscope_or_unverified_button_permit(self):
        h=Harness(21,changes={'buy':Text('unknown',.1)})
        r=h.run();self.assertTrue(r.reviewed,r.reason);self.assertFalse(r.fields.button_label_verified)
        self.assertIsNone(r.action_enabled)
        h=Harness(21);h.order=replace(h.order,amount=21)
        self.assertFalse(h.run().reviewed)
    def test_initial_old_capture_not_reminted(self):
        def change(rec,calls):return replace(rec,screenshot=replace(rec.screenshot,captured_at=NOW-.1)) if calls==1 else rec
        self.assertFalse(Harness(21,recapture_change=change).run().reviewed)
    def test_wrong_focus_fails_before_ocr(self):
        img=np.zeros(NATIVE,np.uint8);h=Harness(21,first_img=img)
        self.assertFalse(h.run().reviewed);self.assertEqual(h.reads,0)

if __name__=='__main__':unittest.main(verbosity=2)
