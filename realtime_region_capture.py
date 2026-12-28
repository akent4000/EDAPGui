"""Read-only, client-bounded region capture for the Elite Dangerous HUD.
One game-client screenshot contains all requested ROIs; missing pixels are
never available to a detector that wasn't requested. No input/control.
"""
import math,time
import numpy as np
from game_hud_diagnostic import validate_window,CaptureError

def rectangle_union(*rectangles):
    if not rectangles:raise ValueError('no HUD regions')
    return (min(r[0] for r in rectangles),min(r[1] for r in rectangles),max(r[2] for r in rectangles),max(r[3] for r in rectangles))

def capture_canvas(window_reader,grabber,*,hwnd,shape,origin,rect):
    start=time.monotonic()
    before=window_reader();box=validate_window(before)
    h,w=shape
    if before.hwnd!=hwnd or (box['width'],box['height'])!=(w,h) or (box['left'],box['top'])!=origin:
        raise CaptureError('game client/region calibration mismatch')
    l,t,r,b=rect
    if any(type(x) is not int for x in rect) or not (0<=l<r<=w and 0<=t<b<=h):
        raise CaptureError('invalid requested HUD bounds')
    crop=grabber({'left':box['left']+l,'top':box['top']+t,'width':r-l,'height':b-t})
    after=window_reader();validate_window(after)
    if before!=after:raise CaptureError('game client changed during region capture')
    if not isinstance(crop,np.ndarray) or crop.shape!=(b-t,r-l,4) or crop.dtype!=np.uint8 or not crop.size or int(crop.max())-int(crop.min())<2:
        raise CaptureError('invalid game HUD region')
    canvas=np.zeros((h,w,4),np.uint8);canvas[t:b,l:r]=crop
    return canvas,start

def target_outside_influence(nav,target_rect,width,height,vertical_fov,aspect,margin=16.0):
    """True only if no target candidate in the actual crop can influence
    the existing planner's <=15-degree target preference/disagreement logic.
    Used to skip this frame's target detector, never as target proof.
    """
    if not isinstance(nav,dict) or not nav:return False
    try:
        if float(nav['z'])<0:return True
        pit,yaw,conf=float(nav['pit']),float(nav['yaw']),float(nav['confidence'])
        if conf<.55 or not all(math.isfinite(x) for x in (pit,yaw,conf,vertical_fov,aspect,margin)) or not (0<vertical_fov<150 and aspect>0 and margin>=16):return False
        l,t,r,b=target_rect
        if not (0<=l<r<=width and 0<=t<b<=height):return False
        v=math.tan(math.radians(vertical_fov/2));h=v*aspect
        xmin=math.degrees(math.atan((2*l/width-1)*h));xmax=math.degrees(math.atan((2*r/width-1)*h))
        ymin=math.degrees(math.atan((1-2*b/height)*v));ymax=math.degrees(math.atan((1-2*t/height)*v))
        # Near-center disagreement must never be skipped.
        if max(abs(pit),abs(yaw))<=12:return False
        return yaw<xmin-margin or yaw>xmax+margin or pit<ymin-margin or pit>ymax+margin
    except (ValueError,TypeError,KeyError,ZeroDivisionError):return False
