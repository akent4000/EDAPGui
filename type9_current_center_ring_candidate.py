"""Experimental exact-current Type9 centered missing-ring recovery (offline).

One current-layout positive SCA screenshot supports a narrowly centered visual
measurement only. Do not deploy or generalize to left-edge/behind markers until
independent current-layout flight fixtures are evaluated. Never captures or
controls game. Same-frame strong model marker, independent ring template and
independently agreeing color are required. No historical position, no stale
proof, no confidence threshold relaxation.
"""
import math
import numpy as np
from type6_center_ring_candidate import CenterRingObservation,load_template,to_matches
from hud_ring_fallback_candidate import template_ring,box_center
from compass_color_fallback import detect_compass_marker

TYPE9_CURRENT_PROFILE='b72387a4da7cfe10dbb138dc460f3c0532f273ae73689317e3b7b84fa818c32e'
TYPE9_COMPASS_CROP=(690,960,1254,1600)
SEARCH=(190,145,355,315)


def recover_type9_center_ring(image,raw_matches,template,*,profile_id,crop_rect,independent_conflict=False):
    if profile_id!=TYPE9_CURRENT_PROFILE or tuple(crop_rect)!=TYPE9_COMPASS_CROP or independent_conflict:return None
    if not isinstance(image,np.ndarray) or image.shape!=(640,564,3) or image.dtype!=np.uint8:return None
    raw=list(raw_matches or [])
    if any(m.class_name=='compass' for m in raw):return None
    markers=[m for m in raw if m.class_name in ('navpoint','navpoint-behind') and math.isfinite(float(m.match_pct)) and m.match_pct>=.45]
    if len(markers)!=1:return None
    m=markers[0]
    if m.class_name!='navpoint' or not .75<=m.match_pct<=1.:return None
    box=tuple(m.bounding_quad.to_rect_list())
    if len(box)!=4 or not all(math.isfinite(x) for x in box):return None
    l,t,r,b=box
    if not (1<=l<r<=563 and 1<=t<b<=639 and 5<=r-l<=20 and 5<=b-t<=20):return None
    ring=template_ring(image,template,min_score=.75,min_margin=.25,search_box=SEARCH)
    if ring is None:return None
    a,c,d,e=ring.box;rw,rh=d-a,e-c;cx,cy=box_center(ring.box)
    if not (76<=rw<=94 and 74<=rh<=92 and abs(cx-271)<=12 and abs(cy-226)<=14):return None
    mx,my=box_center(box)
    if math.hypot((mx-cx)/(rw/2),(my-cy)/(rh/2))>.35:return None
    color=detect_compass_marker(image,ring.box,ring.score)
    if color is None or color.class_name!='navpoint':return None
    disagreement=math.dist((mx,my),box_center(color.bbox))
    if disagreement>3.:return None
    return CenterRingObservation(ring.box,box,min(.70,float(m.match_pct),ring.score,color.confidence),float(m.match_pct),ring.score,ring.margin,disagreement)
