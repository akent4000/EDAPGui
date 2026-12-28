"""Synthetic-only exact raster variants and field contracts; no private data."""
import unittest,cv2
from dataclasses import replace
import numpy as np
import generic_market_dialog as m
from test_generic_market_synthetic import build,P
from zero_total_visual import ZeroTotalCalibration,topology,row_digest
from test_zero_total_visual_synthetic import synthetic as zero_glyphs,ROI

def pair():
    im,f,c,r=build('buy','silver','quantity');hover=im.copy();hover[520:540,1230:1370]=(1,11,40)
    c=replace(c,silver_quantity_hover_tail_sha256=m.sha(m.crop(hover,m.TAIL['buy'])),
              silver_quantity_empty_total_exterior_sha256=m.sha(m.silver_total_exterior(im)))
    # Real explicit zero recognizer with synthetic generated glyph pixels.
    z=zero_glyphs();l,t,x,b=ROI;row=z[t:b,l:x];a=im.copy();a[707:767,900:1120]=row
    roi=(662,704,1395,770);zr=m.crop(a,roi);parts,holes=topology(zr)
    zero=ZeroTotalCalibration(P,m.NATIVE,roi,row_digest(zr),parts,holes)
    return a,hover,f,c,r,zero

class SilverTests(unittest.TestCase):
    def test_exact_zero_and_one_two_distinct_tail_states(self):
        z,h,f,c,r,zero=pair()
        a=m.inspect(z,r({'qty':'0/4'}),f,profile=P,calibration=c,mode='quantity',zero_cal=zero)
        b=m.inspect(h,r({'qty':'1/4','total':'100 KP.'}),f,profile=P,calibration=c,mode='quantity')
        self.assertTrue(a.observed,a);self.assertTrue(b.observed,b);self.assertEqual(a.values['total'],0);self.assertEqual(b.values['total'],100)
        self.assertFalse(a.action_authorized or a.navigation_permit or a.submission_permit or b.action_authorized or b.navigation_permit or b.submission_permit)
    def test_crossed_states_larger_amount_missing_or_invalid_calibration(self):
        z,h,f,c,r,zero=pair()
        for im,qty,cal in [(h,'0/4',c),(z,'1/4',c),(h,'2/4',c),(h,'1/4',replace(c,silver_quantity_hover_tail_sha256=None)),(h,'1/4',replace(c,silver_quantity_empty_total_exterior_sha256='wrong'))]:
            self.assertFalse(m.inspect(im,r({'qty':qty,'total':'100 KP.'}),f,profile=P,calibration=cal,mode='quantity',zero_cal=zero).observed)
    def test_one_pixel_or_extra_glyph_outside_fixed_total_or_tail(self):
        _,h,f,c,r,_=pair()
        for x,y in [(1001,500),(1300,520),(680,730),(1350,740)]:
            im=h.copy();im[y,x,0]^=1
            self.assertFalse(m.inspect(im,r({'qty':'1/4','total':'100 KP.'}),f,profile=P,calibration=c,mode='quantity').observed)
        im=h.copy();cv2.line(im,(840,715),(840,750),(0,150,240),3)
        self.assertFalse(m.inspect(im,r({'qty':'1/4','total':'100 KP.'}),f,profile=P,calibration=c,mode='quantity').observed)
    def test_independent_total_confidence_and_arithmetic(self):
        _,h,f,c,r,_=pair()
        for value in (m.Text('100 KP.',.899),'101 KP.','0 KP.'):
            self.assertFalse(m.inspect(h,r({'qty':'1/4','total':value}),f,profile=P,calibration=c,mode='quantity').observed)
    def test_hover_not_used_for_gold_or_confirmation(self):
        _,h,f,c,r,_=pair();gold=replace(f,commodity='gold',commodity_id=128049154)
        self.assertFalse(m.inspect(h,r(),gold,profile=P,calibration=c,mode='quantity').observed)
        x,y,u,v=m.QTY_FILL;h[y:v,x:u]=0;x,y,u,v=m.BUY_FILL;h[y:v,x:u]=(0,150,240)
        self.assertFalse(m.inspect(h,r(),f,profile=P,calibration=c,mode='confirmation').observed)

if __name__=='__main__':unittest.main()
