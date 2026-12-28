"""Synthetic-only neutral row visual/label and navigation integration tests."""
import unittest
from dataclasses import replace
from unittest.mock import Mock
import cv2
import numpy as np

from trade_dialog_recognition import Text as LineText
from station_service_runtime import frame_digest
from station_service_recognition import TILES
from type9_service_navigation import (NEUTRAL_LABEL,finite,neutral_observation)
from type9_service_neutral import recognize_neutral,SERVICES,AUTO_LAUNCH,DISEMBARK
from test_type9_service_navigation import Harness,P

def frame():
    im=np.zeros((1600,2560,3),np.uint8)
    l,t,r,b=SERVICES;im[t:b,l:r]=(0,150,240)
    for i in range(21):
        x=l+88+i*11
        im[t+16:t+21,x:x+5]=0
    return im

def exact_line(_):return LineText(NEUTRAL_LABEL,.99)

class NeutralTests(unittest.TestCase):
    def run_rec(self,im,line=exact_line,profile=P,expected=P):
        return recognize_neutral(im,line,profile=profile,calibrated_profile=expected)
    def test_exact_native_row_one_ocr_and_same_frame_proof(self):
        im=frame();seen=[]
        def line(c):
            seen.append(c.shape)
            return exact_line(c)
        proof=self.run_rec(im,line)
        self.assertIsNotNone(proof)
        self.assertEqual(seen,[(52,413,3)])
        self.assertEqual(proof.frame_sha256,frame_digest(im))
        self.assertTrue(proof.selected_verified and proof.no_quick_tile_selected)
        self.assertEqual(proof.label.text,NEUTRAL_LABEL)
        h=Harness()
        o=neutral_observation(context=h.witness(),capture_id=h.next_id(),captured_at=h.t,
                              frame_sha256=frame_digest(im),proof=proof)
        intent=h.observe(o)
        self.assertEqual(intent.direction,'up');self.assertFalse(intent.authorization)
        self.assertIsNone(intent.expected_selection)
    def test_wrong_label_low_confidence_nonfinite_and_oversized_refused(self):
        for label,score in (('Station services',.99),('Wrong row',.99),
            (NEUTRAL_LABEL,.849),(NEUTRAL_LABEL,float('nan')),(NEUTRAL_LABEL,10**10000)):
            line=Mock(return_value=LineText(label,score))
            self.assertIsNone(self.run_rec(frame(),line))
            line.assert_called_once()
    def test_old_incorrect_label_refused(self):
        wrong="\u0423\u0441\u043b\u0443\u0433\u0438 \u0441\u0442\u0430\u043d\u0446\u0438\u0438"
        self.assertIsNone(self.run_rec(frame(),lambda _:LineText(wrong,.99)))
    def test_competing_rows_and_four_quick_tiles_block_before_ocr(self):
        for rect in (AUTO_LAUNCH,DISEMBARK,*TILES):
            for color in ((0,150,240),(230,230,230)):
                im=frame();l,t,r,b=rect;im[t:b,l:r]=color
                line=Mock(side_effect=AssertionError('no OCR'))
                self.assertIsNone(self.run_rec(im,line));line.assert_not_called()
    def test_blank_or_unselected_row_and_bad_profile_block_before_ocr(self):
        for variant in ('blank','unselected','profile'):
            im=frame();l,t,r,b=SERVICES
            if variant=='blank':im[t:b,l:r]=(0,150,240)
            if variant=='unselected':im[t:b,l:r]=0
            line=Mock(side_effect=AssertionError('no OCR'))
            self.assertIsNone(self.run_rec(im,line,profile='b'*64 if variant=='profile' else P))
            line.assert_not_called()
    def test_ocr_exception_or_changed_frame_refused(self):
        im=frame()
        self.assertIsNone(self.run_rec(im,Mock(side_effect=RuntimeError('synthetic OCR failure'))))
        def mutate(_):
            im[0,0,0]=1
            return LineText(NEUTRAL_LABEL,.99)
        self.assertIsNone(self.run_rec(im,mutate))
    def test_oversized_integer_fails_closed_in_state_machine(self):
        self.assertFalse(finite(10**10000))
        h=Harness()
        self.assertIsNone(h.visit.observe(h.neutral(),10**10000))
        self.assertEqual(h.visit.phase,'failed')

if __name__=='__main__':unittest.main()
