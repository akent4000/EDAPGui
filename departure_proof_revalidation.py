"""Read-only, short-lived native Auto Launch OCR proof revalidation.

Never recognizes a new label using similarity. A full, exact OCR reference
must already exist. Fresh same-size frame must independently prove unique
selection and match every relevant binary mask with tiny absolute edge-only
differences, mutual eroded-core and one-pixel containment, glyph topology.
No crop shifting, scaling, fuzzy OCR, capture, or game input.
"""
from dataclasses import dataclass,asdict
import hashlib,json,math
import cv2,numpy as np
from departure_fixture_recognition import AUTO,SERVICES,DISEMBARK,HEADER,HENNEPIN_HEADER,HENNEPIN_STATION,LABEL,frame_digest
from nav_fixture_recognition import yellow,ratio,rect
from departure_task_runtime import Baseline,View,LaunchProof,_launch
from trade_snapshot_adapter import Rejected,timestamp

DARK=(1083,1257,1480,1302)
GLYPH_HEADER=(1190,990,1415,1070)
KERNEL=np.ones((3,3),np.uint8)
MAX_REFERENCE_AGE=2.5
# Calibrated against actual 9e6e/dc25 pair. Differences are absolute pixels,
# not a percentage of the large yellow tile that could hide a text change.
# (xor limit, minimum eroded core, significant component bijection).
LIMITS={'auto':(24,10000,False),'services':(24,40,False),
        'disembark':(24,40,False),'header_outer':(64,400,False),
        'dark170':(12,5,True),'dark200':(16,60,True),'header_glyph':(20,400,True),
        'header_line1':(20,400,True),'header_line2':(20,400,True)}

@dataclass(frozen=True)
class Mask:
    name:str
    shape:tuple
    packed:bytes

@dataclass(frozen=True)
class Reference:
    baseline:Baseline
    old_proof:LaunchProof
    captured_at:float
    status_json:bytes
    route_json:bytes
    hwnd:int
    masks:tuple

@dataclass(frozen=True)
class RefreshResult:
    proof:LaunchProof|None
    reason:str
    metrics:dict

def _canonical(value):return json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(',',':'),allow_nan=False).encode()

def _is_image(img):return isinstance(img,np.ndarray) and img.shape==(1600,2560,3) and img.dtype==np.uint8

def _selection(img):
    values={k:ratio(img,r) for k,r in [('auto',AUTO),('services',SERVICES),('disembark',DISEMBARK)]}
    return values,values['auto']>.85 and max(values['services'],values['disembark'])<.15

def _hennepin_text(img,r,value):
    h=cv2.cvtColor(rect(img,r),cv2.COLOR_BGR2HSV)
    return (h[:,:,0]>=8)&(h[:,:,0]<=40)&(h[:,:,1]>=210)&(h[:,:,2]>=value)

def _masks(img,station=None):
    # Dark text mask over entire interior, not just expected glyph bounding
    # box: added prefix/suffix outside the old word is independently caught.
    d=cv2.cvtColor(rect(img,DARK),cv2.COLOR_BGR2HSV)
    base={'auto':yellow(rect(img,AUTO)),'services':yellow(rect(img,SERVICES)),
          'disembark':yellow(rect(img,DISEMBARK)),'header_outer':yellow(rect(img,HEADER)),
          'dark170':d[:,:,2]<170,'dark200':d[:,:,2]<200}
    if station==HENNEPIN_STATION:
        # The verified Hennepin header is two lines in a smaller region.
        # Mask the exact OCR crop and each full word separately; high saturation
        # excludes changing backdrop glow, not glyph cores. All five real burst
        # frames passed all pairwise checks with the SAME original limits, core
        # containment and topology; the older separated pair still rejects.
        base['header_outer']=_hennepin_text(img,HENNEPIN_HEADER,175)
        base['header_line1']=_hennepin_text(img,(1178,986,1377,1037),145)
        base['header_line2']=_hennepin_text(img,(1192,1035,1368,1077),150)
    else:base['header_glyph']=yellow(rect(img,GLYPH_HEADER))
    return base

def _pack(name,a):return Mask(name,a.shape,np.packbits(a).tobytes())
def _unpack(m):return np.unpackbits(np.frombuffer(m.packed,dtype=np.uint8),count=math.prod(m.shape)).reshape(m.shape).astype(np.uint8)

def _components_same(a,b):
    # Every significant component must overlap exactly one distinct
    # significant counterpart; no disappeared/added glyph islands, no merge
    # or split. Tiny <4px antialias islands still face strict edge containment.
    na,la,sa,_=cv2.connectedComponentsWithStats(a,8)
    nb,lb,sb,_=cv2.connectedComponentsWithStats(b,8)
    ia={i for i in range(1,na) if sa[i,cv2.CC_STAT_AREA]>=4}
    ib={i for i in range(1,nb) if sb[i,cv2.CC_STAT_AREA]>=4}
    if not ia or len(ia)!=len(ib):return False
    matched=set()
    for i in ia:
        labels=set(np.unique(lb[la==i]))&ib
        if len(labels)!=1:return False
        j=next(iter(labels))
        if j in matched:return False
        matched.add(j)
        if set(np.unique(la[lb==j]))&ia!={i}:return False
        area=int(sa[i,cv2.CC_STAT_AREA]);other=int(sb[j,cv2.CC_STAT_AREA])
        if abs(area-other)>max(3,math.ceil(area*.03)):return False
        if any(abs(int(sa[i,k])-int(sb[j,k]))>1 for k in (cv2.CC_STAT_LEFT,cv2.CC_STAT_TOP,cv2.CC_STAT_WIDTH,cv2.CC_STAT_HEIGHT)):return False
    return matched==ib

