"""Exact calibrated buy-dialog total-row visual diagnostic for Elite Dangerous.

No OCR substitution, quantity read, transaction or navigation permission. The
caller owns independent current profile/dialog/selection/freshness evidence.
Only a manually reviewed, externally supplied exact raster digest is accepted.
"""
from dataclasses import dataclass
import hashlib,re
import cv2,numpy as np

HEX=re.compile(r'^[0-9a-f]{64}$')
LABEL='0 КР.' # visually reviewed Cyrillic display, not an OCR string repair

@dataclass(frozen=True)
class ZeroTotalCalibration:
    profile_id:str
    native_shape:tuple
    roi:tuple
    row_sha256:str
    components:tuple
    holes:tuple
    label:str=LABEL

@dataclass(frozen=True)
class ZeroDisplay:
    displayed_total:int|None
    exact_visual_zero:bool
    reason:str
    diagnostic_only:bool=True
    navigation_permit:bool=False
    submission_permit:bool=False
    action_authorized:bool=False

def row_digest(row):return hashlib.sha256(np.ascontiguousarray(row).tobytes()).hexdigest()

def _mask(row):
    h,s,v=cv2.split(cv2.cvtColor(row,cv2.COLOR_BGR2HSV))
    return ((h>=5)&(h<=35)&(s>=150)&(v>=100)).astype(np.uint8)

def topology(row):
    """All connected orange components, including single pixels; no cleanup."""
    mask=_mask(row);_,labels,stats,_=cv2.connectedComponentsWithStats(mask,8)
    parts=sorted(((i,tuple(map(int,s))) for i,s in enumerate(stats[1:],1)),key=lambda p:p[1][0]);holes=[]
    for i,(l,t,w,h,_) in parts:
        glyph=(labels[t:t+h,l:l+w]==i).astype(np.uint8)
        contours,parents=cv2.findContours(np.pad(glyph,1),cv2.RETR_CCOMP,cv2.CHAIN_APPROX_SIMPLE)
        holes.append(0 if parents is None else sum(int(p[3]>=0) for p in parents[0]))
    return tuple(p[1] for p in parts),tuple(holes)

def valid_calibration(c):
    if not isinstance(c,ZeroTotalCalibration) or c.label!=LABEL or not isinstance(c.profile_id,str) or not HEX.fullmatch(c.profile_id) or not isinstance(c.row_sha256,str) or not HEX.fullmatch(c.row_sha256):return False
    if not isinstance(c.native_shape,tuple) or len(c.native_shape)!=3 or any(type(x) is not int for x in c.native_shape) or c.native_shape[2]!=3:return False
    h,w,_=c.native_shape
    if not isinstance(c.roi,tuple) or len(c.roi)!=4 or any(type(x) is not int for x in c.roi):return False
    l,t,r,b=c.roi
    if not 0<=l<r<=w or not 0<=t<b<=h:return False
    if c.holes!=(1,0,1,0) or not isinstance(c.components,tuple) or len(c.components)!=4:return False
    prev=0
    for i,comp in enumerate(c.components):
        if not isinstance(comp,tuple) or len(comp)!=5 or any(type(x) is not int for x in comp):return False
        x,y,cw,ch,a=comp
        if not (prev<=x<x+cw<=r-l and 0<=y<y+ch<=b-t and 0<a<=cw*ch):return False
        prev=x+cw
    # Distinct large closed zero, K, P, and smaller terminal dot. Exact shape
    # identity is supplied by reviewed raster digest, not by shape guess alone.
    heights=[s[3] for s in c.components];areas=[s[4] for s in c.components]
    return bool(min(heights[:3])>=10 and max(heights[:3])-min(heights[:3])<=3 and heights[3]<min(heights[:3])//2 and areas[3]<min(areas[:3])//3)

def read_displayed_zero(image,calibration,*,profile_id,dialog_context_verified=False,field_role=None):
    """Exact displayed zero only; unknown otherwise. No amount/action token."""
    if not valid_calibration(calibration):return ZeroDisplay(None,False,'invalid_calibration')
    if profile_id!=calibration.profile_id or dialog_context_verified is not True or field_role!='buy_total':return ZeroDisplay(None,False,'exact_profile_and_independent_buy_total_context_required')
    if not isinstance(image,np.ndarray) or image.dtype!=np.uint8 or image.shape!=calibration.native_shape:return ZeroDisplay(None,False,'uncalibrated_native_geometry')
    l,t,r,b=calibration.roi;row=image[t:b,l:r]
    # This template is the complete reviewed total text row including empty
    # background on both sides. A one-pixel difference anywhere refuses, so no
    # hidden leading/trailing/faint extra digit, occlusion or lighting fallback.
    if row_digest(row)!=calibration.row_sha256:return ZeroDisplay(None,False,'exact_complete_row_raster_mismatch')
    parts,holes=topology(row)
    if parts!=calibration.components or holes!=calibration.holes:return ZeroDisplay(None,False,'complete_distinct_zero_currency_glyphs_unverified')
    return ZeroDisplay(0,True,'exact_reviewed_0_KR_dot_display_only')
