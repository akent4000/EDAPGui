"""Read-only final Contacts range check, calibrated Type9/Russian/2560x1600
Havilland selected fixture only. No live authorization or extrapolation.
"""
import cv2,numpy as np
from type9_witt_normal_preview import _read
from contacts_fixture_recognition import TAB,TAB_LABEL,ROW,ROW_FILL,HEADER,BUTTON,BUTTON_FILL,CONTACTS,REQUEST,exact
from nav_fixture_recognition import ratio,yellow
from normal_hud_recognition import quantity_km

STATION="Havilland's Inheritance"
NAME_QUAD=np.float32([[2035,801],[2380,853],[2370,892],[2030,839]])
NAME_DST=np.float32([[0,0],[650,0],[650,65],[0,65]])
DIST_ROI=(2428,906,2532,955)
def crop(img,r):
    l,t,b,d=r
    return img[t:d,l:b]
def inspect(img,model,target):
    out={"verified":False,"preview_only":True,"range_km":None}
    if target!=STATION or not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3) or img.dtype!=np.uint8:
        return dict(out,reason="uncalibrated_contacts_profile")
    tab,row,button=(ratio(img,r) for r in (TAB,ROW_FILL,BUTTON_FILL))
    competing=float(yellow(img[500:1120,720:1100]).mean(axis=1).max())
    if not(tab>.8 and row<.2 and button>.8 and competing<.2):
        return dict(out,reason="request_selection_unverified")
    n=cv2.warpPerspective(img,cv2.getPerspectiveTransform(NAME_QUAD,NAME_DST),(650,65))
    d=crop(img,DIST_ROI);h,w=d.shape[:2]
    d=cv2.warpAffine(d,cv2.getRotationMatrix2D((w/2,h/2),10,1),(w,h))
    d=cv2.resize(d,None,fx=2,fy=2,interpolation=cv2.INTER_CUBIC)
    vals=_read(model,[crop(img,r) for r in (TAB_LABEL,ROW,HEADER,BUTTON)]+[n,d])
    if vals is None:return dict(out,reason="recognition_invalid")
    a,b,c,e,name,dist=vals
    out["evidence"]={k:v.__dict__ for k,v in zip(("tab","row","header","action","hud_target","hud_distance"),vals)}
    if not (exact(a,CONTACTS) and exact(b,target,True) and exact(c,target) and exact(e,REQUEST) and exact(name,target)):
        return dict(out,reason="exact_contact_or_hud_target_unverified")
    km=quantity_km(dist)
    if km is None or not 0<km<=7.5:return dict(out,reason="range_unverified_or_outside")
    return dict(out,verified=True,range_km=km)
