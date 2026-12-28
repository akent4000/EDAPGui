import unittest
from compass_realtime_crop import expanded_compass_rect
class CropTests(unittest.TestCase):
    def test_type9_margin_covers_cut_off_rim(self):
        self.assertEqual(expanded_compass_rect([844,960,1177,1600],(1600,2560,4)),(690,960,1254,1600))
    def test_margin_clamps_to_game_frame(self):
        self.assertEqual(expanded_compass_rect([10,20,1900,1000],(1080,1920,4)),(0,20,1920,1000))
    def test_invalid_fails(self):
        with self.assertRaises(ValueError):expanded_compass_rect([-1,0,10,20],(100,100,4))
