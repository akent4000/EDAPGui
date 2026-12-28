"""Offline diagnostic adapter: selected-white REPAIR only, no input authority.

Wraps the isolated candidate without changing its visual/label/full-proof checks.
Exact caller profile and fresh context must still be independently established.
"""
import math
import cv2
import numpy as np
import type9_full_service_candidate as candidate


class _RepairLineOCR:
    def __init__(self,line):
        self.line=line
        self.calls=0

    def image_ocr(self,img,name):
        # Candidate's fixed full 2x tooltip, then unscaled hull. No rerun,
        # alternate crop or fallback. Any unknown format fails closed.
        expected=((112,720,4),(52,80,4))
        n=self.calls;self.calls+=1
        if n>=len(expected) or img.shape!=expected[n] or img.dtype!=np.uint8:
            return None,[]
        try:
            t=self.line(cv2.cvtColor(img,cv2.COLOR_BGRA2BGR))
            if not isinstance(t.text,str) or not math.isfinite(t.confidence) or not 0<=t.confidence<=1:
                return None,[]
        except Exception:
            return None,[]
        return [{'rec_scores':[float(t.confidence)]}],[t.text]


def repair_selected_white(img,profile,calibrated_profile):
    if not candidate.profile_matches(profile,calibrated_profile) or not isinstance(img,np.ndarray) or img.shape!=(1600,2560,3) or img.dtype!=np.uint8:
        return False
    orange=[candidate.ratio(img,r) for r in candidate.existing.TILES]
    white=[candidate.white_ratio(img,r) for r in candidate.existing.TILES]
    return bool([i for i in range(4) if white[i]>=.80]==[1] and orange[1]<.20
        and all(max(orange[j],white[j])<.25 for j in (0,2,3))
        and candidate.dark_icon_visible(img,1) and candidate.tooltip_visible(img,'repair'))


class RepairOnlyDiagnostic(candidate.Type9FullProofCandidate):
    def __init__(self,*,profile,calibrated_profile,line):
        super().__init__(profile=profile,calibrated_profile=calibrated_profile)
        self.line=line

    def __call__(self,img,ocr):
        reader=_RepairLineOCR(self.line) if repair_selected_white(img,self.profile,self.calibrated_profile) else ocr
        # Parent performs all existing checks a second time; only the
        # independent visual repair selection routes recognition. No OCR
        # result-dependent fallback. Payable and other full branches unchanged.
        return super().__call__(img,reader)
