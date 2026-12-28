"""Read-only Type6 2560x1600 Russian HUD, calibrated Hennepin fixtures."""
import argparse,json,hashlib
from pathlib import Path
import cv2,numpy as np
from nav_fixture_recognition import read,standalone_ocr
from normal_hud_recognition import crop,enlarge,combine,context_ok
from docking_validation_lab import normalized

CENTER_NAME=(1320,762,1525,798)
CENTER_DIST=(1346,802,1416,835)
LEFT_NAME=(130,1168,395,1217)
LEFT_DIST=(472,1180,543,1216)
SPEED=(1515,1208,1543,1240)

def center_mask(img):
    hsv=cv2.cvtColor(img,cv2.COLOR_BGR2HSV)
    return cv2.cvtColor(cv2.inRange(hsv,(7,170,155),(35,255,255)),cv2.COLOR_GRAY2BGR)

def inspect(img,ocr,target,context=None,now=None):
    if not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3) or img.dtype!=np.uint8:return {'verified':False,'reason':'uncalibrated_layout','docking_distance_evidence':False}
    center_name=read(ocr,enlarge(center_mask(crop(img,CENTER_NAME))))
    left_name=read(ocr,enlarge(crop(img,LEFT_NAME),tilt=True))
    d1=read(ocr,enlarge(crop(img,CENTER_DIST)))
    d2=read(ocr,enlarge(crop(img,LEFT_DIST)))
    speed=read(ocr,enlarge(crop(img,SPEED),tilt=True))
    verified=(now is not None and context is not None and normalized(context.station)==normalized(target) and context_ok(context,now))
    out=combine(target,center_name,left_name,d1,d2,speed,verified)
    out.update(frame_id=hashlib.sha256(img.tobytes()).hexdigest(),layout='type6_2560x1600_ru',
               docking_distance_evidence=bool(out['verified'] and out['distance_km']<=7.5 and out['speed_mps']<=1))
    return out

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--target',required=True);p.add_argument('frames',nargs='+',type=Path);a=p.parse_args(argv);ocr=standalone_ocr()
    for f in a.frames:print(json.dumps({'file':str(f),**inspect(cv2.imread(str(f)),ocr,a.target)},ensure_ascii=True),flush=True)
    return 0
if __name__=='__main__':raise SystemExit(main())
