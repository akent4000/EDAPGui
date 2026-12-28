import unittest
from dataclasses import replace
from game_hud_diagnostic import Window,validate_window,guarded_frame,parse_roi,speed_mps,diagnose,CaptureError

W=Window(11,99,"Elite - Dangerous (CLIENT)","EliteDangerous64.exe",True,True,False,(0,0,10,10))

class FakeFrame:
    shape=(10,10,4); size=400
    def max(self):return 255
    def min(self):return 0
    def __getitem__(self,key):return self

class FakeOCR:
    def image_simple_ocr(self,img,name):return {"hud-diagnostic-speed":["0 \u043c/\u0441"],"hud-diagnostic-distance":["7,4 \u043a\u043c"]}[name]

class TestCapture(unittest.TestCase):
    def test_exact_game(self):self.assertEqual(validate_window(W),{"left":0,"top":0,"width":10,"height":10})
    def test_wrong_game_or_background(self):
        for w in [replace(W,title="Notepad"),replace(W,process="other.exe"),replace(W,foreground=False),replace(W,minimized=True),replace(W,visible=False)]:
            with self.assertRaises(CaptureError):validate_window(w)
    def test_no_capture_if_background(self):
        hits=[]
        with self.assertRaises(CaptureError):guarded_frame(lambda:replace(W,foreground=False),lambda b:hits.append(b))
        self.assertEqual(hits,[])
    def test_focus_loss_during_capture(self):
        it=iter([W,replace(W,foreground=False)])
        with self.assertRaises(CaptureError):guarded_frame(lambda:next(it),lambda b:FakeFrame())
    def test_geometry_change(self):
        it=iter([W,replace(W,rect=(0,0,11,10))])
        with self.assertRaises(CaptureError):guarded_frame(lambda:next(it),lambda b:FakeFrame())
    def test_good_frame(self):self.assertEqual(guarded_frame(lambda:W,lambda b:FakeFrame())[2],W)
    def test_roi(self):
        self.assertEqual(parse_roi("target=0,0,1,1"),("target",(0,0,1,1)))
        for spec in ("arbitrary=0,0,1,1","speed=-1,0,1,1","speed=0,0,nan,1","speed=1,0,0,1"):
            with self.assertRaises(Exception):parse_roi(spec)
    def test_speed(self):
        for tokens,ex in [(["0 m/s"],0),(["2,5 \u043c/\u0441"],2.5),(["25"],None),(["1 km/s"],None),(["0 m/s","30 m/s"],None)]:self.assertEqual(speed_mps(tokens),ex)
    def test_diagnostics_are_candidates(self):
        data=diagnose(FakeOCR(),FakeFrame(),[("speed",(0,0,1,1)),("distance",(0,0,1,1))]); self.assertEqual(data["distance"]["candidate_km"],7.4); self.assertEqual(data["speed"]["candidate_mps"],0); self.assertFalse(data["speed"]["verified"])

if __name__=="__main__":unittest.main()
