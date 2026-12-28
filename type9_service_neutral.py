"""Positive, fixed-layout Type-9 neutral quick-service row visual reviewer.

No capture, input, file access or model initialization. Caller supplies a cached
LocalLineOCR-compatible reader and independently verifies current profile, dock,
window, journal/status and frame freshness. No OCR alternate crop or fallback.
"""
import cv2
import numpy as np
from docking_validation_lab import normalized
from nav_fixture_recognition import ratio,Text
from station_service_recognition import TILES
from station_service_runtime import frame_digest
from type9_full_service_candidate import white_ratio,profile_matches
from type9_service_navigation import NeutralProof,NEUTRAL_LABEL,finite

SERVICES=(1075,1159,1488,1211)
AUTO_LAUNCH=(1075,1221,1488,1274)
DISEMBARK=(1075,1286,1488,1340)


def crop(img,r):
    l,t,x,b=r
    return img[t:b,l:x]


def glyph_structure(row):
    """Positive dark text structure on the selected orange row, not OCR alone."""
    mask=(cv2.cvtColor(row,cv2.COLOR_BGR2GRAY)<70).astype(np.uint8)
    mask[:4]=mask[-4:]=0
    mask[:,:6]=mask[:,-6:]=0
    _,_,stats,_=cv2.connectedComponentsWithStats(mask,8)
    parts=[tuple(map(int,s)) for s in stats[1:] if s[4]>=6]
    if not 12<=len(parts)<=32:return False
    left=min(s[0] for s in parts)
    right=max(s[0]+s[2] for s in parts)
    return bool(250<=int(mask.sum())<=1200 and 60<=left<=120
                and 280<=right<=360 and 180<=right-left<=270)


def recognize_neutral(img,line,*,profile,calibrated_profile):
    """One same-frame NeutralProof or None; never an action authorization."""
    try:
        if (not profile_matches(profile,calibrated_profile)
                or not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3)
                or img.dtype!=np.uint8 or not callable(line)):return None
        # The exact row must be positively selected; auto-launch/disembark and
        # all four quick-service controls must lack competing orange/white fill.
        if (ratio(img,SERVICES)<.85 or any(max(ratio(img,r),white_ratio(img,r))>=.25
                for r in (AUTO_LAUNCH,DISEMBARK,*TILES))):return None
        row=crop(img,SERVICES)
        if not glyph_structure(row):return None
        digest=frame_digest(img)
        # One fixed raw native row, 413x52 BGR pixels; no upscaling or alternate.
        txt=line(row.copy())
        if (type(txt.text) is not str or normalized(txt.text)!=normalized(NEUTRAL_LABEL)
                or not finite(txt.confidence) or not .85<=txt.confidence<=1
                or frame_digest(img)!=digest):return None
        return NeutralProof(Text(txt.text,float(txt.confidence)),digest,True,True)
    except Exception:
        return None
