"""Read-only Type-6 exact one-unit Basic Medicines Buy/Sell fixture revision.

Only the actual captured Hennepin Terminal roundtrip is calibrated. No menu
navigation, screen capture, game input, order submission or generic OCR claim.
"""
from dataclasses import dataclass,asdict
import argparse,hashlib,json,math,re
from pathlib import Path
import cv2,numpy as np
from trade_dialog_recognition import (Text,LocalLineOCR,ROIS as BASE_ROIS,
    BUY_FILL,QTY_FILL,crop,orange_ratio,norm,credits,fraction,unit_credits)


STATION="Hennepin Terminal"
ITEM="Основные лекарства"
COMMODITY="basicmedicines"

BUY_ROIS={**BASE_ROIS,"total":(930,711,1085,757)}
SELL_ROIS={
    "station":BASE_ROIS["station"],"heading":(680,350,1325,420),
    "item":(760,480,1328,535),"qty":(960,552,1060,620),
    "total":(925,690,1090,744),"unit":(875,745,1150,790),
    "loss":(900,790,1120,830),"sell":(900,860,1100,910),
    "balance":(1115,1055,1340,1095),"cargo":(1250,1110,1350,1150),
}
SELL_FILL=(685,848,1334,922)
SELL_QTY=(685,545,1334,623)
ROW_FILL={"buy":(337,472,1687,514),"sell":(337,932,1687,974)}
ROW_TITLE={"buy":(490,475,740,515),"sell":(490,935,740,975)}
DETAIL_TITLE=(1830,364,2300,405)


@dataclass(frozen=True)
class Spec:
    side:str
    quantity:tuple[int,int]
    unit:int
    total:int
    balance:int
    cargo:tuple[int,int]
    loss:int|None=None


SPECS={"buy":Spec("buy",(1,50),199,199,212401058,(0,50)),
       "sell":Spec("sell",(1,1),180,180,212400859,(1,50),-19)}


def valid_img(img):
    return isinstance(img,np.ndarray) and img.shape==(1600,2560,3) and img.dtype==np.uint8


def read_checked(img,reader,role,rect,threshold,result):
    try:t=reader(crop(img,rect))
    except Exception:
        result["reason"]="ocr_failed:"+role;return None
    if not isinstance(t,Text) or type(t.text) is not str or not math.isfinite(t.confidence):
        result["reason"]="invalid_ocr:"+role;return None
    result["readings"][role]=asdict(t)
    if not threshold<=t.confidence<=1:
        result["reason"]="low_ocr_confidence:"+role;return None
    return t


def loss_value(text):
    m=re.fullmatch(r"убыток:\s*-\s*(.+)",norm(text))
    n=credits(m.group(1)) if m else None
    return -n if n is not None else None


def inspect_dialog(img,reader,side):
    result={"verified_fixture_candidate":False,"scope":"Type6 Hennepin exact medicine roundtrip",
            "side":side,"readings":{},"selection":{},"values":{}}
    if not valid_img(img):
        result["reason"]="uncalibrated_layout";return result
    if side not in SPECS:
        result["reason"]="unverified_side";return result
    spec=SPECS[side]
    rois=BUY_ROIS if side=="buy" else SELL_ROIS
    selected=orange_ratio(img,BUY_FILL if side=="buy" else SELL_FILL)
    qty=orange_ratio(img,QTY_FILL if side=="buy" else SELL_QTY)
    result["selection"]={"action_fill":selected,"quantity_fill":qty}
    if selected<.90 or qty>.15:
        result["reason"]="action_not_uniquely_highlighted";return result
    # Keep prior .90 threshold for numeric fields; only the heading uses the
    # existing .85 threshold. Buy total uses a tightened ROI, not weaker OCR.
    readings={}
    for role,rect in rois.items():
        t=read_checked(img,reader,role,rect,.85 if role=="heading" else .90,result)
        if t is None:return result
        readings[role]=t.text
    labels={"station":STATION,"item":ITEM,
            "heading":"Купить товар" if side=="buy" else "Продать товар",
            side:"Купить" if side=="buy" else "Продать"}
    for role,value in labels.items():
        if norm(readings[role])!=norm(value):
            result["reason"]="exact_label_mismatch:"+role;return result
    actual={"station":STATION,"commodity":COMMODITY,"side":side,
            "quantity":fraction(readings["qty"]),"unit_price":unit_credits(readings["unit"]),
            "total":credits(readings["total"]),"balance":credits(readings["balance"]),
            "cargo":fraction(readings["cargo"]),
            "loss":loss_value(readings["loss"]) if side=="sell" else None}
    result["values"]=actual
    if (actual["quantity"]!=spec.quantity or actual["unit_price"]!=spec.unit
            or actual["total"]!=spec.total or actual["balance"]!=spec.balance
            or actual["cargo"]!=spec.cargo or actual["loss"]!=spec.loss
            or actual["quantity"][0]*actual["unit_price"]!=actual["total"]):
        result["reason"]="exact_numeric_fixture_mismatch";return result
    result.update(verified_fixture_candidate=True,reason="exact real-fixture fields and action selected",
                  limitation="visual candidate only; current OS foreground/journal and actual transaction separate")
    return result


def inspect_list_row(img,reader,side):
    """Selected row and detail title must independently agree. Even a match
    is only list evidence, never a confirmation dialog or permission to act."""
    result={"verified_row_detail_candidate":False,"side":side,"readings":{},
            "reason":"unknown_layout_or_side","submission_permit":False}
    if not valid_img(img) or side not in ROW_FILL:return result
    fill=orange_ratio(img,ROW_FILL[side])
    result["row_fill"]=fill
    if fill<.90:
        result["reason"]="row_not_selected";return result
    row=read_checked(img,reader,"row",ROW_TITLE[side],.90,result)
    if row is None:return result
    detail=read_checked(img,reader,"detail",DETAIL_TITLE,.90,result)
    if detail is None:return result
    if norm(row.text)!=norm(detail.text):
        result["reason"]="selected_row_detail_mismatch";return result
    if norm(row.text)!=norm(ITEM):
        result["reason"]="wrong_exact_row_label";return result
    result.update(verified_row_detail_candidate=True,reason="exact row and detail agree; not a confirmation")
    return result


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-dir",type=Path,required=True)
    p.add_argument("--side",choices=("buy","sell"),required=True)
    p.add_argument("--list-row",action="store_true")
    p.add_argument("frames",nargs="+",type=Path)
    args=p.parse_args(argv)
    reader=LocalLineOCR(args.model_dir)
    for path in args.frames:
        buf=path.read_bytes()
        img=cv2.imdecode(np.frombuffer(buf,np.uint8),cv2.IMREAD_COLOR)
        result=(inspect_list_row if args.list_row else inspect_dialog)(img,reader,args.side)
        print(json.dumps({"file":path.name,"sha256":hashlib.sha256(buf).hexdigest(),**result},
                         ensure_ascii=True),flush=True)
    return 0


if __name__=="__main__":raise SystemExit(main())
