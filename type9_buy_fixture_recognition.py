"""Read-only recognition of two actual Type9 4th-basket Buy fixtures.

Exact observed item, price, total, quantity (including UI cap), balance/cargo,
selected Buy and station. Not a live dialog or transaction authority. Only the
calibrated 2560x1600 captures are supported; MarketID from journal separately.
"""
from dataclasses import dataclass,asdict
import math,re
from pathlib import Path
import hashlib,json
from trade_dialog_recognition import ROIS as HN_ROIS,BUY_FILL,QTY_FILL,Text,crop,orange_ratio,norm,credits,fraction,unit_credits,LocalLineOCR
from type9_sale_fixture_recognition import valid,ROW_FILL,ROW_ITEM,DETAIL_ITEM
import cv2,numpy as np

ROIS={**HN_ROIS,'item':(760,495,1000,545),'qty':(875,570,1140,630),
      'total':(810,704,1200,770),'cargo':(1195,1095,1360,1135)}
STATION="Havilland's Inheritance"

@dataclass(frozen=True)
class Spec:
    label:str
    quantity:int
    unit:int
    total:int
    balance:int
    cargo:int

SPECS={'gold':Spec('\u0417\u043e\u043b\u043e\u0442\u043e',336,5025,1688400,305144187,0),
       'silver':Spec('\u0421\u0435\u0440\u0435\u0431\u0440\u043e',448,4194,1878912,303455787,336)}


def total_credits(text):
    n=credits(text)
    if n is not None:return n
    # Exact observed 7-digit silver OCR omitted one thousands-group separator
    # (1878 912). Only this formatting shape is accepted here; digits are not
    # edited, padded, substituted, or inferred from the expected amount.
    m=re.fullmatch(r'([0-9]{4} [0-9]{3})\s*[\u043ak][\u0440p]\.?',norm(text))
    return int(m.group(1).replace(' ','')) if m else None


def _read(img,reader,role,roi,result):
    try:t=reader(crop(img,roi))
    except Exception:
        result['reason']='ocr_failed:'+role;return None
    if not isinstance(t,Text) or type(t.text) is not str or not math.isfinite(t.confidence):
        result['reason']='invalid_ocr:'+role;return None
    result['readings'][role]=asdict(t)
    minimum=.85 if role=='heading' else .90
    if not minimum<=t.confidence<=1:
        result['reason']='low_ocr_confidence:'+role;return None
    return t.text


def inspect_dialog(img,reader,item):
    result={'scope':'Type9 Havilland exact recorded fourth-basket Buy fixtures',
            'item':item,'verified_fixture_candidate':False,'submission_permit':False,'readings':{},'values':{}}
    if not valid(img) or item not in SPECS:result['reason']='uncalibrated_layout_or_item';return result
    spec=SPECS[item];buy=orange_ratio(img,BUY_FILL);qty=orange_ratio(img,QTY_FILL)
    result['selection']={'buy_fill':buy,'quantity_fill':qty}
    if buy<.90 or qty>.15:result['reason']='buy_not_uniquely_highlighted';return result
    readings={}
    for role,roi in ROIS.items():
        t=_read(img,reader,role,roi,result)
        if t is None:return result
        readings[role]=t
    labels={'station':STATION,'heading':'\u041a\u0443\u043f\u0438\u0442\u044c \u0442\u043e\u0432\u0430\u0440','item':spec.label,'buy':'\u041a\u0443\u043f\u0438\u0442\u044c'}
    for role,expected in labels.items():
        if norm(readings[role])!=norm(expected):result['reason']='exact_label_mismatch:'+role;return result
    values={'station':STATION,'commodity':item,'side':'buy','quantity':fraction(readings['qty']),
            'unit_price':unit_credits(readings['unit']),'total':total_credits(readings['total']),
            'balance':credits(readings['balance']),'cargo':fraction(readings['cargo'])}
    result['values']=values
    if (values['quantity']!=(spec.quantity,spec.quantity) or values['unit_price']!=spec.unit
        or values['total']!=spec.total or values['balance']!=spec.balance or values['cargo']!=(spec.cargo,784)
        or spec.quantity*spec.unit!=spec.total or spec.quantity+spec.cargo>784 or spec.total>spec.balance):
        result['reason']='exact_numeric_fixture_mismatch';return result
    result.update(verified_fixture_candidate=True,reason='exact full-cap buy dialog fields match',
                  limitation='saved visual fixture only; no live foreground/market journal/transaction permit')
    return result


def inspect_silver_row(img,reader):
    result={'scope':'Type9 Havilland observed selected silver row','verified_row_detail_candidate':False,
            'submission_permit':False,'readings':{}}
    if not valid(img):result['reason']='uncalibrated_layout';return result
    fill=orange_ratio(img,ROW_FILL);result['row_fill']=fill
    if fill<.90:result['reason']='row_not_selected';return result
    for role,roi,label in (('station',ROIS['station'],STATION),('row',ROW_ITEM,SPECS['silver'].label),
                           ('detail',DETAIL_ITEM,SPECS['silver'].label)):
        t=_read(img,reader,role,roi,result)
        if t is None:return result
        if norm(t)!=norm(label):result['reason']='exact_row_label_mismatch:'+role;return result
    result.update(verified_row_detail_candidate=True,reason='exact row/detail/station agree; not transaction evidence')
    return result


def main():
    import argparse
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--model-dir',required=True,type=Path)
    p.add_argument('--item',choices=('gold','silver'),required=True);p.add_argument('--silver-row',action='store_true');p.add_argument('frames',nargs='+',type=Path);a=p.parse_args()
    cv2.setNumThreads(1);reader=LocalLineOCR(a.model_dir)
    for path in a.frames:
        raw=path.read_bytes();img=cv2.imdecode(np.frombuffer(raw,np.uint8),1)
        r=inspect_silver_row(img,reader) if a.silver_row else inspect_dialog(img,reader,a.item)
        print(json.dumps({'file':path.name,'sha256':hashlib.sha256(raw).hexdigest(),**r},ensure_ascii=True),flush=True)

if __name__=='__main__':main()
