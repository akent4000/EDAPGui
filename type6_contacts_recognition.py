"""Read-only Type6 Contacts profiles verified on Hennepin actual game frames.
Pre-grant layout matches existing Type9 calibrated regions. The camera-shifted
post-grant layout is NEGATIVE-only: an exact Cancel cannot be a new request.
"""
import argparse,json,hashlib
from pathlib import Path
import cv2,numpy as np
from nav_fixture_recognition import read,ratio,standalone_ocr
from contacts_fixture_recognition import contacts,exact,crop,CONTACTS,CANCEL
SHIFTED_TAB=(1259,431,1510,465)
SHIFTED_TAB_LABEL=(1325,434,1483,470)
SHIFTED_ROW=(577,518,840,555)
SHIFTED_ROW_FILL=(900,514,1260,545)
SHIFTED_HEADER=(1325,488,1620,531)
SHIFTED_ACTION=(1350,796,1605,848)
SHIFTED_BUTTON_FILL=(1615,792,1750,813)

def inspect(img,ocr,target):
    if not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3) or img.dtype!=np.uint8:return {'classification':'unknown','exact_target':False,'request_evidence':False,'reason':'uncalibrated_layout'}
    result=contacts(img,ocr,target)
    result.update(frame_id=hashlib.sha256(img.tobytes()).hexdigest(),layout='type6_2560x1600_ru_contacts_pregrant')
    if result['classification'] in ('request_selected','request_unselected','cancel_visible') and result['exact_target']:return result
    # Camera may shift as native ADC begins. Never extrapolate these regions to request.
    tab,row,button=(ratio(img,r) for r in (SHIFTED_TAB,SHIFTED_ROW_FILL,SHIFTED_BUTTON_FILL))
    if not (tab>.8 and row>.8 and button<.2):return result
    tab_text,row_text,header,action=(read(ocr,crop(img,r)) for r in (SHIFTED_TAB_LABEL,SHIFTED_ROW,SHIFTED_HEADER,SHIFTED_ACTION))
    if not (exact(tab_text,CONTACTS) and exact(row_text,target,True) and exact(header,target) and exact(action,CANCEL)):return result
    return {'classification':'cancel_visible','exact_target':True,'contact_highlighted':True,'action_selected':False,'action_enabled':False,'request_evidence':False,'frame_id':result['frame_id'],'layout':'type6_2560x1600_ru_contacts_postgrant_shifted','evidence':{'ratios':{'tab':tab,'station_row':row,'button':button},'tab':tab_text.__dict__,'row':row_text.__dict__,'header':header.__dict__,'action':action.__dict__}}

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--target',required=True);p.add_argument('frames',nargs='+',type=Path);a=p.parse_args(argv);ocr=standalone_ocr()
    for f in a.frames:print(json.dumps({'file':str(f),**inspect(cv2.imread(str(f)),ocr,a.target)},ensure_ascii=True),flush=True)
    return 0
if __name__=='__main__':raise SystemExit(main())
