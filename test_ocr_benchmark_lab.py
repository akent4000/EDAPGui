import math
import unittest
import cv2
import numpy as np
from ocr_benchmark_lab import *

class OCRBenchmarkTests(unittest.TestCase):
    def test_manifest_unique(self):
        f=manifest(); self.assertEqual(len(f),23);self.assertEqual(len(f),len({x.id for x in f}))
    @unittest.skip('Private captured gameplay frame intentionally excluded from public checkout')
    def test_real_navigation_crop(self):
        f=manifest()[0];v=views(f,load_frame(f));self.assertEqual(set(v),{"current","unrectified","alternate"}); self.assertEqual(v["current"].shape[1],615);self.assertEqual(v["alternate"].shape[1],1230)
    def test_blank_or_wrong_geometry_rejected(self):
        for img in (np.zeros((1600,2560,3),np.uint8),np.zeros((1080,1920,3),np.uint8)):
            with self.assertRaises(ValueError):views(manifest()[0],img)
    def test_manifest_rejects_external(self):
        with self.assertRaises(ValueError):load_frame(Field("bad","../external","nav_row",None,"foo"))
    def test_exact_marked_names(self):
        f=manifest()[1]; self.assertTrue(score(f,nav.Text("< "+TARGET+" >",.99))["accepted_correct"]);self.assertFalse(score(f,nav.Text("Havillands Inheritance",.99))["correct"])
    def test_confidence_not_accuracy(self):
        f=manifest()[1];self.assertTrue(score(f,nav.Text(TARGET,.5))["correct"]);self.assertFalse(score(f,nav.Text(TARGET,.5))["accepted_correct"]);self.assertTrue(score(f,nav.Text("Wrong",.99))["accepted_wrong"])
    def test_quote_exact(self):
        f=manifest()[-1];good=service.REFUEL_LABEL+"224 KP.";self.assertTrue(score(f,nav.Text(good,.9))["accepted_correct"]);self.assertFalse(score(f,nav.Text(service.REFUEL_LABEL+"224 ARX",.99))["correct"])
    def test_pad_exact(self):
        f=next(x for x in manifest() if x.id=="adc_pad");txt="\u0421\u043b\u0435\u0434\u0443\u0439\u0442\u0435 \u043a \u043f\u043b\u043e\u0449\u0430\u0434\u043a\u0435 2 - 9:12"
        self.assertTrue(score(f,nav.Text(txt,.99))["accepted_correct"]);self.assertFalse(score(f,nav.Text("2",.99))["correct"])
    def test_pipeline_min_score(self):
        self.assertEqual(convert_pipeline([{"rec_texts":["a","b"],"rec_scores":[.9,.8]}]),nav.Text("a b",.8));self.assertEqual(convert_pipeline([{"rec_texts":["a"],"rec_scores":[math.nan]}]),nav.Text("",0.))
    def test_summary_separates_variants(self):
        r=[dict(group="g",variant="a",correct=True,accepted_correct=False,accepted_wrong=False,elapsed_ms=1.),dict(group="g",variant="b",correct=False,accepted_correct=False,accepted_wrong=True,elapsed_ms=2.)];s=summarize(r);self.assertEqual(s["all"]["a"]["correct"],1);self.assertEqual(s["g"]["b"]["accepted_wrong"],1)

if __name__=="__main__":unittest.main()
