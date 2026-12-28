import unittest,numpy as np
from type6_nav_onednn import FullOneDNNReader
class Mock:
    def __init__(self,r):self.r=r
    def predict(self,img):return self.r
class Tests(unittest.TestCase):
    def test_exact_text_scores_adapter(self):
        r=FullOneDNNReader(Mock([{'rec_texts':['A','B'],'rec_scores':[.99,.98]}]))
        self.assertEqual(r.image_ocr(np.zeros((40,200,4),np.uint8)),([{'rec_scores':[.99,.98]}],['A','B']))
    def test_bad_shape_or_scores_fail_closed(self):
        for result in ([{'rec_texts':['A'],'rec_scores':[]}],[{'rec_texts':['A'],'rec_scores':[float('nan')]}],[]):
            r=FullOneDNNReader(Mock(result));self.assertEqual(r.image_ocr(np.zeros((40,200,4),np.uint8)),(None,None))
        r=FullOneDNNReader(Mock([{'rec_texts':['A'],'rec_scores':[.99]}]));self.assertEqual(r.image_ocr(np.zeros((1600,2560,4),np.uint8)),(None,None))
if __name__=='__main__':unittest.main()
