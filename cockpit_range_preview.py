import cv2,numpy as np
from type9_witt_normal_preview import _read
from normal_hud_recognition import quantity_km,bare_speed
from contacts_fixture_recognition import exact
from contacts_range_preview import STATION
NAME=np.float32([[190,1183],[491,1167],[492,1197],[190,1214]])
DST=np.float32([[0,0],[602,0],[602,62],[0,62]])
DIST=(526,1182,597,1218)
SPEED=(1519,1194,1551,1226)
def crop(img,r):
 l,t,b,d=r;return img[t:d,l:b]
def resize(img):return cv2.resize(img,None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC)
def inspect_cockpit(img,model,target):
 if target!=STATION or not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3) or img.dtype!=np.uint8:return {"verified":False}
 a=cv2.warpPerspective(img,cv2.getPerspectiveTransform(NAME,DST),(602,62))
 d=crop(img,DIST);h,w=d.shape[:2];d=cv2.warpAffine(d,cv2.getRotationMatrix2D((w/2,h/2),-5,1),(w,h))
 vals=_read(model,[a,resize(d),resize(crop(img,SPEED))])
 if vals is None:return {"verified":False}
 n,d,s=vals;km=quantity_km(d);speed=bare_speed(s)
 return {"verified":exact(n,target) and km is not None and speed is not None,"distance_km":km,"speed_mps":speed,"evidence":[v.__dict__ for v in vals]}
