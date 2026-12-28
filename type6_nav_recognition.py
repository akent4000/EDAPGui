"""Read-only Type-6 (2560x1600, Russian HUD) navigation and station dialog.
Geometry calibrated from actual Type-6 saved fixtures; not Type-9 profile.
No capture, input, OCR startup at import, fuzzy matching or automatic Select.
"""
import cv2,numpy as np,hashlib,base64
from nav_fixture_recognition import yellow,ratio,read,rect,hud_quantity
from docking_validation_lab import normalized

NAV=(420,435,750,476)
LIST_SRC=np.float32([[556,680],[1720,634],[1724,810],[571,876]])
LIST_W,LIST_H=1160,196
LIST_WARP=cv2.getPerspectiveTransform(LIST_SRC,np.float32([[0,0],[LIST_W,0],[LIST_W,LIST_H],[0,LIST_H]]))
# Separate eight-row profile for the two-line system header. Four measured
# points include the actual highlighted sixth row's top edge.
LIST8_H=392
LIST8_SRC=np.float32([[558,700],[1720,650],[1725,867],[576,947]])
LIST8_WARP=cv2.getPerspectiveTransform(LIST8_SRC,np.float32([[0,0],[LIST_W,0],[LIST_W,245],[0,245]]))
TILE_SRC=np.float32([[598,1064],[1610,985],[1618,1062],[602,1148]])
TILE_W,TILE_H=1012,84
TILE_WARP=cv2.getPerspectiveTransform(TILE_SRC,np.float32([[0,0],[TILE_W,0],[TILE_W,TILE_H],[0,TILE_H]]))
LABEL_SRC=np.float32([[600,1022],[1608,943],[1610,986],[598,1064]])
LABEL_WARP=cv2.getPerspectiveTransform(LABEL_SRC,np.float32([[0,0],[1012,0],[1012,46],[0,46]]))
PAD_SRC=np.float32([[600,930],[1600,860],[1603,910],[604,980]])
PAD_WARP=cv2.getPerspectiveTransform(PAD_SRC,np.float32([[0,0],[1000,0],[1000,48],[0,48]]))
HEADER=(692,467,1350,540)
NAV_LABEL='\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u044f'
LOCK_LABEL='\u0417\u0430\u0444\u0438\u043a\u0441\u0438\u0440\u043e\u0432\u0430\u0442\u044c \u043f\u0443\u043d\u043a\u0442 \u043d\u0430\u0437\u043d\u0430\u0447\u0435\u043d\u0438\u044f'
UNLOCK_LABEL='\u041e\u0442\u043c\u0435\u043d\u0438\u0442\u044c \u0444\u0438\u043a\u0441\u0430\u0446\u0438\u044e \u043f\u0443\u043d\u043a\u0442\u0430 \u043d\u0430\u0437\u043d\u0430\u0447\u0435\u043d\u0438\u044f'
SCA_LABEL='\u041f\u043e\u043c\u043e\u0449\u044c \u0432 \u0433\u0438\u043f\u0435\u0440\u043a\u0440\u0435\u0439\u0441\u0435\u0440\u0441\u043a\u043e\u043c \u0440\u0435\u0436\u0438\u043c\u0435'
PAD_LABEL='\u0415\u0441\u0442\u044c \u043f\u043e\u0434\u0445\u043e\u0434\u044f\u0449\u0438\u0435 \u043f\u043e\u0441\u0430\u0434\u043e\u0447\u043d\u044b\u0435 \u043f\u043b\u043e\u0449\u0430\u0434\u043a\u0438'
YES='\u0414\u0430'
ARMED_LABEL='\u041e\u0442\u043a\u043b\u044e\u0447\u0438\u0442\u044c \u043f\u043e\u043c\u043e\u0449\u044c \u0432 \u0433\u0438\u043f\u0435\u0440\u043a\u0440\u0435\u0439\u0441\u0435\u0440\u0441\u043a\u043e\u043c \u0440\u0435\u0436\u0438\u043c\u0435'

