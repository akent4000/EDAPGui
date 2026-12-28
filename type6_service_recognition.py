"""Read-only quick-service Type6 Russian 2560x1600 HUD evidence.
Actual Hennepin frames establish distinct selected orange payable tile vs
selected white full tile. No click, menu navigation or purchase.
"""
import argparse,json,hashlib
from pathlib import Path
import cv2,numpy as np
from nav_fixture_recognition import read,ratio,Text,standalone_ocr
from station_service_recognition import parse_quote,VERIFIED_LABELS,FULL_LABELS,FULL_REPAIR_LABEL,already_full
from docking_validation_lab import normalized
from station_service_runtime import FullProof,frame_digest

TOOLTIP=(1100,1090,1460,1128)
TILES=((1085,1137,1170,1180),(1190,1137,1275,1180),(1295,1137,1380,1180),(1400,1137,1485,1180))
HULL=(1690,1360,1770,1412)

def crop(img,r):
    l,t,x,b=r;return img[t:b,l:x]

def white_ratio(img,r):
    hsv=cv2.cvtColor(crop(img,r),cv2.COLOR_BGR2HSV)
    return float(np.mean((hsv[:,:,1]<80)&(hsv[:,:,2]>80)))

def identify(img,ocr):
    out={'verified':False,'action':None,'cost':None,'highlight':None,'quote_candidate':None,'full_verified':False}
    if not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3) or img.dtype!=np.uint8:return dict(out,reason='uncalibrated_layout')
    txt=read(ocr,crop(img,TOOLTIP));q=parse_quote(txt)
    orange=[ratio(img,r) for r in TILES];white=[white_ratio(img,r) for r in TILES]
    out.update(ocr=txt.__dict__,highlight_ratios=orange,disabled_ratios=white,quote_candidate=None if q is None else q.__dict__,frame_sha256=frame_digest(img),layout='type6_2560x1600_ru_service')
    pos=[i for i in range(4) if orange[i]>.70 or white[i]>.70]
    if len(pos)!=1:return dict(out,reason='ambiguous_or_no_tile_selection')
    i=pos[0];out['highlight']=i
    if i>=3 or any(max(orange[j],white[j])>=.25 for j in range(4) if j!=i):return dict(out,reason='unsupported_or_competing_tile')
    action=('refuel','repair','restock')[i];label,_=VERIFIED_LABELS[action]
    if orange[i]>.70 and white[i]<.20:
        if q is not None and q.cost>0 and q.label==normalized(label):return dict(out,verified=True,action=action,cost=q.cost)
        return dict(out,reason='exact_positive_quote_unverified')
    if white[i]>.70 and orange[i]<.20 and q is None:
        # Only the actual exact full tooltip; for repair only actual hull=100%.
        expected=FULL_REPAIR_LABEL if action=='repair' else FULL_LABELS[action]
        if normalized(txt.text)!=normalized(expected) or txt.confidence<.85:return dict(out,reason='exact_full_label_unverified')
        hull=None
        if action=='repair':
            v=read(ocr,crop(img,HULL));out['hull_ocr']=v.__dict__
            if v.text.strip()=='100%' and v.confidence>=.85:hull=100
        if already_full(action,txt,disabled_visual_verified=True,hull_pct=hull):return dict(out,action=action,cost=0,full_verified=True,hull_pct=hull)
    return dict(out,reason='service_state_unverified')

class Type6ServiceRecognizer:
    """Use as both ServiceRuntime recognizer and full_detector. Cached result
    is per fresh image read; one-shot full proof requires identical pixels.
    Runtime independently requires exact station, status, time and cursor.
    """
    def __init__(self):self.last=None
    def __call__(self,img,ocr):
        self.last=None;rec=identify(img,ocr);self.last=rec;return rec
    def full_detector(self,img,action):
        rec=self.last;self.last=None
        if not rec or rec.get('full_verified') is not True or rec.get('action')!=action or rec.get('frame_sha256')!=frame_digest(img):return None
        return FullProof(action,rec['highlight'],Text(**rec['ocr']),rec['frame_sha256'],True,True,rec.get('hull_pct'))

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('frames',nargs='+',type=Path);a=p.parse_args(argv);ocr=standalone_ocr()
    for f in a.frames:print(json.dumps({'file':str(f),**identify(cv2.imread(str(f)),ocr)},ensure_ascii=True),flush=True)
    return 0
if __name__=='__main__':raise SystemExit(main())
