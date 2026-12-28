import unittest
import cv2
import numpy as np
from compass_color_fallback import detect_compass_marker

RING=(30,30,120,120)

def game_fixture(point=None,hollow=False):
    im=np.zeros((160,160,3),np.uint8);im[:]=(20,40,70)
    cv2.circle(im,(75,75),42,(10,100,230),2)
    if point:cv2.circle(im,point,5,(220,218,165),2 if hollow else -1,cv2.LINE_AA)
    return im

class FallbackTests(unittest.TestCase):
    def test_solid_front(self):
        r=detect_compass_marker(game_fixture((90,84)),RING,.95);self.assertIsNotNone(r);self.assertEqual(r.class_name,'navpoint')
    def test_hollow_behind(self):
        r=detect_compass_marker(game_fixture((89,89),True),RING,.95);self.assertIsNotNone(r);self.assertEqual(r.class_name,'navpoint-behind')
    def test_absent(self):self.assertIsNone(detect_compass_marker(game_fixture(),RING,.95))
    def test_outside_lamp_and_marker(self):
        im=game_fixture((80,70));cv2.rectangle(im,(125,33),(149,45),(220,218,165),-1)
        self.assertEqual(detect_compass_marker(im,RING,.95).class_name,'navpoint')
    def test_two_candidates_rejected(self):
        im=game_fixture((80,70));cv2.circle(im,(55,70),5,(220,218,165),-1,cv2.LINE_AA)
        self.assertIsNone(detect_compass_marker(im,RING,.95))
    def test_ring_clipped_rejected(self):self.assertIsNone(detect_compass_marker(game_fixture((60,65)),(0,30,80,120),.95))
    def test_confidence_too_low(self):self.assertIsNone(detect_compass_marker(game_fixture((80,70)),RING,.6))
    def test_edge(self):
        r=detect_compass_marker(game_fixture((111,75),True),RING,.95);self.assertIsNotNone(r);self.assertEqual(r.class_name,'navpoint-behind')
    def test_big_cyan_lamp_rejected(self):
        im=game_fixture();cv2.rectangle(im,(60,60),(90,80),(220,218,165),-1)
        self.assertIsNone(detect_compass_marker(im,RING,.95))
    def test_ambiguous_shape_rejected(self):
        im=game_fixture();cv2.rectangle(im,(74,74),(84,84),(220,218,165),-1)
        self.assertIsNone(detect_compass_marker(im,RING,.95))
    def test_wrong_color(self):
        im=game_fixture();cv2.circle(im,(80,80),5,(50,210,50),-1)
        self.assertIsNone(detect_compass_marker(im,RING,.95))
    def test_invalid_input(self):self.assertIsNone(detect_compass_marker(np.zeros((10,10)),RING,.95))

if __name__=='__main__':unittest.main()