def _exact(t,s):return t.confidence>=.85 and normalized(t.text)==normalized(s)
def _image(img):return isinstance(img,np.ndarray) and img.shape==(1600,2560,3) and img.dtype==np.uint8
def _hash(img):return hashlib.sha256(img.tobytes()).hexdigest()

# Calibrated Hennepin-only independent bracket glyphs from 2bf632b7,
# verified unchanged within 0/3 pixels in 16670de. No guess of missing OCR
# punctuation: both exact tiny dark glyph masks must independently match.
LEFT_BRACKET=(208,65,228,88); RIGHT_BRACKET=(462,65,483,88)
LEFT_BITS='AAAAAAAAAAAAAAAAAABwAA4AA8AA8AAeAAeAAPAADgAAeAADwAAPAAB4AAHgAAcAAAAAAAAAAAAAAA=='
RIGHT_BITS='AAAAAAAAAAAAAABAAAOAAA4AADwAAHAAAeAAA4AADgAA4AAcAAHAADgAB4AAcAABAAAAAAAAAAAAAAAAAA=='
# Havilland locked row, exact sixth-row mask calibrated from 52e30ffe.
HAV_LEFT=(203,260,223,283);HAV_RIGHT=(491,260,511,283)
HAV_LEFT_BITS='AAAAAAAAAAAAAAADAABwAB4AA4AA8AAcAAcAAOAABwAAPAAA8AAHgAAeAADwAAMAAAAAAAAAAAAAAA==';HAV_RIGHT_BITS='AAAAAAAAAAAAAAwAAOAAB4AAHAAA8AAHgAAeAADgAB4AA4AA8AAcAAeAAPAADAAAAAAAAAAAAAAAAA=='
HAV2_LEFT_BITS='AAAAAAAAAAAAAAAAAABgAA4AA8AA8AAcAAeAAOAAHgAA8AADgAAeAAB4AAHAAA4AAGAAAAAAAAAAAA==';HAV2_RIGHT_BITS='AAAAAAAAAAAAAAAAAIAAHAAA8AADgAAeAADwAAPAAB4AAcAAcAAOAAPAAPAAHgABgAAAAAAAAAAAAA=='
KERNEL=np.ones((3,3),np.uint8)
def _glyph_mask(crop):return (cv2.cvtColor(crop,cv2.COLOR_BGR2HSV)[:,:,2]<170).astype(np.uint8)
def _bracket(w,r,bits):
    x,y,X,Y=r;m=_glyph_mask(w[y:Y,x:X]);ref=np.unpackbits(np.frombuffer(base64.b64decode(bits),np.uint8),count=m.size).reshape(m.shape)
    xor=int((m^ref).sum());core=int((cv2.erode(m,KERNEL)&~ref).sum())+int((cv2.erode(ref,KERNEL)&~m).sum())
    outside=int((m&~cv2.dilate(ref,KERNEL)).sum())+int((ref&~cv2.dilate(m,KERNEL)).sum())
    return {'verified':xor<=5 and core==0 and outside==0,'xor':xor,'core_miss':core,'outside_1px':outside}
def _masked_header(ocr,crop):
    mask=yellow(crop).astype(np.uint8)
    return read(ocr,cv2.cvtColor(255-mask*255,cv2.COLOR_GRAY2BGR))


def _list_candidate(img,warp,height):
    w=cv2.warpPerspective(img,warp,(LIST_W,height));profile=yellow(w)[:,200:1040].mean(axis=1)
    ids=np.flatnonzero(profile>.75)
    if not len(ids):return None
    blocks=[b for b in np.split(ids,np.where(np.diff(ids)>1)[0]+1) if len(b)]
    if len(blocks)!=1 or not 34<=len(blocks[0])<=51:return None
    b=blocks[0];top,bottom=int(b[0]),int(b[-1])+1;index=int(round(top/49))
    if not 0<=index<height//49 or abs(top-index*49)>5 or abs(bottom-(index+1)*49)>6:return None
    return w,index,top,bottom,float(profile[b].mean())

