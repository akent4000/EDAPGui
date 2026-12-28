"""Experimental direct crop recognition for calibrated Type6 Hennepin and Havilland HUD.
No capture, input, task authorization or relaxed freshness. Offline benchmark
candidate only until real time end-to-end gate timing is established.
"""
import math,hashlib,time,argparse,json
from pathlib import Path
import cv2,numpy as np
from nav_fixture_recognition import ratio,yellow,Text
from normal_hud_recognition import combine,context_ok,crop
from docking_validation_lab import normalized
from contacts_fixture_recognition import TAB,TAB_LABEL,ROW,ROW_FILL,HEADER,BUTTON,BUTTON_FILL,CONTACTS,REQUEST,CANCEL,exact
NORMAL_ROIS=((1324,766,1519,793),(132,1171,388,1213),(1350,807,1408,828),(477,1188,537,1210),(1519,1213,1536,1236))
CONTACT_ROIS=(TAB_LABEL,ROW,HEADER,BUTTON)
TARGET='Hennepin Terminal'
HAVILLAND="Havilland's Inheritance"
# Type6 Havilland is two central lines; left station label is wider.
HAV_NORMAL_ROIS=((1320,735,1439,767),(1322,765,1442,795),(112,1162,434,1218),(1350,807,1408,828),(477,1188,537,1210),(1519,1213,1536,1236))

def valid(img,target):return isinstance(img,np.ndarray) and img.shape==(1600,2560,3) and img.dtype==np.uint8 and target in (TARGET,HAVILLAND)

def direct(model,parts):
    """One direct text-recognizer call on bounded distinct calibrated crops.
    No fuzzy normalization or substitution. Model returns one result per input.
    """
    if len(parts) not in (4,5,6):return None
    result=model.predict(parts,batch_size=len(parts))
    if not isinstance(result,list) or len(result)!=len(parts):return None
    values=[]
    for r in result:
        t=r.get('rec_text');s=r.get('rec_score')
        if not isinstance(t,str) or not isinstance(s,(int,float,np.floating)) or not math.isfinite(s) or not 0<=s<=1:return None
        values.append(Text(t,float(s)))
    return values

def normal(img,model,target,context=None,now=None):
    if not valid(img,target):return {'verified':False,'reason':'uncalibrated_profile','docking_distance_evidence':False}
    vals=direct(model,[crop(img,r) for r in (HAV_NORMAL_ROIS if target==HAVILLAND else NORMAL_ROIS)])
    if vals is None:return {'verified':False,'reason':'direct_recognition_invalid','docking_distance_evidence':False}
    if target==HAVILLAND:
        first,second,*remaining=vals
        vals=[Text(first.text+' '+second.text,min(first.confidence,second.confidence)),*remaining]
    verified=bool(context is not None and now is not None and normalized(context.station)==normalized(target) and context_ok(context,now))
    r=combine(target,*vals,verified)
    r.update(frame_id=hashlib.sha256(img.tobytes()).hexdigest(),layout='type6_2560x1600_ru_direct_experimental',docking_distance_evidence=bool(r['verified'] and r['distance_km']<=7.5 and r['speed_mps']<=1))
    return r

def contacts(img,model,target):
    out={'classification':'unknown','exact_target':False,'request_evidence':False,'single_frame_request_verified':False}
    if not valid(img,target):return dict(out,reason='uncalibrated_profile')
    tab,row,button=(ratio(img,r) for r in (TAB,ROW_FILL,BUTTON_FILL));out.update(frame_id=hashlib.sha256(img.tobytes()).hexdigest(),layout='type6_2560x1600_ru_direct_experimental')
    if tab<.80:return dict(out,reason='contacts_tab_unverified')
    vals=direct(model,[crop(img,r) for r in CONTACT_ROIS])
    if vals is None:return dict(out,reason='direct_recognition_invalid')
    a,b,c,d=vals
    out['evidence']={'ratios':{'tab':tab,'station_row':row,'button':button},'tab':a.__dict__,'row':b.__dict__,'header':c.__dict__,'action':d.__dict__}
    if not exact(a,CONTACTS) or not exact(b,target,True) or not exact(c,target):return dict(out,reason='exact_tab_row_header_unverified')
    out['exact_target']=True
    if exact(d,CANCEL):return dict(out,classification='cancel_visible')
    if not exact(d,REQUEST):return dict(out,reason='exact_request_label_unverified')
    if row>.80 and button<.20:return dict(out,classification='request_unselected',contact_highlighted=True)
    # The active right-side action is attached to its exact visible right
    # header. Independently exact station row is visible left, and no competing
    # wide highlighted row can be present in the calibrated list area.
    competing=float(yellow(img[500:1120,720:1100]).mean(axis=1).max())
    out['evidence']['max_list_row_fill']=competing
    if row<.20 and button>.80 and competing<.20:
        return dict(out,classification='request_selected',action_selected=True,action_enabled=True,request_evidence=True,single_frame_request_verified=True)
    return dict(out,reason='ambiguous_selection')

def model_factory(mkldnn=False):
    # Opt-in isolated dedicated process. Existing GUI OCR configuration is untouched.
    from paddleocr import TextRecognition
    return TextRecognition(model_name='cyrillic_PP-OCRv5_mobile_rec',enable_mkldnn=mkldnn)

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--mode',choices=('normal','contacts'),required=True);p.add_argument('--target',choices=(TARGET,HAVILLAND),default=TARGET);p.add_argument('frames',nargs='+',type=Path);p.add_argument('--mkldnn',action='store_true');p.add_argument('--repeat',type=int,default=1);a=p.parse_args(argv);model=model_factory(a.mkldnn)
    if not 1<=a.repeat<=10:p.error('repeat out of bounds')
    for i in range(a.repeat):
        for f in a.frames:
            img=cv2.imread(str(f));t=time.monotonic();r=(normal if a.mode=='normal' else contacts)(img,model,a.target);print(json.dumps({'file':str(f),'iteration':i,'seconds':time.monotonic()-t,'preview_only':True,'authorization':False,**r},ensure_ascii=True),flush=True)
    return 0
if __name__=='__main__':raise SystemExit(main())
