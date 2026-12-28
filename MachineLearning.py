from __future__ import annotations

import enum
from dataclasses import dataclass
import cv2
from ultralytics import YOLO
from Screen_Regions import Quad

"""
File:Machine_Learning.py

Description:
  Class for Machine Learning using Yolo26.
  Ref: https://docs.ultralytics.com/

Author: Stumpii
"""


@dataclass
class MachLearnMatch:
    """ A machine learning match. """
    class_name: str  # i.e. 'compass'
    match_pct: float  # i.e. 0.0 - 1.0
    bounding_quad: Quad  # The bounding box


class ModelType(enum.Enum):
    Compass = 0
    Target = 1


class MachLearn:
    def __init__(self, ed_ap, cb):
        self.ap = ed_ap
        self.ap_ckb = cb

        self.compass_ml_model = YOLO("Yolo26/compass-model/weights/best.pt")
        self.target_ml_model = YOLO("Yolo26/target-model/weights/best.pt")

    def model_predict(self, model: ModelType, image, class_name: str) -> list[MachLearnMatch] | None:
        """ Performs a prediction of an image using the relevant model and returns the results.
        @param model: Model type (i.e. Compass or Target)
        @param image: The image to check.
        @param class_name: The class name to filter by i.e.
         for Compass Model: 'compass', 'navpoint and 'navpoint-behind'.
         for Target Model: 'target', 'target-occluded'.
        @return: A list of learning matches.
        """
        results = None
        matches: list[MachLearnMatch] = []
        # Do prediction with ML
        if model is ModelType.Compass:
            results = self.compass_ml_model.predict(image, verbose=False)  # Predict on an image
        elif model is model.Target:
            results = self.target_ml_model.predict(image, verbose=False)  # Predict on an image

        if results and len(results) == 1:
            r = results[0]
            if len(r.boxes) > 0:
                for b in r.boxes:
                    clsid = int(b.cls.item())
                    name = r.names[clsid]  # Class name
                    # Is name wanted
                    if class_name == '' or name == class_name:
                        confidence = b.conf.item()  # Confidence %
                        rect_tmp = b.xyxy.tolist()  # Match as a rect
                        rect_tmp = rect_tmp[0]
                        res_quad = Quad.from_rect(rect_tmp)

                        # Add item
                        match = MachLearnMatch(class_name=name, match_pct=confidence, bounding_quad=res_quad)
                        matches.append(match)
                return matches
            else:
                return None



