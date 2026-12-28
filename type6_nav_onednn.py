"""Opt-in isolated FULL det+rec oneDNN reader for Type6 nav OCR.
No game capture, control, model download, global OCR config change, or
automatic fallback to direct recognition. Caller runs in isolated process;
native failure or wrong evidence blocks subsequent action.
"""
from pathlib import Path
import math
import cv2,numpy as np

DET='PP-OCRv5_mobile_det';REC='cyrillic_PP-OCRv5_mobile_rec'

class FullOneDNNReader:
    def __init__(self,pipeline):self.pipeline=pipeline
    def image_ocr(self,img,name=None):
        # Only bounded calibrated single-field crops, never whole screen.
        if not isinstance(img,np.ndarray) or img.dtype!=np.uint8 or img.ndim!=3 or img.shape[2]!=4 or not 1<=img.shape[0]<=256 or not 1<=img.shape[1]<=2048 or img.shape[0]*img.shape[1]>250000:return None,None
        try:
            values=self.pipeline.predict(cv2.cvtColor(img,cv2.COLOR_BGRA2BGR))
            if not isinstance(values,list) or len(values)!=1:return None,None
            v=values[0];texts=list(v.get('rec_texts',[]));scores=list(v.get('rec_scores',[]))
            if len(texts)!=len(scores) or not texts or not all(isinstance(t,str) and t for t in texts):return None,None
            numeric=[float(x) for x in scores]
            if not all(math.isfinite(x) and 0<=x<=1 for x in numeric):return None,None
            return [{'rec_scores':numeric}],texts
        except (ValueError,TypeError,AttributeError,RuntimeError,cv2.error):return None,None

def create_reader():
    base=Path.home()/'.paddlex'/'official_models'
    det,rec=base/DET,base/REC
    if not all((p/'inference.pdiparams').is_file() and (p/'inference.json').is_file() for p in (det,rec)):
        raise FileNotFoundError('verified local cached OCR model files required; no download')
    from paddleocr import PaddleOCR
    return FullOneDNNReader(PaddleOCR(text_detection_model_name=DET,text_detection_model_dir=str(det),
        text_recognition_model_name=REC,text_recognition_model_dir=str(rec),
        use_doc_orientation_classify=False,use_doc_unwarping=False,use_textline_orientation=False,
        device='cpu',enable_mkldnn=True))