def _compare(name,a,b):
    limit,minimum,topology=LIMITS[name]
    if a.shape!=b.shape:return False,{'reason':'mask_shape'}
    a=a.astype(np.uint8);b=b.astype(np.uint8)
    ca=cv2.erode(a,KERNEL);cb=cv2.erode(b,KERNEL)
    counts={'old':int(a.sum()),'new':int(b.sum()),'xor':int((a^b).sum()),
            'old_core':int(ca.sum()),'new_core':int(cb.sum()),
            'core_miss_old':int((ca&~b).sum()),'core_miss_new':int((cb&~a).sum()),
            'outside_1px_old':int((a&~cv2.dilate(b,KERNEL)).sum()),
            'outside_1px_new':int((b&~cv2.dilate(a,KERNEL)).sum())}
    ok=(counts['xor']<=limit and min(counts['old_core'],counts['new_core'])>=minimum
        and not any(counts[x] for x in ('core_miss_old','core_miss_new','outside_1px_old','outside_1px_new')))
    if topology:
        counts['glyph_components_bijective']=_components_same(a,b)
        ok=ok and counts['glyph_components_bijective']
    return ok,counts

def _route_exact(b,v,route):
    if not isinstance(route,dict) or route.get('event')!='NavRoute' or not isinstance(route.get('Route'),list):return False
    expected=[(b.target.current.name,b.target.current.address),(b.target.next_system.name,b.target.next_system.address)]
    if [(r.get('StarSystem'),r.get('SystemAddress')) for r in route['Route']]!=expected:return False
    dst=v.status.get('Destination')
    return (isinstance(dst,dict) and type(dst.get('Body')) is int and dst['Body']==0
            and dst.get('System')==b.target.next_system.address and dst.get('Name')==b.target.next_system.name
            and timestamp(v.status.get('timestamp'))>=timestamp(route.get('timestamp')))

def create_reference(img,v,p,b,route,now,*,wall_time):
    """Call after full OCR verification on old capture. No new proof emitted.
    Old view is checked as of its capture time, not falsely marked fresh.
    """
    if not _is_image(img) or not isinstance(v,View) or not isinstance(b,Baseline) or not isinstance(p,LaunchProof) or not math.isfinite(now) or not 0<=now-v.captured_at<=MAX_REFERENCE_AGE:
        raise Rejected('invalid_or_expired_OCR_reference')
    if b.target.ship_type!='type6' or frame_digest(img)!=v.frame_id or not _route_exact(b,v,route):raise Rejected('OCR_reference_ship_frame_or_route_mismatch')
    _launch(b,v,p,v.captured_at,wall_time)
    if p.label!=LABEL or p.expected_label!=LABEL:raise Rejected('reference_locale_not_calibrated')
    _,selected=_selection(img)
    if not selected:raise Rejected('reference_selection_ambiguous')
    masks=_masks(img,b.target.station)
    for name,m in masks.items():
        valid,_=_compare(name,m,m)
        if not valid:raise Rejected('reference_glyph_core_missing:'+name)
    return Reference(b,p,v.captured_at,_canonical(v.status),_canonical(route),v.game_hwnd,tuple(_pack(k,x) for k,x in masks.items()))

def refresh_proof(ref,img,v,b,route,now,*,wall_time):
    """Return fresh LaunchProof only if the *same* exact OCR reference is
    revalidated. Caller must independently capture current status/route/window
    before/after frame and recheck before any external single action.
    """
    metrics={}
    try:
        if not isinstance(ref,Reference) or not _is_image(img) or not isinstance(v,View) or not math.isfinite(now) or not 0<=now-ref.captured_at<=MAX_REFERENCE_AGE or not ref.captured_at<v.captured_at<=now or not 0<=now-v.captured_at<=.5:
            raise Rejected('reference_or_fresh_view_expired')
        if b!=ref.baseline or v.game_hwnd!=ref.hwnd or v.foreground_hwnd!=ref.hwnd or v.cursor!=b.cursor or v.current!=b.target.current or v.ship_id!=b.ship_id:
            raise Rejected('ship_station_window_or_journal_changed')
        if frame_digest(img)!=v.frame_id or v.frame_id=='' or not _route_exact(b,v,route) or _canonical(route)!=ref.route_json or _canonical(v.status)!=ref.status_json:
            raise Rejected('fresh_frame_route_or_status_changed')
        ratios,selected=_selection(img);metrics['selection']=ratios
        if not selected:raise Rejected('autolaunch_selection_not_unique')
        masks=_masks(img,b.target.station)
        if tuple(x.name for x in ref.masks)!=tuple(masks):raise Rejected('reference_masks_invalid')
        for packed in ref.masks:
            ok,detail=_compare(packed.name,_unpack(packed),masks[packed.name])
            metrics[packed.name]=detail
            if not ok:raise Rejected('reference_mask_changed:'+packed.name)
        p=LaunchProof(v.frame_id,v.captured_at,LABEL,LABEL,'native_auto_launch',True,True,True,True,
            'fresh exact selection + mutually contained OCR glyph reference '+ref.old_proof.frame_id)
        _launch(b,v,p,now,wall_time)
        return RefreshResult(p,'exact OCR reference revalidated',metrics)
    except (Rejected,ValueError,TypeError,AttributeError,KeyError,cv2.error) as exc:
        return RefreshResult(None,str(exc),metrics)
