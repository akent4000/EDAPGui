"""Read-only native ADC departure active/handoff recognition for Type-6 HUD.

Positive native active requires unique calibrated cyan triangle AND exact
Russian OCR label in its dynamic narrow crop. No completion inferred from
missing label. Handoff and clearance require independent external positive
forward-space/settled evidence and raw status; neither sends input.
"""
from dataclasses import dataclass
import re,math,base64
import cv2,numpy as np
from departure_fixture_recognition import frame_digest
from departure_task_runtime import Baseline,View,DepartureProof
from docking_validation_lab import normalized
from nav_fixture_recognition import read,Text
from EDAP_data import FlagsInMainShip,FlagsDocked,FlagsLandingGearDown,FlagsFsdMassLocked,FlagsSupercruise,FlagsFsdCharging,FlagsFsdJump,FlagsIsInDanger,FlagsOverHeating

ACTIVE_LABELS={'\u0418\u0434\u0435\u0442 \u0430\u0432\u0442\u043e\u0437\u0430\u043f\u0443\u0441\u043a':'autolaunch',
    '\u041e\u0436\u0438\u0434\u0430\u043d\u0438\u0435 \u0432 \u043e\u0447\u0435\u0440\u0435\u0434\u0438':'queue'}
CENTER=(1050,390,1500,750)
SPEED=(1498,1205,1548,1238)
# Exact visually verified Type-6 zero digit mask from 6e9015ce final frame.
# Only the 50x33 binary glyph, not a screenshot or fuzzy template.
ZERO_BITS='AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABwAAAAAAA/AAAAAAAfwAAAAAAHGAAAAAABwwAAAAAA4MAAAAAAODAAAAAADg4AAAAAA4OAAAAAAODgAAAAABg4AAAAAAYOAAAAAAGDgAAAAABg4AAAAAAMMAAAAAADHAAAAAAAfwAAAAAAD4AAAAAAAMAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
ZERO_MASK=np.unpackbits(np.frombuffer(base64.b64decode(ZERO_BITS),np.uint8),count=50*33).reshape(33,50).astype(np.uint8)
EIGHT_BITS='AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAD4AAAAAAB/AAAAAAAc4AAAAAAGGAAAAAABhwAAAAAAMMAAAAAADnAAAAAAB/wAAAAAA/4AAAAAAOcAAAAAADDgAAAAAAwYAAAAAAOGAAAAAABhwAAAAAAccAAAAAAD/AAAAAAAfgAAAAAADwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
EIGHT_MASK=np.unpackbits(np.frombuffer(base64.b64decode(EIGHT_BITS),np.uint8),count=50*33).reshape(33,50).astype(np.uint8)
KERNEL=np.ones((3,3),np.uint8)

def _exact_glyph(mask,ref,limit,holes,width):
    if mask.shape!=ref.shape:return False
    m=mask.astype(np.uint8)
    if int((m^ref).sum())>limit or int((m&~cv2.dilate(ref,KERNEL)).sum()) or int((ref&~cv2.dilate(m,KERNEL)).sum()):return False
    if int((cv2.erode(ref,KERNEL)&~m).sum()) or int((cv2.erode(m,KERNEL)&~ref).sum()):return False
    contours,hier=cv2.findContours(m,cv2.RETR_CCOMP,cv2.CHAIN_APPROX_SIMPLE)
    return len(contours)==holes+1 and hier is not None and sum(x[3]>=0 for x in hier[0])==holes and max(cv2.boundingRect(c)[2] for c in contours)==width

def _exact_zero(mask):return _exact_glyph(mask,ZERO_MASK,8,1,11)

def _image(img):return isinstance(img,np.ndarray) and img.shape==(1600,2560,3) and img.dtype==np.uint8

