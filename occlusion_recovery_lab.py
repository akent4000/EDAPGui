"""Read-only Elite Dangerous HUD warning classifier and supervised recovery audit.
Uses offline game screenshot geometry only. No inputs, steering, thrust, or
control token; records observed human-supervised transitions, fails closed.
"""
from dataclasses import dataclass
from enum import Enum
import argparse,json,math
from pathlib import Path
import cv2,numpy as np
from docking_validation_lab import normalized
from nav_fixture_recognition import read,standalone_ocr,Text

ROOT=Path(__file__).parent
OCC_ID="403eb6ad783c444bad12b5dc819bb319"
CENTER_ID="73c544c44a024dd19038838b7def9f8f"
OCC="\u0426\u0435\u043b\u044c \u043d\u0435 \u0432 \u043f\u0440\u044f\u043c\u043e\u0439 \u0432\u0438\u0434\u0438\u043c\u043e\u0441\u0442\u0438, \u043f\u0435\u0440\u0435\u043c\u0435\u0441\u0442\u0438\u0442\u0435\u0441\u044c"
CENTER="\u0426\u0435\u043d\u0442\u0440\u0438\u0440\u043e\u0432\u0430\u0442\u044c\u0441\u044f \u043d\u0430 \u043d\u0430\u0437\u043d\u0430\u0447\u0435\u043d\u043d\u0443\u044e \u0446\u0435\u043b\u044c"
LABEL={"occluded":OCC,"center_needed":CENTER}
ROI=(1065,568,1495,605)

def warning_crop(img):
    if img is None or img.shape!=(1600,2560,3):return None
    l,t,r,b=ROI
    return img[t:b,l:r]


def orange_mask(crop):
    hsv=cv2.cvtColor(crop,cv2.COLOR_BGR2HSV)
    # Exclude red warning icon, white starfield, dark background.
    return ((hsv[:,:,0]>=8)&(hsv[:,:,0]<=40)&(hsv[:,:,1]>=110)&(hsv[:,:,2]>=105)).astype(np.uint8)*255


def templates(occluded,center):
    out={}
    for key,im in [("occluded",occluded),("center_needed",center)]:
        c=warning_crop(im)
        if c is None:raise ValueError("unvalidated reference image")
        mask=orange_mask(c); pts=cv2.findNonZero(mask)
        if pts is None:raise ValueError("empty warning reference")
        x,y,w,h=cv2.boundingRect(pts)
        if w<100 or h<8:raise ValueError("reference too small")
        out[key]=mask[y:y+h,x:x+w].copy()
    return out


def classify(img,ocr,refs):
    result={"message":"unknown","verified":False,"scores":{},"text":"","confidence":0.0}
    c=warning_crop(img)
    if c is None:return result
    mask=orange_mask(c)
    if np.count_nonzero(mask)<100:return result
    for k,ref in refs.items():
        if mask.shape[0]<ref.shape[0] or mask.shape[1]<ref.shape[1]:continue
        result["scores"][k]=float(cv2.minMaxLoc(cv2.matchTemplate(mask,ref,cv2.TM_CCOEFF_NORMED))[1])
    scores=sorted(result["scores"].items(),key=lambda x:x[1],reverse=True)
    if len(scores)!=2 or scores[0][1]<.80 or scores[0][1]-scores[1][1]<.10:return result
    candidate=scores[0][0]; result["message_candidate"]=candidate
    # Contrast-enhance orange text without fabricating a word or guessing OCR.
    text=read(ocr,cv2.resize(c,None,fx=2,fy=2,interpolation=cv2.INTER_CUBIC))
    result.update(text=text.text,confidence=text.confidence)
    if text.confidence>=.75 and normalized(text.text)==normalized(LABEL[candidate]):
        result.update(message=candidate,verified=True)
    return result


SC=1<<4; MAIN=1<<24; UNSAFE=((1<<0)|(1<<1)|(1<<17)|(1<<22)|(1<<23)|(1<<30))
class Phase(str,Enum):
    READY="ready"; OBSERVING="observing"; CENTER_NEEDED="center_needed"; COMPLETE="complete"; FAILED="failed"

@dataclass(frozen=True)
class Observation:
    captured_at:float
    system:str
    system_address:int
    station:str
    flags:int
    gui_focus:int
    foreground:bool
    message:str
    message_verified:bool
    distance_ls:float|None
    measured_speed_km_s:float|None
    hud_quantity_verified:bool
    # Independent supervised visible center/world evidence; message alone is not enough.
    center_clear:bool
    displacement_verified:bool
    heat_pct:float|None
    hull_pct:float|None
    throttle_zero_verified:bool

