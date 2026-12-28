"""Read-only Type9 Witt Town Contacts pregrant visual evidence.
OneDNN direct fixed crops, exact station on both sides, no suffix clipping,
no competing row, no capture or action authorization. Danger/status separate.
"""
import argparse,json,hashlib,time
from pathlib import Path
import cv2,numpy as np
from contacts_fixture_recognition import TAB,TAB_LABEL,ROW,ROW_FILL,HEADER,BUTTON,BUTTON_FILL,CONTACTS,REQUEST,CANCEL,exact
from nav_fixture_recognition import ratio,yellow
from type9_witt_normal_preview import TARGET,_read,crop,model_factory
WITT_HEADER=(1167,488,1370,532)
HEADER_SUFFIX=(1370,488,1550,532)
WITT_ROW=(366,515,570,560)
ROW_SUFFIX=(570,520,720,550)

def inspect(img,model,target=TARGET):
    out={'classification':'unknown','exact_target':False,'request_evidence':False,'single_frame_request_verified':False,'preview_only':True,'authorization':False}
    if target!=TARGET or not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3) or img.dtype!=np.uint8:return dict(out,reason='uncalibrated_profile')
    tab,row,button=(ratio(img,r) for r in (TAB,ROW_FILL,BUTTON_FILL));out.update(frame_id=hashlib.sha256(img.tobytes()).hexdigest(),layout='type9_2560x1600_ru_witt_contacts')
    if tab<.80:return dict(out,reason='contacts_tab_unverified')
    # Full original header is white. Tight exact short-title crop is safe only
    # if the remaining full header extent has no visible white glyph pixels;
    # both actual Witt frames had zero pixels. Reject any competing suffix.
    h=cv2.cvtColor(crop(img,HEADER_SUFFIX),cv2.COLOR_BGR2HSV);suffix=int(((h[:,:,1]<80)&(h[:,:,2]>120)).sum())
    if suffix:return dict(out,reason='possible_header_suffix',header_suffix_pixels=suffix)
    tail=crop(img,ROW_SUFFIX);hsv=cv2.cvtColor(tail,cv2.COLOR_BGR2HSV)
    row_suffix=int((hsv[:,:,2]<100).sum()) if row>.80 else int(yellow(tail).sum())
    if row_suffix:return dict(out,reason='possible_row_suffix',row_suffix_pixels=row_suffix)
    vals=_read(model,[crop(img,r) for r in (TAB_LABEL,WITT_ROW,WITT_HEADER,BUTTON)])
    if vals is None:return dict(out,reason='direct_recognition_invalid')
    a,b,c,d=vals
    out['evidence']={'ratios':{'tab':tab,'station_row':row,'button':button},'tab':a.__dict__,'row':b.__dict__,'header':c.__dict__,'action':d.__dict__,'header_suffix_pixels':suffix,'row_suffix_pixels':row_suffix}
    if not exact(a,CONTACTS) or not exact(b,TARGET,True) or not exact(c,TARGET):return dict(out,reason='exact_tab_row_header_unverified')
    out['exact_target']=True
    if exact(d,CANCEL):return dict(out,classification='cancel_visible')
    if not exact(d,REQUEST):return dict(out,reason='exact_request_label_unverified')
    if row>.80 and button<.20:return dict(out,classification='request_unselected',contact_highlighted=True)
    competing=float(yellow(img[500:1120,720:1100]).mean(axis=1).max());out['evidence']['max_list_row_fill']=competing
    if row<.20 and button>.80 and competing<.20:return dict(out,classification='request_selected',action_selected=True,action_enabled=True,request_evidence=True,single_frame_request_verified=True)
    return dict(out,reason='ambiguous_selection')

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('frames',nargs='+',type=Path);a=p.parse_args(argv);model=model_factory()
    for f in a.frames:
        img=cv2.imread(str(f));t=time.monotonic();r=inspect(img,model);print(json.dumps({'file':str(f),'seconds':time.monotonic()-t,**r},ensure_ascii=True),flush=True)
    return 0
if __name__=='__main__':raise SystemExit(main())
