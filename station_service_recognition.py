"""Read-only quick-service tooltip diagnostics from actual docked Type-9 HUD.
No IO except explicit offline fixture CLI; no game input. Russian refuel label
verified from actual c8c8... game frame; other labels are candidates until
actual fixtures establish exact UI mapping.
"""
from dataclasses import dataclass
import re
import cv2
from nav_fixture_recognition import read,ratio,Text
from docking_validation_lab import normalized

TOOLTIP=(1100,1047,1460,1103)
TILES=((1075,1105,1175,1151),(1181,1105,1281,1151),(1287,1105,1387,1151),(1393,1105,1493,1151))
REFUEL_LABEL="\u0414\u043e\u0437\u0430\u043f\u0440\u0430\u0432\u043a\u0430"
REPAIR_LABEL="\u0420\u0435\u043c\u043e\u043d\u0442"
RESTOCK_LABEL="\u041f\u043e\u043f\u043e\u043b\u043d\u0435\u043d\u0438\u0435 \u0437\u0430\u043f\u0430\u0441\u043e\u0432"
FULL_REPAIR_LABEL="\u041f\u043e\u043b\u043d\u043e\u0441\u0442\u044c\u044e \u043e\u0442\u0440\u0435\u043c\u043e\u043d\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u043e"
VERIFIED_LABELS={"refuel":(REFUEL_LABEL,0),"repair":(REPAIR_LABEL,1),"restock":(RESTOCK_LABEL,2)}
FULL_LABELS={"refuel":"\u041c\u0430\u043a\u0441. \u0437\u0430\u043f\u0430\u0441 \u0442\u043e\u043f\u043b\u0438\u0432\u0430","restock":"\u041c\u0430\u043a\u0441. \u0437\u0430\u043f\u0430\u0441"}

@dataclass(frozen=True)
class Quote:
    label:str
    cost:int


def parse_quote(t:Text):
    if t.confidence<.85:return None
    # Explicit credits suffix only. Group thousands must be correct; arbitrary
    # punctuation, decimal, ARX, plus/minus, missing cost fail closed.
    m=re.fullmatch(r"(.+?)\s*([0-9]{1,9}|[0-9]{1,3}(?: [0-9]{3}){1,2})\s*(?:\u043a\u0440|kp)\.?",normalized(t.text))
    if not m:return None
    label=m.group(1).strip();cost=int(m.group(2).replace(" ",""))
    if not label or any(x.isdigit() for x in label):return None
    return Quote(label,cost)


def identify(img,ocr,labels=None):
    labels=VERIFIED_LABELS if labels is None else labels
    out={"verified":False,"action":None,"cost":None,"highlight":None,"quote_candidate":None}
    if img is None or img.shape!=(1600,2560,3):out["reason"]="uncalibrated_layout";return out
    l,t,r,b=TOOLTIP;txt=read(ocr,img[t:b,l:r]);q=parse_quote(txt)
    ratios=[ratio(img,rect) for rect in TILES];strong=[i for i,v in enumerate(ratios) if v>.70]
    out.update(ocr=txt.__dict__,highlight_ratios=ratios,quote_candidate=None if q is None else q.__dict__)
    if q is None:out["reason"]="unknown_quote";return out
    if len(strong)!=1 or max(v for i,v in enumerate(ratios) if i!=strong[0])>=.25:
        out["reason"]="unverified_highlight";return out
    idx=strong[0];out["highlight"]=idx
    hits=[action for action,(label,pos) in labels.items() if action in ("refuel","repair","restock") and pos==idx and normalized(label)==q.label]
    if len(hits)!=1:out["reason"]="unverified_service_label_or_tile";return out
    out.update(verified=True,action=hits[0],cost=q.cost);return out


def already_full(action,label:Text,*,disabled_visual_verified=False,hull_pct=None):
    """No purchase token. Blue/white disabled UI is separately corroborated by
    the caller. Repair requires actual hull 100% and a disabled repair control;
    hull alone is NOT enough (modules may still need repair).
    """
    if not disabled_visual_verified or label.confidence<.85:return False
    if action in FULL_LABELS:return normalized(label.text)==normalized(FULL_LABELS[action])
    return action=="repair" and hull_pct==100 and normalized(label.text) in (normalized(REPAIR_LABEL),normalized(FULL_REPAIR_LABEL))
