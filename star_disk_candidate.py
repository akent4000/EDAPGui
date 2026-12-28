"""Read-only Elite Dangerous visible stellar-disk / glare diagnostic candidate.

This describes game screenshots, not distances, trajectories, occlusion proof,
flight safety or input commands. No live capture. A missing disk cannot establish
clearance; the star/planet can remain close outside the view. Sector is a dark
screen patch only, never a movement instruction or a clearance certificate.
"""
from dataclasses import dataclass,asdict
import argparse,json
import cv2,numpy as np

SIZE=(640,400) # calibrated aspect ratio 2560x1600
ROI=(140,60,510,265)
SECTORS={'upper_left':(205,115),'left':(185,200),'upper':(320,100),'upper_right':(435,115),'right':(455,200)}

@dataclass(frozen=True)
class Component:
    kind:str
    area_percent:float
    center_percent:float
    bbox:tuple
    touches_viewport:bool

@dataclass(frozen=True)
class Sector:
    label:str
    center_native:tuple
    warm_disk_percent:float
    magenta_percent:float
    red_glow_percent:float
    neutral_bright_percent:float
    gray_p90:float

@dataclass(frozen=True)
class Diagnostic:
    visual_state:str
    candidate_center_obstruction:bool
    center_glow_or_saturation:bool
    components:tuple
    darker_visual_sector:Sector|None
    clearance_proven:bool=False
    note:str='Visual evidence only; cannot establish target identity, distance, exclusion zone or positional clearance.'


def _masks(im):
    b,g,r=cv2.split(im);h,s,v=cv2.split(cv2.cvtColor(im,cv2.COLOR_BGR2HSV)); gray=cv2.cvtColor(im,cv2.COLOR_BGR2GRAY)
    warm=(v>=235)&(gray>=165)&(r.astype(np.int16)-b.astype(np.int16)>=12)&(r>=g)
    magenta=(h>=145)&(s>=100)&(v>=70)
    red=(h<=12)&(s>=100)&(v>=70)
    neutral=(gray>=205)&(s<=50)
    return {'warm_brilliant_disk':warm,'magenta_disk_candidate':magenta,'red_glow_candidate':red,'neutral_bright_field':neutral},gray


def _components(mask,kind,center):
    clean=cv2.morphologyEx(mask.astype(np.uint8),cv2.MORPH_OPEN,cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(5,5)))
    n,labels,stats,_=cv2.connectedComponentsWithStats(clean,8);out=[]
    for i in range(1,n):
        x,y,w,h,area=map(int,stats[i]);pct=100*area/mask.size
        if pct<5 or w<mask.shape[1]*.10 or h<mask.shape[0]*.15 or area/(w*h)<.40:continue
        overlap=100*float(np.count_nonzero(center&(labels==i)))/float(np.count_nonzero(center))
        out.append(Component(kind,pct,overlap,(x+ROI[0],y+ROI[1],x+w+ROI[0],y+h+ROI[1]),x==0 or y==0 or x+w==mask.shape[1] or y+h==mask.shape[0]))
    return sorted(out,key=lambda v:v.area_percent,reverse=True)


def diagnose(frame):
    if not isinstance(frame,np.ndarray) or frame.dtype!=np.uint8 or frame.shape!=(1600,2560,3):raise ValueError('exact 2560x1600 BGR game screenshot required')
    im=cv2.resize(frame,SIZE,interpolation=cv2.INTER_AREA); masks,gray=_masks(im)
    l,t,r,b=ROI;yy,xx=np.ogrid[t:b,l:r]
    central=(xx-320)**2+(yy-200)**2<=18**2
    components=[]
    for kind,mask in masks.items():components.extend(_components(mask[t:b,l:r],kind,central))
    disks=tuple(c for c in components if c.kind in ('warm_brilliant_disk','magenta_disk_candidate'))
    center_disk=any(c.center_percent>=50 for c in disks)
    center_glow=any(c.center_percent>=50 and c.kind in ('red_glow_candidate','neutral_bright_field') for c in components)
    if center_disk:state='visible_disk_center_obstruction'
    elif disks:state='visible_disk_off_center_glow_or_clearance_unknown'
    elif components:state='glare_or_bright_field_clearance_unknown'
    else:state='no_large_disk_detected_clearance_unknown'
    # Sample dark *visible* patches. Report only if centered disk positively
    # observed, all obstruction/glare masks absent in candidate patch, and patch
    # gray 90th percentile low. No sector produced from negative/unknown frame.
    candidates=[]
    if center_disk:
        y,x=np.ogrid[:400,:640]
        for name,(cx,cy) in SECTORS.items():
            patch=(x-cx)**2+(y-cy)**2<=18**2
            vals={k:float(100*m[patch].mean()) for k,m in masks.items()};p90=float(np.percentile(gray[patch],90))
            if max(vals.values())>2 or p90>45:continue
            candidates.append(Sector(name,(cx*4,cy*4),vals['warm_brilliant_disk'],vals['magenta_disk_candidate'],vals['red_glow_candidate'],vals['neutral_bright_field'],p90))
    sector=min(candidates,key=lambda s:(s.gray_p90,s.red_glow_percent+s.magenta_percent+s.warm_disk_percent)) if candidates else None
    return Diagnostic(state,center_disk,center_glow,tuple(components),sector)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('image',help='explicit saved game screenshot');a=p.parse_args(argv);im=cv2.imread(a.image);print(json.dumps(asdict(diagnose(im))))
if __name__=='__main__':main()
