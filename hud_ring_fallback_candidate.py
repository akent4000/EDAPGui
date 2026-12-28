"""Experimental same-frame ring recovery for saved Elite Dangerous HUD ROIs.
Not integrated with controls. Calibrated 2560x1600 Type-9 crop shapes only.
No capture, persistence, network, historic marker positions or game actions.
"""
from dataclasses import dataclass
import math
import cv2,numpy as np
from compass_color_fallback import detect_compass_marker

SCALES=(.85,.9,.95,1.,1.05,1.1,1.15)
KNOWN_HW={(640,333),(640,563),(640,564)}
TYPE9_PROFILE='type9_2560x1600_FOV57.609428'

@dataclass(frozen=True)
class TemplateRing:
    box:tuple
    score:float
    margin:float


def box_center(q):return ((q[0]+q[2])/2,(q[1]+q[3])/2)


def template_ring(image,template,*,min_score=.65,min_margin=.15,search_box=None):
    if not isinstance(image,np.ndarray) or image.dtype!=np.uint8 or image.shape[:2] not in KNOWN_HW or image.ndim!=3 or image.shape[2]!=3:return None
    if not isinstance(template,np.ndarray) or template.shape!=(82,85) or template.dtype!=np.uint8:return None
    h,w=image.shape[:2]
    if search_box is None:search_box=(0,0,w,h)
    x0,y0,x1,y1=search_box
    if not (0<=x0<x1<=w and 0<=y0<y1<=h) or min(x1-x0,y1-y0)<100:return None
    source=image[y0:y1,x0:x1]
    b,_,r=cv2.split(source);signal=np.clip(r.astype(np.int16)-b.astype(np.int16),0,255).astype(np.uint8)
    maps=[];best=None
    for s in SCALES:
        t=cv2.resize(template,None,fx=s,fy=s);hh,ww=t.shape
        result=cv2.matchTemplate(signal,t,cv2.TM_CCOEFF_NORMED)
        _,score,_,(x,y)=cv2.minMaxLoc(result)
        if best is None or score>best.score:best=TemplateRing((x,y,x+ww,y+hh),float(score),0.)
        maps.append((result,ww,hh))
    if best is None or best.score<min_score:return None
    l,t,r,b=best.box;rw,rh=r-l,b-t
    # A match touching the local search extent is intentionally not accepted:
    # would make its uniqueness/geometry underdetermined.
    if min(l,t)<1 or r>source.shape[1]-1 or b>source.shape[0]-1:return None
    cx,cy=box_center(best.box);runner=-1.
    for result,ww,hh in maps:
        yy,xx=np.ogrid[:result.shape[0],:result.shape[1]]
        outside=(xx+ww/2-cx)**2+(yy+hh/2-cy)**2>(.60*max(rw,rh))**2
        if outside.any():runner=max(runner,float(result[outside].max()))
    margin=best.score-runner
    return TemplateRing((l+x0,t+y0,r+x0,b+y0),best.score,margin) if margin>=min_margin else None


def same_frame_recover(image,raw_matches,template,*,calibration_profile,independent_conflict=False):
    """Return observation only from independently supported current-frame ring.

    At least one real ONNX candidate is mandatory. The template is not trained
    on these fixtures; .65/.15 thresholds conservatively clear development
    negative scores. Do not equate heuristic similarity with model probability.
    Raw high marker uses independent ring verification; lower/absent marker
    requires exact turquoise shape AND a plausible agreeing model ring.
    Any independently observed conflict must block this fallback.
    """
    if calibration_profile!=TYPE9_PROFILE or independent_conflict:return None
    def box(m):return tuple(m.bounding_quad.to_rect_list())
    allm=[m for m in raw_matches or [] if m.match_pct>=.45 and all(math.isfinite(v) for v in box(m))]
    rings=[m for m in allm if m.class_name=='compass']
    markers=[m for m in allm if m.class_name in ('navpoint','navpoint-behind')]
    if not rings and not any(m.match_pct>=.65 for m in markers):return None
    # Restrict the search to every ring position consistent with existing raw evidence.
    # A ring matching an existing ring must agree within ~12 pixels; with a
    # marker-only observation, the ring center can lie at most one ring radius away.
    # Bounding area includes the full maximum-size template plus spare border.
    if rings:
        q=box(rings[0]);ax,ay=box_center(q);half=78
    else:
        strong=[m for m in markers if m.match_pct>=.65]
        if len(strong)!=1:return None
        ax,ay=box_center(box(strong[0]));half=112
    h,w=image.shape[:2];search=(max(0,int(ax-half)),max(0,int(ay-half)),min(w,math.ceil(ax+half)),min(h,math.ceil(ay+half)))
    ring=template_ring(image,template,search_box=search)
    if ring is None:return None
    l,t,r,b=ring.box;rw,rh=r-l,b-t;diam=max(rw,rh);cx,cy=box_center(ring.box)
    # All available ONNX rings must agree with template location; a clipped
    # or displaced high-score ring is a contradiction, not evidence to override.
    for m in rings:
        q=box(m);mw,mh=q[2]-q[0],q[3]-q[1]
        if math.dist(box_center(q),(cx,cy))>max(5.,diam*.12) or not(.75<=mw/rw<=1.3 and .75<=mh/rh<=1.3):return None
    plausible=[]
    for m in markers:
        q=box(m);mw,mh=q[2]-q[0],q[3]-q[1];mx,my=box_center(q)
        if min(q[0],q[1])<1 or q[2]>image.shape[1]-1 or q[3]>image.shape[0]-1:continue
        radial=math.hypot((mx-cx)/(rw/2),(my-cy)/(rh/2))
        if radial<=1.06 and .06*diam<=mw<=.24*diam and .06*diam<=mh<=.24*diam and .65<=mw/mh<=1.55:plausible.append(m)
    plausible.sort(key=lambda m:m.match_pct,reverse=True)
    if len(plausible)>1:return None
    color=detect_compass_marker(image,ring.box,ring.score)
    m=plausible[0] if plausible else None
    if color is not None and m is not None and (color.class_name!=m.class_name or math.dist(box_center(color.bbox),box_center(box(m)))>max(4.,diam*.1)):return None
    if m is not None and m.match_pct>=.65:
        point=box_center(box(m));kind=m.class_name;method='ring_template+onnx_marker';confidence=min(ring.score,m.match_pct)
    elif color is not None and rings:
        point=box_center(color.bbox);kind=color.class_name;method='ring_template+color+onnx_ring';confidence=min(ring.score,color.confidence)
    else:return None
    return {'kind':kind,'marker':point,'ring':(cx,cy),'radius':(rw+rh)/4,'confidence':min(.79,confidence),'evidence':method,'ring_similarity':ring.score,'ring_margin':ring.margin}
