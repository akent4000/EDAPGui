"""Read-only recognition of real Type-9 Contacts panel and native ADC HUD.
Calibrated 2560x1600 Russian layout; no navigation/selection/action execution.
A selected request is evidence only, not a docking authorization token.
"""
import argparse,json,re
from pathlib import Path
import cv2,numpy as np
from nav_fixture_recognition import read,standalone_ocr,Text,ratio
from docking_validation_lab import normalized
from normal_hud_recognition import inspect as inspect_normal,enlarge

TAB=(1099,429,1390,465)
TAB_LABEL=(1166,430,1330,463)
ROW=(366,519,730,557)
ROW_FILL=(720,516,1100,547)
HEADER=(1167,488,1550,532)
BUTTON=(1195,810,1510,863)
BUTTON_FILL=(1500,813,1670,837)
LIST=(374,508,1112,1120)
ADC=(1114,575,1380,606)
PAD=(1124,1114,1460,1147)
CONTACTS="\u041a\u043e\u043d\u0442\u0430\u043a\u0442\u044b"
REQUEST="\u0417\u0430\u043f\u0440\u043e\u0441\u0438\u0442\u044c \u0441\u0442\u044b\u043a\u043e\u0432\u043a\u0443"
CANCEL="\u041e\u0442\u043c\u0435\u043d\u0438\u0442\u044c \u0441\u0442\u044b\u043a\u043e\u0432\u043a\u0443"
ADC_TEXT="\u0410\u0432\u0442\u043e\u0441\u0442\u044b\u043a\u043e\u0432\u043a\u0430 \u0432 \u043f\u0440\u043e\u0446\u0435\u0441\u0441\u0435"
PAD_REGEX=r"\u0441\u043b\u0435\u0434\u0443\u0439\u0442\u0435 \u043a \u043f\u043b\u043e\u0449\u0430\u0434\u043a\u0435 (\d{1,2})\s*[-\u2013]\s*\d{1,2}:\d{2}"
MIN=.82


def crop(img,r):
    l,t,rr,b=r;return img[t:b,l:rr]


def exact(t,label,marked=False):
    s=normalized(t.text)
    if marked and s.startswith("<") and s.endswith(">"):
        s=s[1:-1].strip()
    return t.confidence>=MIN and s==normalized(label)


def adc_pad(t):
    if t.confidence<MIN:return None
    m=re.fullmatch(PAD_REGEX,normalized(t.text))
    return int(m.group(1)) if m and int(m.group(1))>0 else None


def contacts(img,ocr,target):
    result={"classification":"unknown","exact_target":False,"contact_highlighted":False,"action_selected":False,"action_enabled":False,"request_evidence":False,"evidence":{}}
    if img is None or img.shape!=(1600,2560,3):result["reason"]="uncalibrated_layout";return result
    tab_fill,row_fill,button_fill=(ratio(img,r) for r in (TAB,ROW_FILL,BUTTON_FILL))
    result["evidence"]["ratios"]={"tab":tab_fill,"station_row":row_fill,"button":button_fill}
    if tab_fill<.80:result["reason"]="contacts_tab_not_highlighted";return result
    tab=read(ocr,crop(img,TAB_LABEL));row=read(ocr,crop(img,ROW));header=read(ocr,crop(img,HEADER));action=read(ocr,crop(img,BUTTON))
    result["evidence"].update(tab=tab.__dict__,row=row.__dict__,header=header.__dict__,action=action.__dict__)
    if not exact(tab,CONTACTS):result["reason"]="contacts_label_unverified";return result
    result["classification"]="contacts"
    result["exact_target"]=exact(row,target,True) and exact(header,target)
    result["contact_highlighted"]=row_fill>.80 and exact(row,target,True)
    result["action_selected"]=button_fill>.80
    # Cancel is never considered a request even if bright or selected.
    if exact(action,CANCEL):result["classification"]="cancel_visible";return result
    if not exact(action,REQUEST):result["reason"]="request_label_unverified";return result
    if not result["exact_target"]:result["reason"]="contact_target_unverified";return result
    if result["action_selected"] and row_fill<.20:
        # The right header identifies the contact even when highlight moves to
        # the right action. Caller must separately track prior row evidence.
        result.update(classification="request_selected",action_enabled=True,request_evidence=True)
    elif result["contact_highlighted"] and button_fill<.20:
        result.update(classification="request_unselected",request_present=True)
    else:result["reason"]="ambiguous_selection"
    return result


def autodock(img,ocr,expected_pad=None):
    result={"classification":"unknown","adc_message_verified":False,"pad":None,"pad_matches":False}
    if img is None or img.shape!=(1600,2560,3):return result
    msg=read(ocr,enlarge(crop(img,ADC)));pad=read(ocr,enlarge(crop(img,PAD)))
    result["evidence"]={"message":msg.__dict__,"pad":pad.__dict__}
    if exact(msg,ADC_TEXT):
        n=adc_pad(pad);result.update(classification="autodock_in_progress",adc_message_verified=True,pad=n,pad_matches=n is not None and n==expected_pad)
    return result


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--target",required=True);p.add_argument("--mode",choices=("contacts","adc","normal"),default="contacts");p.add_argument("--pad",type=int);p.add_argument("frames",nargs="+",type=Path);a=p.parse_args(argv);o=standalone_ocr()
    for f in a.frames:
        img=cv2.imread(str(f));r=contacts(img,o,a.target) if a.mode=="contacts" else autodock(img,o,a.pad) if a.mode=="adc" else inspect_normal(img,o,a.target)
        print(json.dumps({"file":str(f),**r},ensure_ascii=True),flush=True)
    return 0

if __name__=="__main__":raise SystemExit(main())
