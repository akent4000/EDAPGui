import unittest
import numpy as np
from game_hud_diagnostic import Window,CaptureError
from realtime_region_capture import rectangle_union,capture_canvas,target_outside_influence

class RegionTest(unittest.TestCase):
    def setUp(self):
        self.w=Window(1,2,'Elite - Dangerous (CLIENT)','EliteDangerous64.exe',True,True,False,(10,20,110,100))
    def test_exact_capture(self):
        calls=[]
        def grab(box):
            calls.append(box);img=np.zeros((10,20,4),np.uint8);img[:,:,3]=255;img[1,2,:3]=42;return img
        frame,t=capture_canvas(lambda:self.w,grab,hwnd=1,shape=(80,100),origin=(10,20),rect=(2,3,22,13))
        self.assertEqual(calls,[{'left':12,'top':23,'width':20,'height':10}])
        self.assertEqual(frame.shape,(80,100,4));self.assertEqual(frame[4,4,0],42);self.assertEqual(frame[50,50,0],0)
    def test_wrong_window_no_grab(self):
        with self.assertRaises(CaptureError):
            capture_canvas(lambda:self.w,lambda b:self.fail('grab must not happen'),hwnd=4,shape=(80,100),origin=(10,20),rect=(2,3,22,13))
    def test_window_changed(self):
        from dataclasses import replace
        seq=iter([self.w,replace(self.w,foreground=False)])
        with self.assertRaises(CaptureError):capture_canvas(lambda:next(seq),lambda b:np.ones((10,20,4),np.uint8),hwnd=1,shape=(80,100),origin=(10,20),rect=(2,3,22,13))
    def test_union(self):
        self.assertEqual(rectangle_union((690,960,1254,1600),(512,240,2048,1200)),(512,240,2048,1600))
    def test_far_compass_only_but_not_near(self):
        target=(512,240,2048,1200)
        def can(yaw,pit=0,confidence=.779,z=1):
            return target_outside_influence(dict(z=z,pit=pit,yaw=yaw,confidence=confidence),target,2560,1600,57.609428,1.6)
        self.assertTrue(can(53.68,-1.74));self.assertTrue(can(-53.68,0))
        self.assertFalse(can(20));self.assertFalse(can(0));self.assertFalse(can(53.68,confidence=.3))
        self.assertTrue(can(100,z=-1))
if __name__=='__main__':unittest.main()
