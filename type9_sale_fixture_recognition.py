"""Read-only Type-9 exact mixed gold/silver sale fixture recognizer.

Known actual Witt Town 2560x1600 sell list/dialog geometry. Scope is the two
recorded full owned lots, not arbitrary future orders. No live capture, UI
actions, market API, or confirmation token. Journal/foreground separate.
"""
from dataclasses import dataclass,asdict
import argparse,hashlib,json,math,re
from pathlib import Path
import cv2,numpy as np
from trade_dialog_recognition import (Text,LocalLineOCR,crop,orange_ratio,norm,
                                      credits,fraction,unit_credits)
from trade_type6_fixture_recognition import SELL_FILL,SELL_QTY


STATION="Witt Town"
ROIS={
    "station":(180,211,560,270),
    "heading":(680,350,1325,420),
    "item":(760,480,940,535),
    "qty":(895,550,1125,620),
    "total":(840,686,1170,744),
    "unit":(865,745,1160,790),
    "profit":(865,790,1160,830),
    "sell":(900,860,1100,910),
    "balance":(1115,1055,1340,1095),
    "cargo":(1225,1110,1350,1150),
}
ROW_FILL=(337,1324,1687,1366)
ROW_ITEM=(490,1328,740,1365)
DETAIL_ITEM=(1830,364,2300,405)


@dataclass(frozen=True)
class Spec:
    item:str
    label:str
    quantity:int
    unit_price:int
    total:int
    profit:int
    balance:int
    cargo:int

SPECS={
    "gold":Spec("gold","Золото",262,50634,13266108,11949558,208895146,784),
    "silver":Spec("silver","Серебро",522,40208,20988576,18799308,222161254,522),
}


def valid(img):
    return isinstance(img,np.ndarray) and img.shape==(1600,2560,3) and img.dtype==np.uint8


def read_checked(img,reader,role,roi,result):
    try:t=reader(crop(img,roi))
    except Exception:
        result["reason"]="ocr_failed:"+role;return None
    if not isinstance(t,Text) or type(t.text) is not str or not math.isfinite(t.confidence):
        result["reason"]="invalid_ocr:"+role;return None
    result["readings"][role]=asdict(t)
    if not .90<=t.confidence<=1:
        result["reason"]="low_ocr_confidence:"+role;return None
    return t.text


def profit_value(text):
    m=re.fullmatch(r"доход:\s*(.+)",norm(text))
    return credits(m.group(1)) if m else None


def inspect_dialog(img,reader,item):
    result={"scope":"Type9 Witt Town recorded mixed sale only","item":item,
            "verified_fixture_candidate":False,"readings":{},"values":{}}
    if not valid(img) or item not in SPECS:
        result["reason"]="uncalibrated_layout_or_item";return result
    spec=SPECS[item]
    sale=orange_ratio(img,SELL_FILL);qty=orange_ratio(img,SELL_QTY)
    result["selection"]={"sell_fill":sale,"quantity_fill":qty}
    if sale<.90 or qty>.15:
        result["reason"]="sell_not_uniquely_highlighted";return result
    readings={}
    for role,roi in ROIS.items():
        text=read_checked(img,reader,role,roi,result)
        if text is None:return result
        readings[role]=text
    for role,expected in {"station":STATION,"heading":"Продать товар",
                          "item":spec.label,"sell":"Продать"}.items():
        if norm(readings[role])!=norm(expected):
            result["reason"]="exact_label_mismatch:"+role;return result
    values={"station":STATION,"commodity":item,"side":"sell",
            "quantity":fraction(readings["qty"]),"unit_price":unit_credits(readings["unit"]),
            "total":credits(readings["total"]),"profit":profit_value(readings["profit"]),
            "balance":credits(readings["balance"]),"cargo":fraction(readings["cargo"])}
    result["values"]=values
    if (values["quantity"]!=(spec.quantity,spec.quantity) or values["unit_price"]!=spec.unit_price
            or values["total"]!=spec.total or values["profit"]!=spec.profit
            or values["balance"]!=spec.balance or values["cargo"]!=(spec.cargo,784)
            or values["quantity"][0]*values["unit_price"]!=values["total"]):
        result["reason"]="exact_numeric_fixture_mismatch";return result
    result.update(verified_fixture_candidate=True,reason="exact recorded full-lot sale and selection",
                  limitation="visual fixture only; no live foreground/market journal/transaction permit")
    return result


def inspect_row(img,reader,item):
    result={"scope":"Type9 Witt Town bottom selected sold-lot row fixture",
            "item":item,"verified_row_detail_candidate":False,"readings":{},
            "submission_permit":False}
    if not valid(img) or item not in SPECS:
        result["reason"]="uncalibrated_layout_or_item";return result
    fill=orange_ratio(img,ROW_FILL);result["row_fill"]=fill
    if fill<.90:
        result["reason"]="row_not_selected";return result
    row=read_checked(img,reader,"row",ROW_ITEM,result)
    if row is None:return result
    detail=read_checked(img,reader,"detail",DETAIL_ITEM,result)
    if detail is None:return result
    if norm(row)!=norm(detail):
        result["reason"]="selected_row_detail_mismatch";return result
    if norm(row)!=norm(SPECS[item].label):
        result["reason"]="wrong_exact_row_label";return result
    result.update(verified_row_detail_candidate=True,reason="row and independent detail agree; not a dialog")
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-dir",type=Path,required=True)
    p.add_argument("--item",choices=("gold","silver"),required=True)
    p.add_argument("--list-row",action="store_true")
    p.add_argument("frames",nargs="+",type=Path)
    args=p.parse_args()
    o=LocalLineOCR(args.model_dir)
    for path in args.frames:
        buf=path.read_bytes()
        img=cv2.imdecode(np.frombuffer(buf,np.uint8),cv2.IMREAD_COLOR)
        result=(inspect_row if args.list_row else inspect_dialog)(img,o,args.item)
        print(json.dumps({"file":path.name,"sha256":hashlib.sha256(buf).hexdigest(),
                          **result},ensure_ascii=True),flush=True)

if __name__=="__main__":main()
