"""Read-only normal-space Type-9 HUD evidence from real 2560x1600 fixtures.
Two independent position-specific distance labels must agree exactly with units.
Only normal-space context plus exact target labels permits interpreting bare
central digits as m/s. No game input, movement, or docking actions emitted.
"""
from dataclasses import dataclass
import argparse,json,math,re
from pathlib import Path
import cv2,numpy as np
from nav_fixture_recognition import read,standalone_ocr,Text
from docking_validation_lab import normalized

CENTER_NAME=(1320,737,1460,798)
CENTER_DIST=(1341,807,1414,833)
LEFT_NAME=(145,1167,491,1226)
LEFT_DIST=(508,1181,594,1228)
SPEED=(1509,1194,1551,1229)
MIN_SCORE=.82
MAIN=1<<24
FORBIDDEN=(1<<0)|(1<<1)|(1<<4)|(1<<17)|(1<<22)|(1<<23)|(1<<30)

@dataclass(frozen=True)
class NormalContext:
    system:str
    address:int
    station:str
    market_id:int
    status:dict
    ship:dict
    drop:dict
    exit:dict
    journal_sequence_verified:bool
    foreground:bool
    captured_at:float


def context_ok(c,now):
    if c is None or not c.journal_sequence_verified or not c.foreground or not math.isfinite(now) or not math.isfinite(c.captured_at) or not 0<=now-c.captured_at<=2:
        return False
    f=c.status.get("Flags")
    return (type(f) is int and bool(f&MAIN) and not f&FORBIDDEN and c.status.get("GuiFocus")==0
            and c.status.get("Destination_System")==c.address
            and normalized(c.status.get("Destination_Name",""))==normalized(c.station)
            and c.ship.get("status")=="in_space" and normalized(c.ship.get("cur_star_system",""))==normalized(c.system)
            and c.drop.get("event")=="SupercruiseDestinationDrop" and c.drop.get("MarketID")==c.market_id
            and c.drop.get("Threat")==0 and normalized(c.drop.get("Type",""))==normalized(c.station)
            and c.exit.get("event")=="SupercruiseExit" and c.exit.get("SystemAddress")==c.address
            and normalized(c.exit.get("StarSystem",""))==normalized(c.system) and c.exit.get("BodyType")=="Station"
            and normalized(c.exit.get("Body",""))==normalized(c.station) and c.exit.get("Taxi") is False and c.exit.get("Multicrew") is False)


def crop(img,r):
    l,t,rr,b=r;return img[t:b,l:rr]


def enlarge(img,tilt=False):
    if tilt:
        h,w=img.shape[:2];img=cv2.warpAffine(img,cv2.getRotationMatrix2D((w/2,h/2),-5,1),(w,h))
        return cv2.copyMakeBorder(cv2.resize(img,None,fx=4,fy=4,interpolation=cv2.INTER_CUBIC),15,15,15,15,cv2.BORDER_CONSTANT,value=(0,0,0))
    return cv2.resize(img,None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC)


def read_left_name(ocr,img):
    """Perspective makes Paddle emit two same-row words in reverse order.
    Sort ONLY this one-line name ROI by detected left x. Reject ambiguity,
    extra boxes, overlapping words and low-confidence content.
    """
    data,_=ocr.image_ocr(cv2.cvtColor(img,cv2.COLOR_BGR2BGRA),name="normal-hud-left-name")
    if data is None:return Text("",0)
    parts=[]
    try:
        for d in data:
            texts=d["rec_texts"];scores=d["rec_scores"];boxes=d["rec_boxes"]
            if not len(texts)==len(scores)==len(boxes):return Text("",0)
            for txt,score,b in zip(texts,scores,boxes):
                x,y,r,bt=map(float,b);score=float(score)
                if not all(math.isfinite(v) for v in (x,y,r,bt,score)) or r<=x or bt<=y or not 0<=score<=1:return Text("",0)
                parts.append((x,y,r,bt,str(txt),score))
    except (ValueError,TypeError,KeyError):return Text("",0)
    if not 1<=len(parts)<=6:return Text("",0)
    parts.sort(key=lambda p:p[0]);prev=None
    for p in parts:
        if prev is not None and (p[0]<prev[2]-2 or abs((p[1]+p[3])/2-(prev[1]+prev[3])/2)>max(p[3]-p[1],prev[3]-prev[1])*1.5):return Text("",0)
        prev=p
    return Text(" ".join(p[4] for p in parts),min(p[5] for p in parts))


def quantity_km(t):
    if t.confidence<MIN_SCORE:return None
    # English and Russian km/m are separately allowed; no ambiguous units or
    # inequalities, ETA, inferred decimals, or mixed-script substitutions.
    m=re.fullmatch(r"(\d{1,6}(?:[.,]\d{1,3})?)\s*(km|m|\u043a\u043c|\u043c)",normalized(t.text))
    if not m:return None
    n=float(m.group(1).replace(",","."));return n/1000 if m.group(2) in ("m","\u043c") else n


def bare_speed(t):
    if t.confidence<MIN_SCORE or not re.fullmatch(r"\d{1,4}",t.text.strip()):return None
    return int(t.text.strip())


def combine(target,center_name,left_name,d1,d2,speed,context_verified):
    evidence={"center_name":center_name.__dict__,"left_name":left_name.__dict__,"center_distance":d1.__dict__,"left_distance":d2.__dict__,"speed":speed.__dict__}
    exact=lambda t:t.confidence>=MIN_SCORE and normalized(t.text)==normalized(target)
    a,b=quantity_km(d1),quantity_km(d2)
    result={"verified":False,"context_verified":context_verified,"exact_target":exact(center_name) and exact(left_name),"distance_km":None,"speed_mps":None,"evidence":evidence,
            "distance_candidates_km":[a,b],"bare_speed_candidate":bare_speed(speed)}
    if not result["exact_target"]:result["reason"]="target_labels_unverified";return result
    if a is None or b is None or abs(a-b)>1e-9:result["reason"]="distance_labels_unverified_or_disagree";return result
    if not context_verified:result["reason"]="normal_space_context_unverified";return result
    s=bare_speed(speed)
    if s is None:result["reason"]="speed_unverified";return result
    result.update(verified=True,distance_km=max(a,b),speed_mps=s)
    return result


def inspect(img,ocr,target,context=None,now=None):
    if img is None or img.shape!=(1600,2560,3):return {"verified":False,"reason":"uncalibrated_layout"}
    center_name=read(ocr,enlarge(crop(img,CENTER_NAME)))
    left_name=read_left_name(ocr,enlarge(crop(img,LEFT_NAME)))
    d1=read(ocr,enlarge(crop(img,CENTER_DIST)))
    d2=read(ocr,enlarge(crop(img,LEFT_DIST),tilt=True))
    s=read(ocr,enlarge(crop(img,SPEED),tilt=True))
    valid=(now is not None and context is not None and normalized(context.station)==normalized(target) and context_ok(context,now))
    return combine(target,center_name,left_name,d1,d2,s,valid)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--target",required=True);p.add_argument("frames",nargs="+",type=Path);a=p.parse_args(argv);o=standalone_ocr()
    for f in a.frames:print(json.dumps({"file":str(f),**inspect(cv2.imread(str(f)),o,a.target)},ensure_ascii=True),flush=True)
    return 0

if __name__=="__main__":raise SystemExit(main())
