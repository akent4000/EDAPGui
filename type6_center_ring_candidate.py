"""Offline Type-6 centered compass ring rescue; never captures or controls game.

This exact profile is independent of historical Type-9. A valid same-frame
YOLO marker is mandatory; the template independently confirms a current complete
ring and color shape independently agrees. The confidence is a conservative
quality cap, NOT a calibrated probability. No history or synthetic target proof.
"""
from dataclasses import dataclass
from pathlib import Path
import hashlib,math
import cv2,numpy as np
from hud_ring_fallback_candidate import template_ring,box_center
from compass_color_fallback import detect_compass_marker

TYPE6_PROFILE='0db9ad60bb66474125e636abf6cc5e4b3021c045533d2ccb7d817786db5cdac7'
TYPE6_COMPASS_CROP=(690,960,1254,1600)
TEMPLATE_SHA256='3bf9b0c1e06d825f6411d013d1147f5fd30c4fd4b9d587621d9f9999ab70d768'
SEARCH=(190,155,375,325)

@dataclass(frozen=True)
class CenterRingObservation:
    ring_box: tuple
    marker_box: tuple
    confidence: float
    model_marker_confidence: float
    template_score: float
    template_margin: float
    marker_disagreement_px: float
    kind: str='navpoint'


def load_template(path=Path(__file__).resolve().parent/'templates'/'compass.png'):
    raw=Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest()!=TEMPLATE_SHA256:raise ValueError('unverified template bytes')
    arr=cv2.imdecode(np.frombuffer(raw,np.uint8),cv2.IMREAD_GRAYSCALE)
    if arr is None or arr.shape!=(82,85):raise ValueError('unexpected ring template shape')
    return arr


def recover_center_ring(image,raw_matches,template,*,profile_id,crop_rect,independent_conflict=False):
    """Only a missing-ring, near-center forward-marker observation may recover.

    Callers must already bind fresh immutable BGR frame, active Type-6 context,
    exact profile and crop, and preserve the original frame age deadline. Any
    reported conflict, visible model ring, absent/weak/ambiguous current marker,
    wrong profile/crop, clipped/nonunique/template/color mismatch -> None.
    """
    if profile_id!=TYPE6_PROFILE or tuple(crop_rect)!=TYPE6_COMPASS_CROP or independent_conflict:return None
    if not isinstance(image,np.ndarray) or image.shape!=(640,564,3) or image.dtype!=np.uint8:return None
    candidates=[]
    for m in raw_matches or []:
        q=float(m.match_pct)
        if m.class_name=='compass':return None # never override ANY current model ring
        if m.class_name in ('navpoint','navpoint-behind') and math.isfinite(q) and q>=.45:candidates.append(m)
    if len(candidates)!=1:return None
    m=candidates[0]
    if m.class_name!='navpoint' or not .65<=m.match_pct<=1.:return None
    box=tuple(m.bounding_quad.to_rect_list())
    if len(box)!=4 or not all(math.isfinite(v) for v in box):return None
    l,t,r,b=box
    if not (1<=l<r<=563 and 1<=t<b<=639 and 5<=r-l<=20 and 5<=b-t<=20):return None
    # Bounded by independently reviewed exact Type-6 normal-flight geometry.
    ring=template_ring(image,template,min_score=.70,min_margin=.25,search_box=SEARCH)
    if ring is None:return None
    rl,rt,rr,rb=ring.box;rw,rh=rr-rl,rb-rt;cx,cy=box_center(ring.box)
    if not (76<=rw<=94 and 74<=rh<=92 and abs(cx-282)<=12 and abs(cy-242)<=14):return None
    mx,my=box_center(box)
    if math.hypot((mx-cx)/(rw/2),(my-cy)/(rh/2))>.35:return None
    color=detect_compass_marker(image,ring.box,ring.score)
    if color is None or color.class_name!='navpoint':return None
    disagreement=math.dist((mx,my),box_center(color.bbox))
    if disagreement>3.:return None
    # Use the same-frame ONNX marker's geometry; do not merge distant candidates.
    return CenterRingObservation(ring.box,box,min(.70,float(m.match_pct),ring.score,color.confidence),float(m.match_pct),ring.score,ring.margin,disagreement)


def to_matches(observation):
    if observation is None:return None
    from MachineLearning import MachLearnMatch
    from Screen_Regions import Quad
    return [MachLearnMatch('compass',observation.confidence,Quad.from_rect(observation.ring_box)),MachLearnMatch('navpoint',observation.confidence,Quad.from_rect(observation.marker_box))]
