"""Experimental exact Type-6 off-axis forward compass corroboration.

No capture/control. Keeps v2 center behavior unchanged; off-axis ONLY where
current weak YOLO ring, strong current forward marker, unique calibrated ring
template, and independent current cyan glyph all geometrically agree. No reuse
of stale ring/marker positions and no missing-ring off-axis or behind rescue.
"""
import math
import numpy as np
from type6_center_ring_candidate import TYPE6_PROFILE,TYPE6_COMPASS_CROP,SEARCH,CenterRingObservation,template_ring,box_center,detect_compass_marker
from type6_weak_ring_candidate import recover_center_ring_v2


def recover_forward_ring(image,raw_matches,template,*,profile_id,crop_rect,independent_conflict=False):
    if profile_id!=TYPE6_PROFILE or tuple(crop_rect)!=TYPE6_COMPASS_CROP or independent_conflict:return None
    if not isinstance(image,np.ndarray) or image.shape!=(640,564,3) or image.dtype!=np.uint8:return None
    raw=list(raw_matches or [])
    rings=[m for m in raw if m.class_name=='compass']
    markers=[m for m in raw if m.class_name in ('navpoint','navpoint-behind') and math.isfinite(float(m.match_pct)) and m.match_pct>=.45]
    if not rings:return recover_center_ring_v2(image,raw,template,profile_id=profile_id,crop_rect=crop_rect,independent_conflict=independent_conflict)
    if len(rings)!=1 or len(markers)!=1:return None
    q,m=rings[0],markers[0]
    if not (.45<=q.match_pct<.55 and m.class_name=='navpoint' and .65<=m.match_pct<=1):return None
    rb,mb=tuple(q.bounding_quad.to_rect_list()),tuple(m.bounding_quad.to_rect_list())
    if len(rb)!=4 or len(mb)!=4 or not all(math.isfinite(v) for v in rb+mb):return None
    l,t,r,b=rb;ml,mt,mr,mbot=mb
    if not (1<=l<r<=563 and 1<=t<b<=639 and 76<=r-l<=94 and 74<=b-t<=92):return None
    if not (1<=ml<mr<=563 and 1<=mt<mbot<=639 and 5<=mr-ml<=20 and 5<=mbot-mt<=20):return None
    ring=template_ring(image,template,min_score=.70,min_margin=.25,search_box=SEARCH)
    if ring is None:return None
    a,c,d,e=ring.box;rw,rh=d-a,e-c;cx,cy=box_center(ring.box)
    if not (76<=rw<=94 and 74<=rh<=92 and abs(cx-282)<=12 and abs(cy-242)<=14):return None
    if math.dist(box_center(rb),(cx,cy))>3:return None
    if not (.92<=(r-l)/rw<=1.08 and .92<=(b-t)/rh<=1.08):return None
    if max(abs(x-y) for x,y in zip(rb,ring.box))>4:return None
    mx,my=box_center(mb)
    radial=math.hypot((mx-cx)/(rw/2),(my-cy)/(rh/2))
    # Upper limit includes marker centers near the ring rim, no extrapolated
    # outside/ring-clipped geometry or rear marker confirmation.
    if radial>1.:return None
    color=detect_compass_marker(image,ring.box,ring.score)
    if color is None or color.class_name!='navpoint':return None
    disagreement=math.dist((mx,my),box_center(color.bbox))
    if disagreement>3.:return None
    if radial<=.35:
        # Same exact v2 validation, box choice and score, without a duplicate
        # template/color pass (all v2 conditions already satisfied here).
        observed_ring=ring.box
    else:
        # Preserve barely weak but independently corroborated current model ring
        # geometry, rather than producing a different angular measurement.
        observed_ring=rb
    return CenterRingObservation(observed_ring,mb,min(.70,float(m.match_pct),ring.score,color.confidence),float(m.match_pct),ring.score,ring.margin,disagreement)
