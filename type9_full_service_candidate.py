"""Isolated Type-9 current-layout FullProof reviewer candidate.

One real dock visit only; not wired into execution. Caller separately verifies
fresh exact ship/layout fingerprint, dock visit, journal/window/status and age.
No input, capture, or service dispatch. Existing Type9 payable recognizer is
unchanged and is used whenever no explicit selected-white branch qualifies.
"""
import re
import cv2,numpy as np
from nav_fixture_recognition import read,ratio,Text
from docking_validation_lab import normalized
import station_service_recognition as existing
from station_service_runtime import FullProof,frame_digest

# The recorded operator-specific profile is intentionally not shipped.
# A caller must supply a separately reviewed local calibration and an
# independently resolved current profile; no default profile is trusted.
def profile_matches(profile, calibrated_profile):
    return (type(profile) is str and type(calibrated_profile) is str
            and re.fullmatch(r"[a-f0-9]{64}", profile) is not None
            and profile == calibrated_profile)
HULL=(1690,1360,1770,1412)
ACTIONS=('refuel','repair','restock')
FULL_LABELS={**existing.FULL_LABELS,'repair':existing.FULL_REPAIR_LABEL}

def crop(img,r):
    l,t,x,b=r;return img[t:b,l:x]

def white_ratio(img,r):
    h,s,v=cv2.split(cv2.cvtColor(crop(img,r),cv2.COLOR_BGR2HSV));return float(np.mean((s<80)&(v>80)))

def dark_icon_visible(img,tile):
    """Positive central dark icon silhouette in a selected light-filled control.

    Only broad component geometry calibrated on this visit, not template identity.
    Tile index plus exact full tooltip identify the service. Refuse blank white.
    """
    gray=cv2.cvtColor(crop(img,existing.TILES[tile]),cv2.COLOR_BGR2GRAY);m=(gray<70).astype(np.uint8)
    m[:4]=0;m[-4:]=0;m[:,:15]=0;m[:,-15:]=0
    _,_,stats,_=cv2.connectedComponentsWithStats(m,8);parts=[tuple(map(int,s)) for s in stats[1:] if s[4]>=10]
    if not 1<=len(parts)<=4:return False
    l=min(x[0] for x in parts);t=min(x[1] for x in parts);r=max(x[0]+x[2] for x in parts);b=max(x[1]+x[3] for x in parts);a=sum(x[4] for x in parts)
    return bool(120<=a<=330 and 10<=r-l<=40 and 18<=b-t<=36 and 35<=(l+r)/2<=65 and 15<=(t+b)/2<=32)

def tooltip_visible(img,action):
    """Independent white glyph structure in the label band; no text decoding."""
    h,s,v=cv2.split(cv2.cvtColor(crop(img,existing.TOOLTIP),cv2.COLOR_BGR2HSV));m=((s<80)&(v>120)).astype(np.uint8)
    m[:12]=0;m[44:]=0
    _,_,stats,_=cv2.connectedComponentsWithStats(m,8);parts=[tuple(map(int,x)) for x in stats[1:] if x[4]>=10]
    if not 5<=len(parts)<=30 or max(x[4] for x in parts)>350:return False
    lo=min(x[0] for x in parts);hi=max(x[0]+x[2] for x in parts);span=hi-lo;area=int(m.sum())
    minimum={'refuel':(170,750),'repair':(260,1100),'restock':(90,450)}[action]
    return bool(minimum[0]<=span<=350 and minimum[1]<=area<=2500)

def identify(img,ocr,*,profile,calibrated_profile):
    out={'verified':False,'full_verified':False,'action':None,'cost':None,'highlight':None,'quote_candidate':None}
    if not profile_matches(profile,calibrated_profile) or not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3) or img.dtype!=np.uint8:return dict(out,reason='exact_current_profile_required')
    orange=[ratio(img,r) for r in existing.TILES];white=[white_ratio(img,r) for r in existing.TILES]
    out.update(highlight_ratios=orange,disabled_ratios=white,frame_sha256=frame_digest(img),layout="selected_full_type9_candidate")
    selected=[i for i in range(4) if white[i]>=.80]
    if not selected:
        # Preserve positive-payable behavior rather than infer full from absent fill.
        old=existing.identify(img,ocr);return dict(out,**old)
    if len(selected)!=1:return dict(out,reason='ambiguous_selected_white')
    i=selected[0];out['highlight']=i
    if i>=3 or orange[i]>=.20 or any(max(orange[j],white[j])>=.25 for j in range(4) if j!=i):return dict(out,reason='competing_or_unsupported_selected_tile')
    action=ACTIONS[i]
    if not dark_icon_visible(img,i) or not tooltip_visible(img,action):return dict(out,reason='selected_icon_or_tooltip_structure_unverified')
    # Fixed 2x interpolation of the positively visible tooltip. Raw refuel OCR
    # merged two words, so it was not exact; we never remove or invent a space.
    txt=read(ocr,cv2.resize(crop(img,existing.TOOLTIP),None,fx=2,fy=2,interpolation=cv2.INTER_CUBIC));q=existing.parse_quote(txt)
    out.update(ocr=txt.__dict__,quote_candidate=None if q is None else q.__dict__)
    if q is not None:return dict(out,reason='conflicting_numeric_quote_no_full')
    if normalized(txt.text)!=normalized(FULL_LABELS[action]) or txt.confidence<.85:return dict(out,reason='exact_full_label_unverified')
    hull=None
    if action=='repair':
        # Visible independent numeric hull read, not a balance/fuel inference.
        if ratio(img,HULL)<.05:return dict(out,reason='hull_numeral_not_visible')
        h=read(ocr,crop(img,HULL));out['hull_ocr']=h.__dict__
        if h.text.strip()=='100%' and h.confidence>=.85:hull=100
    if not existing.already_full(action,txt,disabled_visual_verified=True,hull_pct=hull):return dict(out,reason='full_contract_unverified')
    return dict(out,action=action,cost=0,full_verified=True,hull_pct=hull)

class Type9FullProofCandidate:
    """One-shot review bridge only, explicitly scoped to current profile."""
    def __init__(self,*,profile,calibrated_profile):
        if not profile_matches(profile,calibrated_profile):raise ValueError('exact reviewed Type9 profile required')
        self.profile=profile;self.calibrated_profile=calibrated_profile;self.last=None

    def __call__(self,img,ocr):
        self.last=None;rec=identify(img,ocr,profile=self.profile,calibrated_profile=self.calibrated_profile);self.last=rec;return rec

    def full_detector(self,img,action):
        rec=self.last;self.last=None
        if not rec or rec.get('full_verified') is not True or rec.get('action')!=action or not isinstance(img,np.ndarray) or rec.get('frame_sha256')!=frame_digest(img):return None
        return FullProof(action,rec['highlight'],Text(**rec['ocr']),rec['frame_sha256'],True,True,rec.get('hull_pct'))
