"""Offline-only controlled OCR comparison for the calibrated Elite game HUD.

Reads only a fixed manifest of reviewed game screenshots and cached Paddle
models; no game capture, control, model download, or production config edits.
Scores exact field correctness independently of confidence and runtime gates.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import statistics
import time

import cv2
import numpy as np
import nav_fixture_recognition as nav
import contacts_fixture_recognition as contacts
import occlusion_recovery_lab as warning
import station_service_recognition as service
from docking_validation_lab import normalized

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "debug-output"
TARGET = "Havilland's Inheritance"
DET_NAME = "PP-OCRv5_mobile_det"
REC_NAME = "cyrillic_PP-OCRv5_mobile_rec"

@dataclass(frozen=True)
class Field:
    id: str
    screenshot: str
    group: str
    roi: tuple[int, int, int, int] | None
    truth: str | int | tuple[str, int]
    kind: str = "text"
    threshold: float = .75
    baseline_transform: str = "raw"


def manifest():
    fields = [
        Field("nav_other", "ac73ea43c18f4703be4360a949c0b3e3", "nav_row", None, "Dyomin Legacy", "marked"),
        Field("nav_target", "772d956f66ba49d58649920c0cffbbf8", "nav_row", None, TARGET, "marked"),
    ]
    for key, fid in (("lock", "27bf59f8a4ee4f86a1691daeeac4a248"), ("sca", "336e2aa91b2746ee985f818140df9e9b")):
        fields += [Field(key+"_station", fid, "nav_dialog", nav.DIALOG_NAME, TARGET),
                   Field(key+"_action", fid, "nav_dialog", nav.DIALOG_ACTION, nav.LABELS[key])]
    for key, fid, label in (("unselected", "e68294e0bba34545863a9c330079de01", contacts.REQUEST),
                            ("selected", "8ad4e0d0e49b4a898d86b7bd5ac377c5", contacts.REQUEST),
                            ("cancel", "fcc63b19a34e4cb18186d608b007428c", contacts.CANCEL)):
        fields += [Field(key+"_tab", fid, "contacts", contacts.TAB_LABEL, contacts.CONTACTS, threshold=.82),
                   Field(key+"_row", fid, "contacts", contacts.ROW, TARGET, "marked", .82),
                   Field(key+"_header", fid, "contacts", contacts.HEADER, TARGET, threshold=.82),
                   Field(key+"_action", fid, "contacts", contacts.BUTTON, label, threshold=.82)]
    fields += [Field("adc_message", "99035392c5d84cf2a883f90c2c9a1747", "adc", contacts.ADC,
                     contacts.ADC_TEXT, threshold=.82, baseline_transform="3x"),
               Field("adc_pad", "99035392c5d84cf2a883f90c2c9a1747", "adc", contacts.PAD,
                     2, "pad", .82, "3x"),
               Field("occluded", warning.OCC_ID, "warning", warning.ROI, warning.OCC, baseline_transform="2x"),
               Field("center_needed", warning.CENTER_ID, "warning", warning.ROI, warning.CENTER, baseline_transform="2x"),
               Field("refuel_price", "c8c8f7954ea84b2d8789357285720394", "service", service.TOOLTIP,
                     (normalized(service.REFUEL_LABEL), 224), "quote", .85)]
    return tuple(fields)


def load_frame(field):
    if field not in manifest():
        raise ValueError("only reviewed fixture manifest entries allowed")
    path = FIXTURES / ("hud-diagnostic-" + field.screenshot + ".png")
    if path.resolve().parent != FIXTURES.resolve() or path.is_symlink() or not path.is_file():
        raise ValueError("fixture missing or outside local game directory")
    image = cv2.imread(str(path))
    if image is None or image.shape != (1600, 2560, 3) or image.dtype != np.uint8:
        raise ValueError("fixture has unvalidated geometry")
    return image


def nav_variants(img):
    """Use exactly the existing calibrated selection and inverse homography.
    Raw variant keeps only the same quadrilateral, avoiding adjacent rows.
    No arbitrary tilt or homography tuning on these fixtures.
    """
    row, bounds = nav.rows(img)
    if row is None:
        raise ValueError("ambiguous navigation selection")
    a, b = bounds[:2]
    y1, y2 = max(0, a-2), min(400, b+2)
    polygon = np.asarray([[[0,y1],[614,y1],[614,y2-1],[0,y2-1]]], dtype=np.float32)
    src = cv2.perspectiveTransform(polygon, np.linalg.inv(nav.WARP))[0]
    pts = np.round(src).astype(np.int32)
    x, y, w, h = cv2.boundingRect(pts)
    if min(x,y,w,h) < 0 or w <= 0 or h <= 0 or x+w > 2560 or y+h > 1600:
        raise ValueError("inverse calibration exceeds fixture")
    raw = img[y:y+h, x:x+w].copy()
    mask = np.zeros(raw.shape[:2], np.uint8)
    cv2.fillConvexPoly(mask, pts - np.array([x,y], np.int32), 255)
    raw[mask == 0] = 0
    return {"current": row, "unrectified": raw,
            "alternate": cv2.resize(row, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)}


def views(field, img):
    if img.shape != (1600,2560,3):
        raise ValueError("unvalidated layout")
    if field.group == "nav_row":
        return nav_variants(img)
    l,t,r,b = field.roi
    raw = img[t:b,l:r]
    if not raw.size:
        raise ValueError("empty ROI")
    def enlarged(f):
        return cv2.resize(raw,None,fx=f,fy=f,interpolation=cv2.INTER_CUBIC)
    baseline = {"raw":lambda:raw, "2x":lambda:enlarged(2), "3x":lambda:enlarged(3)}[field.baseline_transform]()
    alternate = enlarged(2) if field.baseline_transform == "raw" else raw
    return {"current":baseline,"alternate":alternate}


def convert_pipeline(data):
    texts, scores = [], []
    for result in data:
        texts.extend(result["rec_texts"])
        scores.extend(float(s) for s in result["rec_scores"])
    if (not texts or len(texts) != len(scores) or any(not math.isfinite(s) or s<0 or s>1 for s in scores)):
        return nav.Text("", 0.)
    return nav.Text(" ".join(texts), min(scores))


def parse(field, readout):
    """Exact structural match; no fuzzy matching or token substitution.
    Confidence does NOT affect correctness, only accepted-correct count.
    For numeric values parse with existing verified production semantics.
    """
    txt = readout.text
    if field.kind == "quote":
        q = service.parse_quote(nav.Text(txt,1.))
        return None if q is None else (q.label,q.cost)
    if field.kind == "pad":
        return contacts.adc_pad(nav.Text(txt,1.))
    n = normalized(txt)
    if field.kind == "marked" and n.startswith("<") and n.endswith(">"):
        n = n[1:-1].strip()
    return n


def score(field, readout):
    actual = parse(field,readout)
    truth = normalized(field.truth) if isinstance(field.truth,str) else field.truth
    correct = actual == truth
    confident = bool(math.isfinite(readout.confidence) and field.threshold <= readout.confidence <= 1.)
    return {"correct":correct,"confident":confident,"accepted_correct":correct and confident,
            "accepted_wrong":not correct and confident,"parsed":actual}


def model_dirs():
    # Model files already present locally. Refuse missing files rather than
    # initiating a download. This does not verify external provenance.
    base = Path.home()/".paddlex"/"official_models"
    det,rec = base/DET_NAME,base/REC_NAME
    for directory in (det,rec):
        for name in ("inference.json","inference.pdiparams","inference.yml"):
            p=directory/name
            if not p.is_file() or p.is_symlink() or p.stat().st_size<=0:
                raise ValueError("missing cached local model: "+str(p))
    return det,rec


def create_models(threads, direct=False):
    os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"]="True"
    os.environ["HF_HUB_OFFLINE"]="1"
    os.environ["OMP_NUM_THREADS"]=str(threads)
    os.environ["MKL_NUM_THREADS"]=str(threads)
    det,rec=model_dirs()
    from paddleocr import PaddleOCR, TextRecognition
    common=dict(device="cpu",cpu_threads=threads,enable_mkldnn=False)
    pipeline=PaddleOCR(text_detection_model_name=DET_NAME,text_detection_model_dir=str(det),
                       text_recognition_model_name=REC_NAME,text_recognition_model_dir=str(rec),
                       use_doc_orientation_classify=False,use_doc_unwarping=False,
                       use_textline_orientation=False,**common)
    rec_only=TextRecognition(model_name=REC_NAME,model_dir=str(rec),**common) if direct else None
    return pipeline,rec_only


def direct_read(rec_only,img):
    result=rec_only.predict(img)
    if len(result)!=1:
        return nav.Text("",0.)
    t,s=result[0]["rec_text"],float(result[0]["rec_score"])
    if not isinstance(t,str) or not math.isfinite(s) or not 0<=s<=1:
        return nav.Text("",0.)
    return nav.Text(t,s)


def timed(fn):
    start=time.perf_counter()
    result=fn()
    return result,(time.perf_counter()-start)*1000


def summarize(rows):
    summary={}
    for group in ("all",*dict.fromkeys(r["group"] for r in rows)):
        group_rows=[r for r in rows if group=="all" or r["group"]==group]
        variants={}
        for name in dict.fromkeys(r["variant"] for r in group_rows):
            v=[r for r in group_rows if r["variant"]==name]
            ms=sorted(r["elapsed_ms"] for r in v)
            variants[name]={"fields":len(v),"correct":sum(r["correct"] for r in v),
                            "accepted_correct":sum(r["accepted_correct"] for r in v),
                            "accepted_wrong":sum(r["accepted_wrong"] for r in v),
                            "p50_ms":round(statistics.median(ms),2),
                            "p95_ms":round(ms[max(0,math.ceil(.95*len(ms))-1)],2)}
        summary[group]=variants
    return summary


def run(threads=2,direct=False):
    if not 1<=threads<=4:
        raise ValueError("CPU threads must be 1..4")
    t=time.perf_counter()
    pipeline,rec_only=create_models(threads,direct)
    init_ms=(time.perf_counter()-t)*1000
    # One warm-up on known game ROI; not scored. Interleave variants per field
    # to reduce drift. No image capture nor synthetic labels.
    fields=manifest(); one=views(fields[0],load_frame(fields[0]))["current"]
    _,warmup_ms=timed(lambda:convert_pipeline(pipeline.predict(one)))
    direct_warmup_ms=None
    if rec_only is not None:
        _,direct_warmup_ms=timed(lambda:direct_read(rec_only,one))
    rows=[]
    for i,field in enumerate(fields):
        imgs=views(field,load_frame(field))
        for variant in (list(imgs) if i%2==0 else list(reversed(imgs))):
            image=imgs[variant]
            txt,lat=timed(lambda:convert_pipeline(pipeline.predict(image)))
            rows.append({"field":field.id,"group":field.group,"variant":variant,
                         "truth":field.truth,"text":txt.text,"confidence":txt.confidence,
                         "elapsed_ms":round(lat,2),**score(field,txt)})
        if rec_only is not None:
            txt,lat=timed(lambda:direct_read(rec_only,imgs["current"]))
            rows.append({"field":field.id,"group":field.group,"variant":"rec_only",
                         "truth":field.truth,"text":txt.text,"confidence":txt.confidence,
                         "elapsed_ms":round(lat,2),**score(field,txt)})
    det,rec=model_dirs()
    return {"device":"cpu","cpu_threads":threads,"init_ms":round(init_ms,2),
            "warmup_ms":round(warmup_ms,2),"rec_only_warmup_ms":direct_warmup_ms,
            "versions":{x:importlib.metadata.version(x) for x in ("paddleocr","paddlex","paddlepaddle","opencv-python")},
            "model_sha256":{p.name:hashlib.sha256((p/"inference.pdiparams").read_bytes()).hexdigest() for p in (det,rec)},
            "summary":summarize(rows),"rows":rows,
            "limitations":"Reviewed fixtures reused for calibration; no holdout; no automatic authorization. Latency includes model pipeline preprocessing, inference and postprocessing; excludes fixture decode and ROI geometry/resize outside the pipeline. Compare on same machine/threads."}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--threads",type=int,choices=(1,2,3,4),default=2)
    parser.add_argument("--rec-only",action="store_true",help="benchmark cached recognition-only model separately")
    a=parser.parse_args(argv)
    print(json.dumps(run(a.threads,a.rec_only),ensure_ascii=True,indent=2),flush=True)
    return 0

if __name__=="__main__":raise SystemExit(main())
