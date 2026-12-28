"""Read-only, offline image diagnostic for *Elite Dangerous* game screenshots.

Tuned to one labeled magenta-star frame. Positive region overlap means a
candidate visual star-like region obscures the viewport center. It does NOT
prove geometry or target occlusion, and a negative is NOT proof of clearance.
No screen capture, game input, live control, filesystem writes, or networking.
"""
from dataclasses import asdict, dataclass
import argparse
import json
import re
from typing import Optional
import cv2
import numpy as np


SUN_ROI=(.30,.30,.70,.68)
HEAT_ROI=(.4105,.7256,.4395,.75625)  # labeled Type-9 2560x1600 frame ONLY


@dataclass(frozen=True)
class Diagnostic:
    width: int
    height: int
    brightness_threshold: int
    brightness_percent: float
    old_brightness_alert: bool
    hue_mask_percent: float
    component_percent: float
    center_overlap_percent: float
    candidate_center_obstruction: bool
    note: str


def crop(frame,roi):
    h,w=frame.shape[:2]
    l,t,r,b=roi
    return frame[round(h*t):round(h*b),round(w*l):round(w*r)]


def diagnose(frame,brightness_threshold=125):
    if (not isinstance(frame,np.ndarray) or frame.dtype!=np.uint8 or frame.ndim!=3
            or frame.shape[2]!=3 or min(frame.shape[:2])<100):
        raise ValueError("expected BGR uint8 screenshot")
    if type(brightness_threshold) is not int or not 0<=brightness_threshold<=255:
        raise ValueError("brightness threshold must be a byte")
    h,w=frame.shape[:2]
    roi=crop(frame,SUN_ROI)
    # Replicates original grayscale cutoff, not HSV brightness.
    gray=cv2.cvtColor(roi,cv2.COLOR_BGR2GRAY)
    bright=float(np.mean(gray>brightness_threshold)*100)
    hsv=cv2.cvtColor(roi,cv2.COLOR_BGR2HSV)
    hue,sat,val=cv2.split(hsv)
    mask=((((hue<=12)|(hue>=145))&(sat>=100)&(val>=70))).astype(np.uint8)
    hue_pct=float(np.mean(mask)*100)
    # Scale with source image: thin HUD elements and isolated stars are rejected.
    k=max(3,round(min(mask.shape)*.015))|1
    kernel=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(k,k))
    clean=cv2.morphologyEx(mask,cv2.MORPH_OPEN,kernel)
    n,labels,stats,_=cv2.connectedComponentsWithStats(clean,8)
    yy,xx=np.ogrid[:mask.shape[0],:mask.shape[1]]
    # Optical center is frame (50%,50%), not ROI geometric center (50%,49%).
    cx=(.5-SUN_ROI[0])/(SUN_ROI[2]-SUN_ROI[0])*mask.shape[1]
    cy=(.5-SUN_ROI[1])/(SUN_ROI[3]-SUN_ROI[1])*mask.shape[0]
    radius=min(h,w)*.04
    central=(xx-cx)**2+(yy-cy)**2<=radius**2
    best_area=best_overlap=0.0
    candidate=False
    for i in range(1,n):
        _,_,cw,ch,area=stats[i]
        area_pct=100*int(area)/mask.size
        # A substantial filled component, not a few bright pixels or a thin line.
        if (area_pct<5 or cw<mask.shape[1]*.10 or ch<mask.shape[0]*.15
                or area/(cw*ch)<.45):
            continue
        overlap=100*int(np.count_nonzero((labels==i)&central))/int(np.count_nonzero(central))
        if overlap>best_overlap or (overlap==best_overlap and area_pct>best_area):
            best_area,best_overlap=area_pct,overlap
        if overlap>=50:
            candidate=True
    return Diagnostic(w,h,brightness_threshold,bright,int(bright)>5,hue_pct,
                      best_area,best_overlap,candidate,
                      "candidate only; no target identity, no geometry, no clearance proof")


def heat_crop(frame):
    """Fixed fixture ROI; callers must calibrate for cockpit/FOV/resolution."""
    return crop(frame,HEAT_ROI)


def heat_candidate(tokens,scores,*,min_confidence=.90)->Optional[int]:
    """Accept only a single explicit percent token; not a trusted heat reading."""
    if len(tokens)!=1 or len(scores)!=1 or not 0<=scores[0]<=1 or scores[0]<min_confidence:
        return None
    match=re.fullmatch(r"([0-9]{1,3})%",tokens[0].strip())
    if not match:
        return None
    heat=int(match.group(1))
    return heat if heat<=300 else None


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image",help="explicit saved Elite Dangerous screenshot")
    parser.add_argument("--threshold",type=int,default=125)
    args=parser.parse_args()
    frame=cv2.imread(args.image)
    result=diagnose(frame,args.threshold)
    print(json.dumps({**asdict(result),"heat_roi":HEAT_ROI,
                      "heat_ocr":"not performed; optional local OCR only"}))


if __name__=="__main__":
    main()