class RecoveryAudit:
    """Record supervised occlusion recovery, not a flight controller.
    The caller provides actual observations after operator-controlled step.
    No output is a permission to turn or accelerate. Completion means only
    clear center-needed + settled low-speed evidence, not docking or SCA active.
    """
    def __init__(self,system,address,station,*,max_steps=6,max_seconds=300,max_distance_ls=2.0,max_delta_ls=.7,min_settle_samples=2,max_settled_speed_km_s=32):
        self.system,self.address,self.station=system,address,station
        self.max_steps=max_steps;self.max_seconds=max_seconds;self.max_distance_ls=max_distance_ls;self.max_delta_ls=max_delta_ls
        self.min_settle_samples=min_settle_samples;self.max_settled_speed_km_s=max_settled_speed_km_s
        self.phase=Phase.READY;self.reason="";self.start_time=None;self.last_now=None;self.last_capture=None
        self.initial_distance=None;self.initial_hull=None;self.steps=0;self.settle_samples=0;self.last_speed=None
    def fail(self,reason):
        if self.phase not in (Phase.COMPLETE,Phase.FAILED):self.phase,self.reason=Phase.FAILED,reason
        return False
    def _observe(self,o,now):
        if not math.isfinite(now) or (self.last_now is not None and now<self.last_now):return self.fail("invalid_monotonic_clock")
        self.last_now=now
        if self.start_time is not None and now-self.start_time>=self.max_seconds:return self.fail("recovery_timeout")
        if not math.isfinite(o.captured_at) or not 0<=now-o.captured_at<=2 or (self.last_capture is not None and o.captured_at<=self.last_capture):return self.fail("stale_observation")
        self.last_capture=o.captured_at
        if (not o.foreground or o.gui_focus!=0 or type(o.flags) is not int or not o.flags&SC or not o.flags&MAIN or o.flags&UNSAFE):return self.fail("invalid_flight_state")
        if (normalized(o.system)!=normalized(self.system) or o.system_address!=self.address or normalized(o.station)!=normalized(self.station)):return self.fail("target_changed")
        if not o.message_verified or o.message not in ("occluded","center_needed"):return self.fail("warning_unverified")
        if (not o.hud_quantity_verified or o.distance_ls is None or o.measured_speed_km_s is None or not math.isfinite(o.distance_ls) or not math.isfinite(o.measured_speed_km_s) or not 0<o.distance_ls<=self.max_distance_ls or o.measured_speed_km_s<0):return self.fail("hud_quantity_unverified")
        if self.initial_distance is not None and abs(o.distance_ls-self.initial_distance)>self.max_delta_ls:return self.fail("distance_budget_exceeded")
        if (o.heat_pct is None or o.hull_pct is None or not math.isfinite(o.heat_pct) or not math.isfinite(o.hull_pct) or not 0<=o.heat_pct<=60 or not 0<o.hull_pct<=100):return self.fail("ship_health_unverified_or_hot")
        if self.initial_hull is not None and o.hull_pct<self.initial_hull:return self.fail("hull_loss")
        return True
    def begin(self,o,now):
        if self.phase!=Phase.READY:return False
        if not self._observe(o,now):return False
        if o.message!="occluded" or not o.throttle_zero_verified or o.measured_speed_km_s>self.max_settled_speed_km_s:return self.fail("not_settled_occluded_start")
        self.initial_distance=o.distance_ls;self.initial_hull=o.hull_pct;self.start_time=now
        self.phase=Phase.OBSERVING;return True
    def observe(self,o,now,*,completed_supervised_step=False):
        if self.phase not in (Phase.OBSERVING,Phase.CENTER_NEEDED):return False
        if not self._observe(o,now):return False
        if completed_supervised_step:
            self.steps+=1;self.settle_samples=0;self.last_speed=None
            if self.steps>self.max_steps:return self.fail("step_budget_exceeded")
            if not o.displacement_verified or not o.throttle_zero_verified:return self.fail("displacement_or_zero_throttle_unverified")
        if o.message=="center_needed":
            if not o.center_clear or not o.displacement_verified:return self.fail("clear_displacement_unverified")
            self.phase=Phase.CENTER_NEEDED
            stable=(o.throttle_zero_verified and o.measured_speed_km_s<=self.max_settled_speed_km_s and
                    (self.last_speed is None or abs(o.measured_speed_km_s-self.last_speed)<=1.0))
            self.settle_samples=self.settle_samples+1 if stable else 0
            self.last_speed=o.measured_speed_km_s
            if self.settle_samples>=self.min_settle_samples:self.phase=Phase.COMPLETE
        elif self.phase==Phase.CENTER_NEEDED:return self.fail("occlusion_reappeared")
        return True


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("frames",nargs="+",type=Path);a=p.parse_args(argv)
    ref=lambda id:cv2.imread(str(ROOT/"debug-output"/("hud-diagnostic-"+id+".png")))
    ts=templates(ref(OCC_ID),ref(CENTER_ID));o=standalone_ocr()
    for f in a.frames:print(json.dumps({"file":str(f),**classify(cv2.imread(str(f)),o,ts)},ensure_ascii=True),flush=True)
    return 0

if __name__=="__main__":raise SystemExit(main())
