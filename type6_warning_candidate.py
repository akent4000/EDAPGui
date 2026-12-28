"""Read-only exact Russian Elite Dangerous Type-6 HUD warning classifier.

Template locates one candidate, independent OCR must read exact full message.
No fuzzy substitution, no inferred missing text, no clear/go/movement output.
UNKNOWN includes absent text, occluded text, glare, unsupported profile and OCR
errors. WARN_CENTER is still a warning, not proof of positional clearance.
"""
from dataclasses import dataclass
from pathlib import Path
import hashlib,math,unicodedata
import cv2,numpy as np
from type6_center_ring_candidate import TYPE6_PROFILE

WARN_OCCLUDED='WARN_OCCLUDED';WARN_CENTER='WARN_CENTER';UNKNOWN='UNKNOWN'
OCC='\u0426\u0435\u043b\u044c \u043d\u0435 \u0432 \u043f\u0440\u044f\u043c\u043e\u0439 \u0432\u0438\u0434\u0438\u043c\u043e\u0441\u0442\u0438, \u043f\u0435\u0440\u0435\u043c\u0435\u0441\u0442\u0438\u0442\u0435\u0441\u044c'
CENTER='\u0426\u0435\u043d\u0442\u0440\u0438\u0440\u043e\u0432\u0430\u0442\u044c\u0441\u044f \u043d\u0430 \u043d\u0430\u0437\u043d\u0430\u0447\u0435\u043d\u043d\u0443\u044e \u0446\u0435\u043b\u044c'
LABELS={WARN_OCCLUDED:OCC,WARN_CENTER:CENTER}
REFERENCE_ROI=(1065,568,1495,605)
SEARCH_ROI=(960,510,1650,730)
REFS={WARN_OCCLUDED:('984975fc62c245188be9160041b88bd2','63a4405871b7db499ac492a6d02153b38eeeac658e9833b0ecb867cbcaebbbc1',(24,370)),WARN_CENTER:('845d7b694b2a4a5e9aeede1e199a1134','99ce7298ca3296819fd1604cec5522c6de82443261ce5ea0544152849c54d516',(19,314))}

@dataclass(frozen=True)
class Warning:
    state:str=UNKNOWN
    verified:bool=False
    template_candidate:str|None=None
    score:float=0.
    margin:float=0.
    text:str=''
    confidence:float=0.
    clearance_proven:bool=False


def _image(im):return isinstance(im,np.ndarray) and im.dtype==np.uint8 and im.shape==(1600,2560,3)

def _crop(im,roi):
    l,t,r,b=roi;return im[t:b,l:r]

def orange_mask(im):
    h,s,v=cv2.split(cv2.cvtColor(im,cv2.COLOR_BGR2HSV));return ((h>=8)&(h<=40)&(s>=110)&(v>=105)).astype(np.uint8)*255

def load_references(root=Path(__file__).resolve().parent):
    out={}
    for key,(stem,digest,shape) in REFS.items():
        data=(Path(root)/'debug-output'/f'hud-diagnostic-{stem}.png').read_bytes()
        if hashlib.sha256(data).hexdigest()!=digest:raise ValueError('warning reference digest mismatch')
        im=cv2.imdecode(np.frombuffer(data,np.uint8),cv2.IMREAD_COLOR)
        if not _image(im):raise ValueError('warning reference shape')
        mask=orange_mask(_crop(im,REFERENCE_ROI));pts=cv2.findNonZero(mask)
        if pts is None:raise ValueError('missing reference text')
        x,y,w,h=cv2.boundingRect(pts);ref=mask[y:y+h,x:x+w].copy()
        if ref.shape!=shape:raise ValueError('warning reference crop mismatch')
        out[key]=ref
    return out


def literal(text):
    # Only canonical Unicode composition and token whitespace; preserve every
    # letter, comma, word, case and order, no punctuation substitution.
    return ' '.join(unicodedata.normalize('NFC',text).split()) if isinstance(text,str) else ''


def classify(im,reader,refs,*,profile_id):
    """`reader(BGR upscaled crop)` returns text/confidence. No OCR on weak mask."""
    if profile_id!=TYPE6_PROFILE or not _image(im) or set(refs)!=set(REFS):return Warning()
    crop=_crop(im,SEARCH_ROI);mask=orange_mask(crop)
    if np.count_nonzero(mask)<100:return Warning()
    hits=[]
    for k,ref in refs.items():
        if not isinstance(ref,np.ndarray) or ref.dtype!=np.uint8 or ref.shape!=REFS[k][2]:return Warning()
        _,score,_,loc=cv2.minMaxLoc(cv2.matchTemplate(mask,ref,cv2.TM_CCOEFF_NORMED));hits.append((float(score),k,loc,ref.shape))
    hits.sort(reverse=True);score,key,(x,y),(h,w)=hits[0];margin=score-hits[1][0]
    if not math.isfinite(score) or score<.60 or margin<.14:return Warning(score=score,margin=margin)
    pad_x,pad_y=(6,6) if score>=.80 else (18,8)
    l,t,r,b=x-pad_x,y-pad_y,x+w+pad_x,y+h+pad_y
    if not (0<=l<r<=crop.shape[1] and 0<=t<b<=crop.shape[0]):return Warning(template_candidate=key,score=score,margin=margin)
    try:
        reading=reader(cv2.resize(crop[t:b,l:r],None,fx=2,fy=2,interpolation=cv2.INTER_CUBIC));text=reading.text;conf=float(reading.confidence)
    except (ValueError,TypeError,AttributeError,RuntimeError,cv2.error):return Warning(template_candidate=key,score=score,margin=margin)
    if not math.isfinite(conf) or not .75<=conf<=1 or literal(text)!=LABELS[key]:return Warning(template_candidate=key,score=score,margin=margin,text=text,confidence=conf if math.isfinite(conf) else 0.)
    return Warning(state=key,verified=True,template_candidate=key,score=score,margin=margin,text=text,confidence=conf)