def active_icons(img):
    if not _image(img):return ()
    x,y,X,Y=CENTER;h=cv2.cvtColor(img[y:Y,x:X],cv2.COLOR_BGR2HSV)
    mask=((h[:,:,0]>=78)&(h[:,:,0]<=108)&(h[:,:,1]>=120)&(h[:,:,2]>=100)).astype(np.uint8)
    mask=cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((3,3),np.uint8))
    _,lab,stats,_=cv2.connectedComponentsWithStats(mask,8);out=[]
    for i,(l,t,w,h,area) in enumerate(stats[1:],1):
        l,t,w,h,area=map(int,(l,t,w,h,area))
        if not (42<=w<=62 and 34<=h<=52 and 1.05<=w/h<=1.4 and .32<=area/(w*h)<=.48):continue
        if l==0 or t==0 or l+w==X-x or t+h==Y-y:continue
        q=(lab[t:t+h,l:l+w]==i).astype(np.uint8)
        hull=cv2.convexHull(cv2.findNonZero(q));poly=cv2.approxPolyDP(hull,cv2.arcLength(hull,True)*.06,True).reshape(-1,2)
        if len(poly)!=3:continue
        apex=min(poly,key=lambda pt:pt[1]);base=[pt for pt in poly if pt[1]>.6*h]
        if len(base)!=2 or not .30*w<=apex[0]<=.70*w or apex[1]>.12*h or min(p[0] for p in base)>.10*w or max(p[0] for p in base)<.9*w:continue
        top=int(q[:max(5,h//4)].any(axis=0).sum());bottom=int(q[-max(5,h//4):].any(axis=0).sum())
        if not .2*w<=top<=.42*w or bottom<.9*w:continue
        out.append((l+x,t+y,w,h))
    return tuple(out)

def _active_label(text):
    if not isinstance(text,Text) or text.confidence<.85:return None
    s=normalized(text.text)
    return next((v for k,v in ACTIVE_LABELS.items() if normalized(k)==s),None)

def inspect_active(img,ocr):
    out={'verified':False,'mode':'unknown','icons':active_icons(img)}
    if not _image(img):out['reason']='uncalibrated_layout';return out
    if len(out['icons'])!=1:out['reason']='native_icon_missing_or_ambiguous';return out
    l,t,w,h=out['icons'][0];center=l+w//2
    region=(center-130,t+int(.43*h),center+130,t+h+12)
    x,y,X,Y=region;crop=img[y:Y,x:X];out['label_rect']=region
    # Raw crop first, then contrast-preserving white-glyph extraction if needed.
    # Both require exact text and high confidence, not fuzzy similarity.
    raw=cv2.resize(crop,None,fx=2,fy=2,interpolation=cv2.INTER_CUBIC)
    reading=read(ocr,raw);mode=_active_label(reading)
    out['ocr']=reading.__dict__
    if mode is None:
        hsv=cv2.cvtColor(crop,cv2.COLOR_BGR2HSV)
        white=((hsv[:,:,1]<=90)&(hsv[:,:,2]>=135)).astype(np.uint8)*255
        processed=cv2.cvtColor(255-white,cv2.COLOR_GRAY2BGR)
        processed=cv2.resize(processed,None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC)
        masked=read(ocr,processed);out['masked_ocr']=masked.__dict__;mode=_active_label(masked)
    if mode is None:out['reason']='native_label_not_exact';return out
    out.update(verified=True,mode=mode,frame_id=frame_digest(img))
    return out

def active_proof(img,ocr,v,b):
    if not isinstance(v,View) or not isinstance(b,Baseline) or b.target.ship_type!='type6' or v.current!=b.target.current or v.ship_id!=b.ship_id or v.game_hwnd!=v.foreground_hwnd:return None
    result=inspect_active(img,ocr)
    if not result['verified'] or result['frame_id']!=v.frame_id:return None
    return DepartureProof(v.frame_id,v.captured_at,'active',True,'exact cyan ADC triangle + OCR '+result['mode'])

def inspect_speed(img,ocr):
    """Fixed Type-6 normal-space speed digits, exact integer only. OCR is
    independent evidence; no velocity inferred from throttle bar or optical flow."""
    if not _image(img):return {'verified':False,'speed':None,'reason':'uncalibrated_layout'}
    x,y,X,Y=SPEED;crop=img[y:Y,x:X]
    # Remove surrounding non-orange geometry; crop excludes the underline.
    hsv=cv2.cvtColor(crop,cv2.COLOR_BGR2HSV)
    mask=(hsv[:,:,0]>=5)&(hsv[:,:,0]<=40)&(hsv[:,:,1]>=150)&(hsv[:,:,2]>=130)
    if _exact_zero(mask):
        return {'verified':True,'speed':0,'source':'exact calibrated zero glyph + single hole + edge containment','frame_id':frame_digest(img)}
    if _exact_glyph(mask,EIGHT_MASK,10,2,10):
        return {'verified':True,'speed':8,'source':'exact calibrated eight glyph + two holes + edge containment','frame_id':frame_digest(img)}
    compact=(255-mask.astype(np.uint8)*255)
    raw=cv2.resize(cv2.cvtColor(compact,cv2.COLOR_GRAY2BGR),None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC)
    if ocr is None:return {'verified':False,'speed':None,'reason':'not_exact_zero'}
    text=read(ocr,raw);s=text.text.strip()
    if text.confidence<.9 or re.fullmatch(r'[0-9]{1,3}',s) is None or s in ('0','8'):return {'verified':False,'speed':None,'ocr':text.__dict__}
    return {'verified':True,'speed':int(s),'ocr':text.__dict__,'frame_id':frame_digest(img)}

@dataclass(frozen=True)
class IndependentClearance:
    frame_id:str
    captured_at:float
    outside_station:bool
    forward_clear:bool
    source:str
    verified:bool
    native_control_released:bool=False

def handoff_or_clear_proof(img,ocr,v,b,clearance,*,active_seen,exact_undocked):
    """Positive external independently verified view + exact zero speed.
    Missing native label is only an additional negative condition. Raw
    masslock true yields HANDOFF (not clear); raw masslock false yields CLEAR.
    Caller must independently establish active_seen and exact journal Undocked.
    """
    if not isinstance(v,View) or not isinstance(b,Baseline) or b.target.ship_type!='type6' or v.current!=b.target.current or v.ship_id!=b.ship_id or v.game_hwnd!=v.foreground_hwnd or active_seen is not True or exact_undocked is not True or not _image(img):return None
    if not isinstance(clearance,IndependentClearance) or clearance.frame_id!=v.frame_id or clearance.captured_at!=v.captured_at or clearance.outside_station is not True or clearance.forward_clear is not True or clearance.verified is not True or clearance.native_control_released is not True or not clearance.source:return None
    if frame_digest(img)!=v.frame_id or active_icons(img):return None
    s=v.status;flags=s.get('Flags');f2=s.get('Flags2')
    if type(flags) is not int or type(f2) is not int or not flags&FlagsInMainShip or flags&(FlagsDocked|FlagsLandingGearDown|FlagsSupercruise|FlagsFsdCharging|FlagsFsdJump|FlagsIsInDanger|FlagsOverHeating) or s.get('GuiFocus')!=0:return None
    speed=inspect_speed(img,ocr)
    if not speed['verified'] or not 0<=speed['speed']<=10:return None
    locked=bool(flags&FlagsFsdMassLocked)
    if not locked and speed['speed']!=0:return None
    return DepartureProof(v.frame_id,v.captured_at,'handoff' if locked else 'clear',True,
        'independent outside/forward-clear/released '+clearance.source+' + verified HUD speed '+str(speed['speed'])+' + native icon absent + raw masslock '+str(locked),
        station_clear=not locked,settled=speed['speed']==0)
