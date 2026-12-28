"""Offline recognition of the actual Type-9 Russian navigation layout, 2560x1600.
Evidence only. Never opens a panel, moves selection, or sends a game key.
Geometry calibrated solely against five saved real screenshots (same camera/HUD).
An unknown layout/resolution or ambiguous match is rejected, not extrapolated.
"""
from dataclasses import dataclass
import argparse,json,logging,math,re,sys
from pathlib import Path
from types import SimpleNamespace
import cv2,numpy as np
from docking_validation_lab import normalized

W,H=2560,1600
NAV_TAB=(420,435,750,472)
LOCK_TILE=(610,1070,810,1118)
SCA_TILE=(835,1050,1020,1100)
DIALOG_NAME=(690,475,1350,535)
DIALOG_ACTION=(605,995,1260,1055)
HUD_TARGET=(2038,724,2400,800)
HUD_DISTANCE=(2420,813,2558,872)
HUD_SPEED=(2380,995,2525,1050)
SRC=np.float32([[790,694],[1620,653],[1635,1036],[805,1091]])
DST=np.float32([[0,0],[830,0],[830,400],[0,400]])
WARP=cv2.getPerspectiveTransform(SRC,DST)
LABELS={"lock":"\u0417\u0430\u0444\u0438\u043a\u0441\u0438\u0440\u043e\u0432\u0430\u0442\u044c \u043f\u0443\u043d\u043a\u0442 \u043d\u0430\u0437\u043d\u0430\u0447\u0435\u043d\u0438\u044f",
        "sca":"\u041f\u043e\u043c\u043e\u0449\u044c \u0432 \u0433\u0438\u043f\u0435\u0440\u043a\u0440\u0435\u0439\u0441\u0435\u0440\u0441\u043a\u043e\u043c \u0440\u0435\u0436\u0438\u043c\u0435"}

@dataclass(frozen=True)
class Text:
    text:str
    confidence:float


def rect(img,r):
    l,t,rr,b=r; return img[t:b,l:rr]


def yellow(img):
    h=cv2.cvtColor(img,cv2.COLOR_BGR2HSV)
    return (h[:,:,0]>=8)&(h[:,:,0]<=40)&(h[:,:,1]>=150)&(h[:,:,2]>=160)


def ratio(img,r):return float(yellow(rect(img,r)).mean())


def rows(img):
    """Find one coherent highlighted wide row in rectified list text area."""
    warped=cv2.warpPerspective(img,WARP,(830,400)); profile=yellow(warped).mean(axis=1)
    inds=np.flatnonzero(profile>=.75)
    if not len(inds):return None,None
    blocks=np.split(inds,np.where(np.diff(inds)>1)[0]+1)
    if len(blocks)!=1 or not 15<=len(blocks[0])<=55:return None,None
    block=blocks[0]; a,b=int(block[0]),int(block[-1])+1
    # Include the dark letters on selected yellow row but no adjacent row.
    return warped[max(0,a-2):min(400,b+2),:615],(a,b,float(np.mean(profile[block])))


def read(ocr,img):
    if img is None or not img.size:return Text("",0)
    data,tokens=ocr.image_ocr(cv2.cvtColor(img,cv2.COLOR_BGR2BGRA),name="nav-fixture")
    if data is None or not tokens:return Text("",0)
    scores=[]
    try:
        for item in data:scores.extend(float(s) for s in item["rec_scores"])
    except (TypeError,KeyError,ValueError):return Text("",0)
    if len(scores)!=len(tokens) or not scores or not all(math.isfinite(x) and 0<=x<=1 for x in scores):return Text("",0)
    return Text(" ".join(tokens),min(scores))


def exact(reading,expected,*,marked=False):
    s=normalized(reading.text)
    if marked and s.startswith("<") and s.endswith(">"):
        s=s[1:-1].strip()
    return reading.confidence>=.75 and s==normalized(expected)


def hud_quantity(t,kind):
    """Candidate numeric quantity only; OCR is never a calibrated control measurement."""
    if t.confidence<.75:return None
    s=normalized(t.text)
    units={"distance":{"\u0441\u0432.\u0441":299792.458,"\u043a\u043c":1,"\u043c\u043c":1000,"\u043c":.001},
           "speed":{"\u043a\u043c/\u0441":1000,"\u043c/\u0441":1}}[kind]
    m=re.fullmatch(r"(\d{1,7}(?:[.,]\d{1,3})?)\s*(.+)",s)
    if not m:return None
    unit=m.group(2).replace(" ","")
    if unit not in units:return None
    return float(m.group(1).replace(",","."))*units[unit]


def inspect(img,ocr,target):
    result={"classification":"unknown","target":target,"exact_target":False,"action":None,"evidence":{}}
    if img is None or img.shape!=(H,W,3):result["reason"]="uncalibrated_layout";return result
    nav,lock,sca=(ratio(img,r) for r in (NAV_TAB,LOCK_TILE,SCA_TILE))
    result["evidence"]["highlight_ratios"]={"nav":nav,"lock":lock,"sca":sca}
    if nav>.80 and max(lock,sca)<.20:
        row,bounds=rows(img)
        if row is None:result["reason"]="ambiguous_selected_row";return result
        txt=read(ocr,row); result["evidence"]["row"]=txt.__dict__; result["evidence"]["rectified_row_bounds"]=bounds
        result["classification"]="navigation_row"
        result["exact_target"]=exact(txt,target,marked=True)
        # HUD may show independent selected target. Never confuse it with hover row.
        hud=read(ocr,rect(img,HUD_TARGET)); result["evidence"]["hud_target"]=hud.__dict__
        if exact(hud,target):
            d=read(ocr,rect(img,HUD_DISTANCE)); s=read(ocr,rect(img,HUD_SPEED))
            result["evidence"].update(hud_distance=d.__dict__,hud_speed=s.__dict__,
                                      candidate_distance_km=hud_quantity(d,"distance"),candidate_speed_mps=hud_quantity(s,"speed"))
            result["classification"]="selected_target_hud"
        return result
    if nav<.20 and ((lock>.80 and sca<.20) or (sca>.80 and lock<.20)):
        action="lock" if lock>sca else "sca"
        name=read(ocr,rect(img,DIALOG_NAME)); label=read(ocr,rect(img,DIALOG_ACTION))
        result["classification"]="station_dialog"; result["evidence"].update(dialog_station=name.__dict__,dialog_action=label.__dict__)
        result["exact_target"]=exact(name,target)
        if result["exact_target"] and exact(label,LABELS[action]):result["action"]=action
        else:result["reason"]="dialog_name_or_action_unverified"
        return result
    result["reason"]="ambiguous_highlight_or_unknown_layout";return result


def standalone_ocr():
    # Existing EDlogger rotates active autopilot.log at import. Isolate in this
    # standalone offline process; never replace logger inside EDAPGui itself.
    if "EDlogger" not in sys.modules: sys.modules["EDlogger"]=SimpleNamespace(logger=logging.getLogger("offline_nav_fixture"))
    from OCR import OCR
    return OCR(SimpleNamespace(config={"OCRLanguage":"ru","OCRMobile":True},debug_ocr=False),None)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--target",required=True);p.add_argument("frames",nargs="+",type=Path);a=p.parse_args(argv)
    o=standalone_ocr()
    for filepath in a.frames:
        img=cv2.imread(str(filepath)); print(json.dumps({"file":str(filepath),**inspect(img,o,a.target)},ensure_ascii=True),flush=True)
    return 0

if __name__=="__main__":raise SystemExit(main())
