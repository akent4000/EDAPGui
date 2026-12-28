"""Read-only fixture recognizer for one Elite Dangerous Russian Buy dialog.

Calibrated solely on four real saved 2560x1600 frame fixtures. Verifies the
HN shock-mount example with quantity 1 and exact values, not arbitrary buying
or selling. The result is a fixture candidate, not an actual submission permit.
No game capture, input, network, active/autopilot imports, or UI writes.
"""
from dataclasses import dataclass,asdict
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import unicodedata
import cv2
import numpy as np


W,H=2560,1600
# Measured actual UI positions. In particular, station crop must not include
# adjacent header text: wider 730px crop was confidently wrong/uncertain.
ROIS={
    "station":(180,211,560,270),
    "heading":(680,350,1325,420),
    "item":(760,495,1328,545),
    "qty":(925,570,1110,630),
    "total":(885,704,1150,770),
    "unit":(875,764,1150,805),
    "buy":(900,844,1100,890),
    "balance":(1115,1037,1340,1085),
    "cargo":(1250,1095,1340,1135),
}
BUY_FILL=(685,830,1334,905)
QTY_FILL=(685,565,1334,640)
STATION="Havilland's Inheritance"
ITEM="Разрядная установка HN"
COMMODITY="hnshockmount"
QUANTITY=1
CAPACITY=784
UNIT=158
TOTAL=158
BALANCE=215317879
CARGO=0
# Thresholds are deliberately tight for this one measured fixture family.
CONFIDENCE={"heading":.85,**{k:.90 for k in ROIS if k!="heading"}}


@dataclass(frozen=True)
class Text:
    text:str
    confidence:float


def norm(text):
    return unicodedata.normalize("NFC",text).strip().replace("\u00a0"," ").casefold()


def crop(img,rect):
    x,y,r,b=rect
    return img[y:b,x:r]


def orange_ratio(img,rect):
    hsv=cv2.cvtColor(crop(img,rect),cv2.COLOR_BGR2HSV)
    return float(((hsv[:,:,0]>=8)&(hsv[:,:,0]<=40)&(hsv[:,:,1]>=150)&(hsv[:,:,2]>=160)).mean())


def credits(text):
    # Accept only visually equivalent Cyrillic/Latin currency marker, not
    # fuzzy numeric repair, missing units, decimal values or arbitrary strings.
    m=re.fullmatch(r"([0-9]+|[0-9]{1,3}(?: [0-9]{3}){1,3})\s*[кk][рp]\.?",norm(text))
    if m is None:return None
    return int(m.group(1).replace(" ",""))


def fraction(text):
    m=re.fullmatch(r"([0-9]{1,4})/([0-9]{1,4})",norm(text))
    return (int(m.group(1)),int(m.group(2))) if m else None


def unit_credits(text):
    m=re.fullmatch(r"за единицу:\s*(.+)",norm(text))
    return credits(m.group(1)) if m else None


def inspect(img,reader):
    """Return candidate only when *every* calibrated field independently
    matches this exact labeled fixture, with selected Buy strongly confirmed.
    Reader is one-line OCR callable; no external expected values passed.
    """
    result={"verified_fixture_candidate":False,"scope":"HN exact Buy fixture only",
            "selection":{},"readings":{},"values":{}}
    if not isinstance(img,np.ndarray) or img.shape!=(H,W,3) or img.dtype!=np.uint8:
        result["reason"]="uncalibrated_layout";return result
    buy=orange_ratio(img,BUY_FILL)
    qty=orange_ratio(img,QTY_FILL)
    result["selection"]={"buy_fill":buy,"quantity_fill":qty}
    if buy<.90 or qty>.15:
        result["reason"]="buy_not_uniquely_highlighted";return result
    readings={}
    for role,rect in ROIS.items():
        try:
            t=reader(crop(img,rect))
            if not isinstance(t,Text) or type(t.text) is not str or not math.isfinite(t.confidence):
                result["reason"]="invalid_ocr_reading:"+role;return result
        except Exception:
            result["reason"]="ocr_failed:"+role;return result
        readings[role]=t
        result["readings"][role]=asdict(t)
        if not CONFIDENCE[role]<=t.confidence<=1:
            result["reason"]="low_ocr_confidence:"+role;return result
    labels={"station":STATION,"heading":"Купить товар","item":ITEM,"buy":"Купить"}
    for role,expected in labels.items():
        if norm(readings[role].text)!=norm(expected):
            result["reason"]="exact_label_mismatch:"+role;return result
    actual={
        "station":STATION,"commodity":COMMODITY,"side":"buy",
        "quantity":fraction(readings["qty"].text),
        "unit_price":unit_credits(readings["unit"].text),
        "total":credits(readings["total"].text),
        "balance":credits(readings["balance"].text),
        "cargo":fraction(readings["cargo"].text),
    }
    result["values"]=actual
    if (actual["quantity"]!=(QUANTITY,CAPACITY) or actual["unit_price"]!=UNIT
            or actual["total"]!=TOTAL or actual["balance"]!=BALANCE
            or actual["cargo"]!=(CARGO,CAPACITY)
            or actual["quantity"][0]*actual["unit_price"]!=actual["total"]):
        result["reason"]="exact_numeric_fixture_mismatch";return result
    result.update(verified_fixture_candidate=True,reason="all actual fixture fields and Buy selection matched",
                  limitation="MarketID/system and current foreground are not read from pixels; no live submission permit")
    return result


class LocalLineOCR:
    """One local cached PP-OCRv5 Cyrillic recognizer, 2 CPU threads, no detector.
    Initialization requires the explicit cached model directory. No download.
    """
    def __init__(self,model_dir):
        path=Path(model_dir)
        if not path.is_dir() or not (path/"inference.yml").is_file():
            raise ValueError("cached recognition model unavailable")
        os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK","True")
        os.environ.setdefault("OMP_NUM_THREADS","1")
        from paddleocr import TextRecognition
        self.model=TextRecognition(model_name="cyrillic_PP-OCRv5_mobile_rec",
            model_dir=str(path),device="cpu",cpu_threads=2,enable_mkldnn=False)

    def __call__(self,img):
        result=self.model.predict(img,batch_size=1)[0]
        return Text(result["rec_text"],float(result["rec_score"]))


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-dir",type=Path,required=True)
    p.add_argument("frames",nargs="+",type=Path)
    args=p.parse_args(argv)
    reader=LocalLineOCR(args.model_dir)
    for path in args.frames:
        image_bytes=path.read_bytes()
        img=cv2.imdecode(np.frombuffer(image_bytes,np.uint8),cv2.IMREAD_COLOR)
        result=inspect(img,reader)
        print(json.dumps({"file":path.name,"sha256":hashlib.sha256(image_bytes).hexdigest(),
                          **result},ensure_ascii=True),flush=True)
    return 0


if __name__=="__main__":
    raise SystemExit(main())