def list_selected(img):
    if not _image(img):return None
    # Require unique calibrated layout. Existing Hennepin four-row geometry
    # remains unchanged; a shifted row cannot be coerced into another profile.
    candidates=[c for c in (_list_candidate(img,LIST_WARP,LIST_H),_list_candidate(img,LIST8_WARP,LIST8_H)) if c is not None]
    return candidates[0] if len(candidates)==1 else None

def dialog_tiles(img):
    if not _image(img):return None
    w=cv2.warpPerspective(img,TILE_WARP,(TILE_W,TILE_H));m=yellow(w).astype(np.uint8)
    _,_,stats,_=cv2.connectedComponentsWithStats(m,8)
    large=[tuple(int(z) for z in row) for row in stats[1:] if row[4]>4000]
    if len(large)!=1:return None
    x,y,width,height,area=large[0]
    if not 70<=height<=84 or area<10000:return None
    # Actual five-tile Havilland strip has 203/204px selected component,
    # Hennepin six-tile 168/170px. Unknown widths refuse, not guess.
    if 160<=width<=180:
        count=6
        values=[float(m[:,int(i*TILE_W/count):int((i+1)*TILE_W/count)].mean()) for i in range(count)]
    elif 195<=width<=215:
        count=5
        values=[float(m[8:76,int((i+.15)*TILE_W/count):int((i+.85)*TILE_W/count)].mean()) for i in range(count)]
    else:return None
    hits=[i for i,v in enumerate(values) if v>.85]
    if len(hits)!=1 or max(v for i,v in enumerate(values) if i!=hits[0])>=.18:return None
    if not hits[0]*TILE_W/count-12<=x<=(hits[0]+.18)*TILE_W/count:return None
    return hits[0],values

def _row_name(text,target):
    if text.confidence<.85:return False,False
    n=normalized(text.text);expected=normalized(target)
    if n==expected:return True,False
    if n.startswith('<') and n.endswith('>') and n[1:-1].strip()==expected:return True,True
    return False,False