class RapidMachLearn:
    """Use the already bundled game-HUD ONNX exports on CPU."""
    def __init__(self):
        import ast
        import onnxruntime as ort
        self.sessions = {}
        for kind,name in [(ModelType.Compass,'compass'),(ModelType.Target,'target')]:
            opts=ort.SessionOptions()
            # Saved game-HUD benchmark: four compass workers, two target;
            # stop idle spinning so concurrent sessions/game can schedule.
            opts.intra_op_num_threads=4 if kind==ModelType.Compass else 2
            opts.inter_op_num_threads=1
            opts.add_session_config_entry('session.intra_op.allow_spinning','0')
            opts.add_session_config_entry('session.inter_op.allow_spinning','0')
            net=ort.InferenceSession(f'Yolo26/{name}-model/weights/best.onnx',opts,providers=['CPUExecutionProvider'])
            labels=ast.literal_eval(net.get_modelmeta().custom_metadata_map['names'])
            self.sessions[kind]=(net,labels)

    @staticmethod
    def _compass_pair_quality(matches):
        c=next((m for m in matches if m.class_name=='compass'),None)
        n=max((m for m in matches if m.class_name in ('navpoint','navpoint-behind')),key=lambda m:m.match_pct,default=None)
        if c is None or n is None:return 0.
        cq,nq=c.bounding_quad,n.bounding_quad
        if min(cq.width,cq.height)<=0 or cq.width<=nq.width or cq.height<=nq.height:return 0.
        # The marker must be on/inside the detected compass, including its rim.
        cx=nq.left+nq.width/2;cy=nq.top+nq.height/2
        r=((cx-cq.left-cq.width/2)/(cq.width/2))**2+((cy-cq.top-cq.height/2)/(cq.height/2))**2
        return min(c.match_pct,n.match_pct) if r<=1.23 else 0.

    def _complete_compass(self, matches, image):
        """Use a same-frame color observation only inside a verified complete ring."""
        from compass_color_fallback import detect_compass_marker
        from math import hypot
        c=next((m for m in matches if m.class_name=='compass'),None)
        n=max((m for m in matches if m.class_name in ('navpoint','navpoint-behind')),key=lambda m:m.match_pct,default=None)
        if c is None:return [],False
        q=c.bounding_quad;h,w=image.shape[:2]
        if q.left<1 or q.top<1 or q.right>w-1 or q.bottom>h-1:return [],False
        color=detect_compass_marker(image,(q.left,q.top,q.right,q.bottom),c.match_pct)
        quality=self._compass_pair_quality(matches)
        if quality>=.55:
            if color is not None and n is not None:
                b=n.bounding_quad;l,t,r,bot=color.bbox
                gap=hypot((b.left+b.right-l-r)/2,(b.top+b.bottom-t-bot)/2)
                if color.class_name!=n.class_name or gap>max(4.,.12*max(q.width,q.height)):
                    # Independent detectors disagree: hold rather than choose a side.
                    return [c],True
            return matches,False
        if color is not None:
            return [c,MachLearnMatch(color.class_name,min(.79,color.confidence),Quad.from_rect(color.bbox))],False
        return matches,False

    def model_predict(self, model, image, class_name):
        from type9_current_verified_ring_candidate import TYPE9_CURRENT_PROFILE,TYPE9_COMPASS_CROP,recover_type9_verified_ring,to_type9_matches
        type9_one_pass=(model==ModelType.Compass and not class_name and image is not None
                        and image.shape==(640,564,3) and getattr(image.dtype,'name',None)=='uint8'
                        and getattr(self,'_type9_sc_candidate_enabled',False) is True
                        and getattr(self,'_hud_profile_id',None)==TYPE9_CURRENT_PROFILE
                        and getattr(self,'_hud_crop_rect',())==TYPE9_COMPASS_CROP)
        if type9_one_pass:
            # Exact current design crop, not a prior-frame ROI. All outputs return
            # to full compass coordinates before the existing independent checks.
            l,t,r,b=30,30,534,610
            raw=self._predict(model,image[t:b,l:r],class_name)
            for m in raw:
                q=m.bounding_quad
                m.bounding_quad=Quad.from_rect([q.left+l,q.top+t,q.right+l,q.bottom+t])
        else:
            raw=self._predict(model,image,class_name)
        if model!=ModelType.Compass or class_name or image is None or image.size==0:return raw
        h,w=image.shape[:2]
        c=next((m for m in raw if m.class_name=='compass' and m.match_pct>=.55),None)
        if c is not None:
            self._compass_roi=(image.shape,c.bounding_quad)
        matches,conflict=self._complete_compass(raw,image)
        quality=self._compass_pair_quality(matches)
        if conflict or quality>=.55:return matches
        # Type-6 center is a distinct, exact verified cockpit profile.
        # Missing YOLO ring may only recover via current unique template and
        # independently agreeing cyan marker; never use historical position.
        from type6_center_ring_candidate import TYPE6_PROFILE,load_template,to_matches
        from type6_weak_ring_candidate import recover_center_ring_v2 as recover_center_ring
        if getattr(self,'_hud_profile_id',None)==TYPE6_PROFILE:
            try:
                if not hasattr(self,'_type6_ring_template'):self._type6_ring_template=load_template()
                recovered=recover_center_ring(image,raw,self._type6_ring_template,
                    profile_id=self._hud_profile_id,crop_rect=getattr(self,'_hud_crop_rect',()),
                    independent_conflict=conflict)
                if recovered is not None:return to_matches(recovered)
            except (ValueError,OSError,TypeError):
                # Invalid template/profile is not steering evidence.
                pass
        # Type9 recovery is only for the exact current bounded local-station SC
        # attempt, with no established raw ring and no independent conflict.
        if type9_one_pass:
            try:
                if not hasattr(self,'_type9_ring_template'):self._type9_ring_template=load_template()
                recovered=recover_type9_verified_ring(image,raw,self._type9_ring_template,
                    profile_id=self._hud_profile_id,crop_rect=self._hud_crop_rect,
                    independent_conflict=conflict)
                if recovered is not None:return to_type9_matches(recovered)
            except (ValueError,OSError,TypeError):
                pass
            # A gated frame with no validated pair is invalid. Never spend a
            # second inference on it or return a sub-threshold steering pair.
            return []
        # One same-frame second-scale attempt from a previously confirmed compass.
        saved=getattr(self,'_compass_roi',None)
        if saved is None or saved[0]!=image.shape:return matches
        q=saved[1];pad=max(q.width,q.height)*.8
        l,t=max(0,int(q.left-pad)),max(0,int(q.top-pad))
        r,b=min(w,int(q.right+pad+1)),min(h,int(q.bottom+pad+1))
        if (r-l)*(b-t)>=.85*w*h or r<=l or b<=t:return matches
        alt=self._predict(model,image[t:b,l:r],class_name)
        for m in alt:
            q2=m.bounding_quad
            m.bounding_quad=Quad.from_rect([q2.left+l,q2.top+t,q2.right+l,q2.bottom+t])
        alt,conflict=self._complete_compass(alt,image)
        if conflict:return alt
        return alt if self._compass_pair_quality(alt)>max(.55,quality) else matches

    def _predict(self, model, image, class_name):
        import numpy as np
        if image is None or image.size == 0:
            return []
        h,w=image.shape[:2]
        net,labels=self.sessions[model]
        scale=min(640/h,640/w)
        resized=cv2.resize(image,(round(w*scale),round(h*scale)))
        pad=np.full((640,640,3),114,dtype=np.uint8)
        y,x=(640-resized.shape[0])//2,(640-resized.shape[1])//2
        pad[y:y+resized.shape[0],x:x+resized.shape[1]]=resized
        # Pad is already 640x640 uint8 BGR. Double scalar then float32
        # matches OpenCV blobFromImage exactly for all 256 input intensities.
        blob=np.empty((1,3,640,640),dtype=np.float32)
        np.multiply(pad[:,:,::-1].transpose(2,0,1),np.float64(1/255),out=blob[0],casting='unsafe')
        rows=net.run(None,{net.get_inputs()[0].name:blob})[0][0]
        best={}
        for r in rows:
            if not np.isfinite(r).all() or r[4]<.45:
                continue
            name=labels.get(int(r[5]))
            if not name or (class_name and name!=class_name):
                continue
            if name in best and best[name].match_pct >= float(r[4]):
                continue
            a,b,c,d=(float(v) for v in r[:4])
            rect=[max(0,min(w,(a-x)/scale)),max(0,min(h,(b-y)/scale)),max(0,min(w,(c-x)/scale)),max(0,min(h,(d-y)/scale))]
            if rect[2]<=rect[0] or rect[3]<=rect[1]:
                continue
            best[name]=MachLearnMatch(name,float(r[4]),Quad.from_rect(rect))
        return list(best.values())

