"""Synthetic-only tests for diagnostic field matching, not context authority."""
import unittest
from dataclasses import replace
import numpy as np
import generic_market_dialog as m
P='a'*64
ST='Synthetic station'
UNIT_PREFIX='\u0417\u0430 \u0435\u0434\u0438\u043d\u0438\u0446\u0443: '
PROFIT_PREFIX='\u0414\u043e\u0445\u043e\u0434: '
def build(side='buy',commodity='gold',mode='confirmation'):
    im=np.zeros(m.NATIVE,np.uint8);rect=(m.QTY_FILL if mode=='quantity' else m.BUY_FILL) if side=='buy' else m.SELL_FILL
    x,y,r,b=rect;im[y:b,x:r]=(0,150,240)
    cid=next(k for k,v in m.COMMODITIES.items() if v[0]==commodity)
    owned=4 if side=='sell' else 0;cargo=4 if side=='sell' else 0;lot=4
    facts=m.Facts(ST,cid,commodity,side,100,10000,cargo,784,100 if side=='sell' else 4,owned,lot)
    cal=m.Calibration(P,side,m.sha(m.crop(im,m.TAIL[side])))
    vals={'station':ST,'heading':m.LABELS[side][0],'item':m.COMMODITIES[cid][1],'qty':'4/4','unit':UNIT_PREFIX+'100 KP.','balance':'10 000 KP.','cargo':f'{cargo}/784','total':'400 KP.',side:m.LABELS[side][1]}
    if side=='sell':vals['profit']=PROFIT_PREFIX+'300 KP.'
    rois=m.BUY_ROIS if side=='buy' else m.SELL_ROIS
    def reader(changes=None):
        d={**vals,**(changes or {})};roles=['station','heading','item','qty','unit','balance','cargo','total']+(['profit'] if side=='sell' else [])+([side] if mode=='confirmation' else [])
        seq=iter(d[k] for k in roles)
        return lambda _:m.Text(v,.99) if isinstance((v:=next(seq)),str) else v
    return im,facts,cal,reader

class Tests(unittest.TestCase):
    def test_synthetic_both_sides_two_ids(self):
        for side in ('buy','sell'):
            for commodity in ('gold','silver'):
                im,f,c,r=build(side,commodity);res=m.inspect(im,r(),f,profile=P,calibration=c,mode='confirmation')
                self.assertTrue(res.observed,res);self.assertEqual(res.values['commodity'],commodity);self.assertEqual(res.values['total'],400)
                self.assertFalse(res.action_authorized or res.navigation_permit or res.submission_permit)
    def test_any_context_or_identity_mismatch_refuses(self):
        im,f,c,r=build()
        for changed in [replace(f,commodity_id=128049155),replace(f,commodity_id=128673860),replace(f,balance=9999),replace(f,stock_or_demand=3),replace(f,expected_quantity=3),replace(f,cargo_count=1),replace(f,unit_price=101)]:
            self.assertFalse(m.inspect(im,r(),changed,profile=P,calibration=c,mode='confirmation').observed)
        self.assertFalse(m.inspect(im,r(),f,profile='b'*64,calibration=c,mode='confirmation').observed)
        self.assertFalse(m.inspect(im[:-1],r(),f,profile=P,calibration=c,mode='confirmation').observed)
    def test_exact_labels_all_numeric_fields_and_confidence(self):
        im,f,c,r=build('sell','silver')
        for k,v in [('station','other'),('heading',m.LABELS['buy'][0]),('item',m.COMMODITIES[128049154][1]),('item',m.COMMODITIES[128049155][1]+' extra'),('qty','3/4'),('total','401 KP.'),('balance','10001 KP.'),('profit',PROFIT_PREFIX+'401 KP.'),('unit',UNIT_PREFIX+'101 KP.'),('cargo','3/784'),('sell',m.LABELS['buy'][1]),('item',m.Text(m.COMMODITIES[128049155][1],.899))]:
            self.assertFalse(m.inspect(im,r({k:v}),f,profile=P,calibration=c,mode='confirmation').observed,k)
    def test_exact_empty_tail_and_select_focus(self):
        im,f,c,r=build();x,y,_,_=m.TAIL['buy'];im[y+1,x+1,0]^=1
        self.assertFalse(m.inspect(im,r(),f,profile=P,calibration=c,mode='confirmation').observed)
        im,f,c,r=build();x,y,z,b=m.QTY_FILL;im[y:b,x:z]=(0,150,240)
        self.assertFalse(m.inspect(im,r(),f,profile=P,calibration=c,mode='confirmation').observed)
    def test_quantity_positive_and_zero_not_inferred(self):
        im,f,c,r=build('buy','gold','quantity');res=m.inspect(im,r({'qty':'2/4','total':'200 KP.'}),f,profile=P,calibration=c,mode='quantity')
        self.assertTrue(res.observed,res);self.assertFalse(m.inspect(im,r({'qty':'0/4','total':'0 KP.'}),f,profile=P,calibration=c,mode='quantity').observed)
        im,f,c,r=build('sell');self.assertFalse(m.inspect(im,r(),f,profile=P,calibration=c,mode='quantity').observed)
        im,f,c,r=build('buy','silver','quantity');self.assertFalse(m.inspect(im,r(),f,profile=P,calibration=c,mode='quantity').observed)

if __name__=='__main__':unittest.main()