def inspect(img,ocr,target,*,scan_visible=False):
    out={'classification':'unknown','target':target,'exact_target':False,'locked':False,
         'action':None,'action_enabled':False,'sca_control':'unknown','calibrated_layout':False}
    if not _image(img):out['reason']='uncalibrated_layout';return out
    nav_ratio=ratio(img,NAV);out['nav_ratio']=nav_ratio
    if nav_ratio>.85:
        row=list_selected(img)
        if row is None:out['reason']='ambiguous_or_unknown_selected_list_row';return out
        tab=read(ocr,rect(img,NAV));out['nav_tab']=tab.__dict__
        if not _exact(tab,NAV_LABEL):out['reason']='exact_navigation_tab_missing';return out
        w,i,top,bottom,quality=row;height=w.shape[0]
        txt=read(ocr,w[max(0,top-1):min(height,bottom+1),195:970])
        ok,locked=_row_name(txt,target)
        marker_evidence=None;name_ocr=None
        if not ok and target=='Hennepin Terminal' and i==1 and height==LIST_H and normalized(txt.text)==normalized('< '+target):
            left=_bracket(w,LEFT_BRACKET,LEFT_BITS);right=_bracket(w,RIGHT_BRACKET,RIGHT_BITS)
            marker_evidence={'method':'calibrated Hennepin Type6 independent left/right glyph masks','left':left,'right':right}
            if left['verified'] and right['verified']:
                name_ocr=read(ocr,w[60:91,230:462])
                if _exact(name_ocr,target):ok=locked=True
        elif target=="Havilland's Inheritance" and i==5 and height==LIST8_H and (locked or normalized(txt.text)==normalized('< '+target)):
            # Both independently visually verified locked frames have the
            # same marker shapes but ~1px HUD movement. Keep two fixed
            # reference variants, not a looser threshold or arbitrary shift.
            variants=[]
            for variant,lb,rb in [('52e30ffe',HAV_LEFT_BITS,HAV_RIGHT_BITS),('54f25f34',HAV2_LEFT_BITS,HAV2_RIGHT_BITS)]:
                left=_bracket(w,HAV_LEFT,lb);right=_bracket(w,HAV_RIGHT,rb)
                variants.append((variant,left,right))
            matches=[x for x in variants if x[1]['verified'] and x[2]['verified']]
            ok=locked=False
            if len(matches)==1:
                variant,left,right=matches[0]
                marker_evidence={'method':'calibrated Havilland Type6 independent left/right glyph masks','reference_variant':variant,'left':left,'right':right}
                name_ocr=read(ocr,w[254:288,225:490])
                if _exact(name_ocr,target):ok=locked=True
            else:
                marker_evidence={'method':'calibrated Havilland Type6 independent left/right glyph masks','verified':False,'variant_results':variants}
        out.update(classification='navigation_row',calibrated_layout=True,selected_row=i,
            row=txt.__dict__,confidence=txt.confidence,exact_target=ok,locked=locked,
            row_bounds=(top,bottom),highlight_quality=quality,frame_id=_hash(img),list_profile='four_row' if height==LIST_H else 'eight_row',visible_row_count=height//49)
        if marker_evidence is not None:out['locked_marker_evidence']=marker_evidence
        if name_ocr is not None:
            out['name_ocr']=name_ocr.__dict__
            out['confidence']=min(txt.confidence,name_ocr.confidence)
        dist=read(ocr,w[max(0,top-1):min(height,bottom+1),1005:1160]);out['distance_ocr']=dist.__dict__
        out['candidate_distance_km']=hud_quantity(dist,'distance')
        if scan_visible:
            visible=[]
            for j in range(height//49):
                if j==i:
                    r=txt;match,marked=ok,locked
                else:
                    r=read(ocr,w[j*49+2:min((j+1)*49-2,height),195:970])
                    match,marked=_row_name(r,target)
                visible.append({'index':j,'selected':j==i,'text':r.text,'confidence':r.confidence,'exact_target':match,'locked':marked})
            out['visible_rows']=visible
        if not ok:out['reason']='selected_row_not_exact_target'
        return out
    if nav_ratio<.20:
        tile=dialog_tiles(img)
        if tile is None:out['reason']='ambiguous_or_unverified_dialog_tile';return out
        idx,ratios=tile
        header_crop=rect(img,HEADER);raw_title=read(ocr,header_crop)
        title=raw_title if _exact(raw_title,target) else _masked_header(ocr,header_crop)
        label=read(ocr,cv2.warpPerspective(img,LABEL_WARP,(1012,46))[:,:850])
        out.update(classification='station_dialog',calibrated_layout=True,selected_tile=idx,
            tile_ratios=ratios,tile_count=len(ratios),header=title.__dict__,raw_header=raw_title.__dict__,label=label.__dict__,confidence=min(title.confidence,label.confidence),
            exact_target=_exact(title,target),frame_id=_hash(img))
        if not out['exact_target']:out['reason']='dialog_target_not_exact';return out
        pads=cv2.warpPerspective(img,PAD_WARP,(1000,48))
        pad_label=read(ocr,pads[:,:750]);pad_value=read(ocr,pads[:,900:])
        out['pads']={'label':pad_label.__dict__,'value':pad_value.__dict__,
                     'verified_available':_exact(pad_label,PAD_LABEL) and _exact(pad_value,YES)}
        # Exact positive labels, correct tile and independent sufficient pad.
        if idx==0 and _exact(label,LOCK_LABEL):out['action']='lock'
        elif idx==0 and _exact(label,UNLOCK_LABEL):out.update(action='unlock',locked=True)
        elif idx==1 and _exact(label,SCA_LABEL):out.update(action='sca',sca_control='not_armed')
        elif idx==1 and ARMED_LABEL is not None and _exact(label,ARMED_LABEL):out.update(action='sca_cancel',sca_control='armed',locked=True)
        if out['action'] in ('lock','sca') and out['pads']['verified_available']:
            out['action_enabled']=True
        else:out['reason']='no_positive_enabled_action_proof'
        return out
    out['reason']='unknown_navigation_or_dialog_state';return out
