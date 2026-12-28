"""Expand only the virtual game compass capture to include cockpit head motion."""
def expanded_compass_rect(rect,frame_shape,left_margin=.06,right_margin=.03):
    h,w=frame_shape[:2]
    l,t,r,b=(int(v) for v in rect)
    if not (w>0 and h>0 and 0<=l<r<=w and 0<=t<b<=h):raise ValueError('invalid compass rectangle')
    return (max(0,l-round(w*left_margin)),t,min(w,r+round(w*right_margin)),b)
