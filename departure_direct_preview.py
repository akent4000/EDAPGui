"""Experimental read-only Hennepin Type6 direct OCR preview.
No capture, game input, LaunchProof or dispatch. A valid recognition is NOT
freshness or authorization; caller must separately prove timing and state.
"""
import argparse,json,math,time
from pathlib import Path
import cv2,numpy as np
from departure_fixture_recognition import (AUTO,SERVICES,DISEMBARK,HENNEPIN_LINE1,HENNEPIN_LINE2,HENNEPIN_STATION,LABEL,frame_digest)
from nav_fixture_recognition import rect,ratio
from docking_validation_lab import normalized
ACTION_ROI=AUTO  # full row text extent, avoids truncating any prefix/suffix

def inspect(img,model,target):
    start=time.monotonic();out={'verified':False,'target':target,'action':None,'preview_only':True,'authorization':False}
    if target!=HENNEPIN_STATION or not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3) or img.dtype!=np.uint8:return dict(out,reason='uncalibrated_profile')
    ratios={k:ratio(img,r) for k,r in [('auto',AUTO),('services',SERVICES),('disembark',DISEMBARK)]};out['highlight_ratios']=ratios
    if ratios['auto']<=.85 or max(ratios['services'],ratios['disembark'])>=.15:return dict(out,reason='autolaunch_selection_not_unique')
    parts=[rect(img,r) for r in (ACTION_ROI,HENNEPIN_LINE1,HENNEPIN_LINE2)]
    result=model.predict(parts,batch_size=3)
    if not isinstance(result,list) or len(result)!=3:return dict(out,reason='invalid_direct_result')
    values=[]
    for r in result:
        t=r.get('rec_text');s=r.get('rec_score')
        if not isinstance(t,str) or not isinstance(s,(int,float,np.floating)) or not math.isfinite(s) or not 0<=s<=1:return dict(out,reason='invalid_direct_result')
        values.append({'text':t,'confidence':float(s)})
    out.update(ocr=values,frame_id=frame_digest(img),seconds=time.monotonic()-start)
    if any(v['confidence']<.90 or normalized(v['text'])!=normalized(exact) for v,exact in zip(values,(LABEL,'Hennepin','Terminal'))):return dict(out,reason='exact_action_or_station_words_unverified')
    return dict(out,verified=True,action='native_auto_launch',ocr_within_half_second=out['seconds']<=.5)

def model_factory(mkldnn=False):
    from paddleocr import TextRecognition
    return TextRecognition(model_name='cyrillic_PP-OCRv5_mobile_rec',enable_mkldnn=mkldnn)

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('frames',nargs='+',type=Path);p.add_argument('--repeat',type=int,default=1);p.add_argument('--mkldnn',action='store_true');a=p.parse_args(argv)
    if not 1<=a.repeat<=10:p.error('repeat out of bounds')
    model=model_factory(a.mkldnn)
    for i in range(a.repeat):
        for f in a.frames:print(json.dumps({'file':str(f),'iteration':i,**inspect(cv2.imread(str(f)),model,HENNEPIN_STATION)},ensure_ascii=True),flush=True)
    return 0
if __name__=='__main__':raise SystemExit(main())
