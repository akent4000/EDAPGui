"""Read-only Type-6 native Auto Launch recognition, calibrated against two
actual saved 2560x1600 HUD fixtures. No UI/control/capture.
"""
import hashlib
import cv2,numpy as np
from nav_fixture_recognition import ratio,read,rect,yellow,Text
from docking_validation_lab import normalized
from departure_task_runtime import LaunchProof,Baseline,View

AUTO=(1075,1250,1488,1308)
SERVICES=(1075,1180,1488,1240)
DISEMBARK=(1075,1315,1488,1375)
HEADER=(1000,985,1550,1090)
# Hennepin uses two centered shorter lines; broad OCR drops T/L.
HENNEPIN_HEADER=(1175,985,1390,1085)
HENNEPIN_STATION="Hennepin Terminal"
HENNEPIN_LINE1=(1178,986,1377,1037)
HENNEPIN_LINE2=(1192,1035,1368,1077)
LABEL='\u0410\u0432\u0442\u043e\u0437\u0430\u043f\u0443\u0441\u043a'

def frame_digest(img):
    return hashlib.sha256(img.tobytes()).hexdigest()

def inspect_launch(img,ocr,target):
    out={'verified':False,'target':target,'action':None}
    if img is None or img.shape!=(1600,2560,3) or str(img.dtype)!='uint8':
        out['reason']='uncalibrated_layout';return out
    ratios={k:ratio(img,r) for k,r in [('auto',AUTO),('services',SERVICES),('disembark',DISEMBARK)]}
    out['highlight_ratios']=ratios
    if ratios['auto']<=.85 or max(ratios['services'],ratios['disembark'])>=.15:
        out['reason']='autolaunch_selection_not_unique';return out
    label=read(ocr,rect(img,AUTO));header=read(ocr,rect(img,HENNEPIN_HEADER if target==HENNEPIN_STATION else HEADER))
    out.update(label=label.__dict__,header=header.__dict__)
    if target==HENNEPIN_STATION and label.confidence>=.90 and normalized(label.text)==normalized(LABEL) and (header.confidence<.90 or normalized(header.text)!=normalized(target)):
        # Whole masked crop AND both complete word regions must read exactly.
        # This never accepts the observed raw missing letter as a guess.
        def masked(r):
            c=rect(img,r);z=cv2.cvtColor((yellow(c).astype(np.uint8)*255),cv2.COLOR_GRAY2BGR)
            return read(ocr,cv2.resize(z,None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC))
        whole=masked(HENNEPIN_HEADER)
        out['header_masked']=whole.__dict__
        if whole.confidence>=.90 and normalized(whole.text)==normalized(target):
            first=masked(HENNEPIN_LINE1);second=masked(HENNEPIN_LINE2)
            out['header_lines']=[first.__dict__,second.__dict__]
            if first.confidence>=.90 and second.confidence>=.90 and normalized(first.text)==normalized('Hennepin') and normalized(second.text)==normalized('Terminal'):
                header=Text(whole.text,min(whole.confidence,first.confidence,second.confidence));out['raw_header']=out['header'];out['header']=header.__dict__
    if label.confidence<.90 or normalized(label.text)!=normalized(LABEL) or header.confidence<.90 or normalized(header.text)!=normalized(target):
        out['reason']='native_launch_or_exact_station_unverified';return out
    out.update(verified=True,action='native_auto_launch',frame_id=frame_digest(img))
    return out

def launch_proof(img,ocr,view,baseline):
    if not isinstance(view,View) or not isinstance(baseline,Baseline) or baseline.target.ship_type!='type6' or view.ship_id!=baseline.ship_id or view.current!=baseline.target.current:return None
    d=inspect_launch(img,ocr,baseline.target.station)
    if not d['verified'] or d['frame_id']!=view.frame_id:return None
    return LaunchProof(view.frame_id,view.captured_at,LABEL,LABEL,'native_auto_launch',
        True,True,True,True,'Type6 Russian exact OCR + unique selected auto-launch row + exact station header')
