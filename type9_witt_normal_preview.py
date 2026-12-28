"""Read-only initial offset target Type9 Witt Town normal HUD preview.
Exact separately calibrated target/left labels and distances; speed and shield
are independent fields. No live capture, input or gate authorization.
"""
import argparse,json,hashlib,math,time
from pathlib import Path
import cv2,numpy as np
from normal_hud_recognition import combine,context_ok,crop,MIN_SCORE
from nav_fixture_recognition import Text,yellow
from docking_validation_lab import normalized
TARGET='Witt Town'
SYSTEM='Pegasi Sector ID-G a12-3'
ADDRESS=58129697753944
BODY=22
MARKET=4316768771
MARKER=(939,355,1070,403)
MARKER_DIST=(966,406,1036,435)
NEAR_MARKER=(1222,725,1345,764)
NEAR_MARKER_DIST=(1247,768,1317,794)
LEFT=(185,1170,350,1219)
LEFT_DIST=(528,1184,600,1215)
SPEED=(1500,1196,1565,1223)
SHIELD=(1806,1287,1865,1320)
HULL=(1678,1358,1761,1416)

def _read(model,parts):
    r=model.predict(parts,batch_size=len(parts))
    if not isinstance(r,list) or len(r)!=len(parts):return None
    out=[]
    for x in r:
        t=x.get('rec_text');s=x.get('rec_score')
        if not isinstance(t,str) or not isinstance(s,(int,float,np.floating)) or not math.isfinite(s) or not 0<=s<=1:return None
        out.append(Text(t,float(s)))
    return out

def pct(v):
    import re
    m=re.fullmatch(r'(100|[0-9]{1,2})%',v.text.strip())
    return int(m.group(1)) if m and v.confidence>=MIN_SCORE else None

def inspect(img,model,target=TARGET,context=None,now=None,*,profile='initial'):
    out={'verified':False,'target':target,'preview_only':True,'authorization':False,'docking_distance_evidence':False}
    if profile not in ('initial','near') or target!=TARGET or not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3) or img.dtype!=np.uint8:return dict(out,reason='uncalibrated_profile')
    marker,marker_dist=(NEAR_MARKER,NEAR_MARKER_DIST) if profile=='near' else (MARKER,MARKER_DIST)
    vals=_read(model,[crop(img,r) for r in (marker,LEFT,marker_dist,LEFT_DIST,SPEED,SHIELD,HULL)])
    if vals is None:return dict(out,reason='direct_recognition_invalid')
    center,left,d1,d2,speed,shield,hull=vals
    valid=bool(context is not None and now is not None and context.station==target and context.system==SYSTEM and context.address==ADDRESS and context.market_id==MARKET and context.exit.get('BodyID')==BODY and context.ship.get('type')=='type9' and context_ok(context,now))
    out.update(combine(target,center,left,d1,d2,speed,valid))
    out.update(frame_id=hashlib.sha256(img.tobytes()).hexdigest(),layout='type9_2560x1600_ru_witt_'+profile,shield_pct=pct(shield),hull_pct=pct(hull),shield_ocr=shield.__dict__,hull_ocr=hull.__dict__)
    # Range and station safety remain separate from any request permission.
    out['docking_distance_evidence']=bool(profile=='near' and out['verified'] and out['distance_km']<=7.5 and out['speed_mps']<=1)
    return out

def model_factory(mkldnn=True):
    from paddleocr import TextRecognition
    return TextRecognition(model_name='cyrillic_PP-OCRv5_mobile_rec',enable_mkldnn=mkldnn)

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('frames',nargs='+',type=Path);p.add_argument('--profile',choices=('initial','near'),required=True);a=p.parse_args(argv);model=model_factory()
    for f in a.frames:
        im=cv2.imread(str(f));t=time.monotonic();r=inspect(im,model,profile=a.profile);print(json.dumps({'file':str(f),'seconds':time.monotonic()-t,**r},ensure_ascii=True),flush=True)
    return 0
if __name__=='__main__':raise SystemExit(main())
