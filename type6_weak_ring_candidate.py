"""Experimental exact Type-6 centered-ring corroboration for weak raw rings.

Does not modify the existing integrated recovery function. A caller must opt in
after confirming active profile/context and retaining freshness/target guards.
Uses the same immutable game frame and existing independent template/color checks.
"""
import math
from type6_center_ring_candidate import recover_center_ring,box_center


def recover_center_ring_v2(image,raw_matches,template,*,profile_id,crop_rect,independent_conflict=False):
    """Recover a missing ring as before, OR corroborate exactly one weak ring.

    Weak is [.45,.55), never an already accepted strong model ring. The model
    ring must agree within <=3 pixels of template center, both width/height must
    be within 8% of template (and all box edges within 4px), fully contained.
    Raw marker still requires >=.65, unique/class agreement with current color.
    No confidence/geometry from prior frames or contradictory observations.
    """
    if independent_conflict:return None
    raw=list(raw_matches or [])
    rings=[m for m in raw if m.class_name=='compass']
    if not rings:return recover_center_ring(image,raw,template,profile_id=profile_id,crop_rect=crop_rect,independent_conflict=independent_conflict)
    if len(rings)!=1:return None
    ring=rings[0];conf=float(ring.match_pct)
    if not math.isfinite(conf) or not .45<=conf<.55:return None
    q=tuple(ring.bounding_quad.to_rect_list())
    if len(q)!=4 or not all(math.isfinite(v) for v in q):return None
    l,t,r,b=q
    if not (1<=l<r<=563 and 1<=t<b<=639 and 76<=r-l<=94 and 74<=b-t<=92):return None
    # Omitting the weak candidate internally only runs the original independent
    # validation; no result escapes until the current weak ring itself agrees.
    ans=recover_center_ring(image,[m for m in raw if m is not ring],template,profile_id=profile_id,crop_rect=crop_rect,independent_conflict=independent_conflict)
    if ans is None:return None
    a,c,d,e=ans.ring_box
    if math.dist(box_center(q),box_center(ans.ring_box))>3:return None
    if not (.92<=(r-l)/(d-a)<=1.08 and .92<=(b-t)/(e-c)<=1.08):return None
    if max(abs(x-y) for x,y in zip(q,ans.ring_box))>4:return None
    return ans
