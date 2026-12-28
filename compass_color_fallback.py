"""Conservative offline turquoise compass-marker detector for Elite Dangerous HUD.
Requires a fresh, complete, high-confidence YOLO ring box. No game capture/input.
Color confidence is a heuristic quality score, not a calibrated probability.
"""
from dataclasses import dataclass
from math import hypot,isfinite
import cv2
import numpy as np

@dataclass(frozen=True)
class ColorMarker:
    bbox: tuple  # xyxy, crop-local pixels, right/bottom exclusive
    class_name: str
    confidence: float


def detect_compass_marker(image,ring_bbox,ring_confidence,*,allow_clipped=False):
    """Return unique verified-shape marker or None.

    `allow_clipped=True` is for measurement only; clipped ring geometry is not
    reliable enough to authorize a game correction. Default rejects it.
    Caller must independently check the live HUD/context and ring provenance.
    """
    if not isinstance(image,np.ndarray) or image.ndim!=3 or image.shape[2]!=3 or image.dtype!=np.uint8:return None
    if not isinstance(ring_confidence,(int,float,np.number)) or not isfinite(ring_confidence) or ring_confidence<.65:return None
    try:l,t,r,b=map(float,ring_bbox)
    except (TypeError,ValueError):return None
    h,w=image.shape[:2];rw=r-l;rh=b-t
    if not all(isfinite(x) for x in (l,t,r,b)) or rw<35 or rh<35 or not(0<=l<r<=w and 0<=t<b<=h):return None
    if not allow_clipped and (l<1 or t<1 or r>w-1 or b>h-1):return None
    if not .78<=rw/rh<=1.25:return None
    diameter=max(rw,rh);cx=(l+r)/2;cy=(t+b)/2
    # Include rim marker but avoid other cyan objects far beyond the ring.
    pad=max(3,int(diameter*.12));x0=max(0,int(l)-pad);y0=max(0,int(t)-pad);x1=min(w,int(r)+pad+1);y1=min(h,int(b)+pad+1)
    crop=image[y0:y1,x0:x1]
    hsv=cv2.cvtColor(crop,cv2.COLOR_BGR2HSV)
    mask=cv2.inRange(hsv,(70,25,90),(110,255,255))
    k=max(3,min(5,2*int(round(diameter/90))+1))
    closed=cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((k,k),np.uint8))
    n,_,stats,_=cv2.connectedComponentsWithStats(closed,8)
    plausible=[]
    for i in range(1,n):
        x,y,bw,bh,area=(int(v) for v in stats[i]);mx=x0+x+(bw-1)/2;my=y0+y+(bh-1)/2
        radial=hypot((mx-cx)/(rw/2),(my-cy)/(rh/2))
        if radial>1.06 or not (max(5,diameter*.075)<=bw<=diameter*.19 and max(5,diameter*.075)<=bh<=diameter*.19):continue
        if not .68<=bw/bh<=1.47 or area<max(10,diameter*diameter*.0015):continue
        # A cropped component is not a complete recognizable shape.
        if x==0 or y==0 or x+bw>=crop.shape[1] or y+bh>=crop.shape[0]:continue
        raw=mask[y:y+bh,x:x+bw]>0
        roi=crop[y:y+bh,x:x+bw].astype(np.int16)
        yy,xx=np.ogrid[:bh,:bw]
        nx=(xx-(bw-1)/2)/(bw/2);ny=(yy-(bh-1)/2)/(bh/2)
        radius=np.sqrt(nx*nx+ny*ny)
        center=radius<=.4;ann=(radius>=.55)&(radius<=.97);corners=radius>=1.15
        if not center.any() or not ann.any():continue
        inner=float(raw[center].mean());outer=float(raw[ann].mean());fill=float(raw.mean())
        cyan=np.minimum(roi[:,:,0],roi[:,:,1])-roi[:,:,2]
        ci=float(np.median(cyan[center]));ca=float(np.median(cyan[ann]))
        sector=[]
        for a,b_ in ((nx>=0,ny>=0),(nx<0,ny>=0),(nx<0,ny<0),(nx>=0,ny<0)):
            part=ann&a&b_;sector.append(float(raw[part].mean()) if part.any() else 0.)
        corners_fill=float(raw[corners].mean()) if corners.any() else 0.
        # Reject large angular lamps/text and implausible silhouettes; an
        # unknown shape still counts as a competing plausible cyan candidate.
        if fill<.20 or outer<.30:continue
        classification=None;quality=0.
        if inner>=.82 and ci>=18 and .55<=fill<=.93 and outer>=.68 and min(sector)>=.45 and corners_fill<=.55:
            classification='navpoint';quality=.78+.10*min(inner,outer)
        elif inner<=.16 and ci<=-10 and ca>=5 and .25<=fill<=.68 and outer>=.52 and sum(v>=.35 for v in sector)>=3 and corners_fill<=.50:
            classification='navpoint-behind';quality=.72+.12*outer
        plausible.append((classification,quality,(x0+x,y0+y,x0+x+bw,y0+y+bh)))
    # Never choose the "best" among multiple plausible cyan blobs, including
    # ambiguous/unclassified competitors. A missing result is safe to hold.
    if len(plausible)!=1:return None
    kind,q,box=plausible[0]
    if kind is None:return None
    return ColorMarker(box,kind,round(min(float(ring_confidence),q),3))
