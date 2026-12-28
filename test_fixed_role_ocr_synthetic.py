"""Synthetic only. No local model, captures or game input."""
import unittest,threading
from concurrent.futures import ThreadPoolExecutor
import numpy as np
from fixed_role_ocr_candidate import ParallelTwo,FixedRoleReader,OCRFailure,grouped
from trade_dialog_recognition import Text

def images():return [np.full((12+i,30+i*3,3),i+1,np.uint8) for i in range(7)]

class Predictor:
    def __init__(self,mode='ok'):self.mode=mode;self.calls=0
    def predict(self,ims,batch_size):
        self.calls+=1
        rows=[{'input_img':im.copy(),'rec_text':str(int(im[0,0,0])),'rec_score':.99} for im in ims]
        if self.mode=='partial':return rows[:-1]
        if self.mode=='wrong_pixels':rows[0]['input_img'][0,0,0]^=1
        if self.mode=='invalid_score':rows[0]['rec_score']=float('nan')
        if self.mode=='reverse':rows.reverse()
        return rows

class Tests(unittest.TestCase):
    def test_order_and_exact_confidence(self):
        ims=images();a,b=Predictor(),Predictor();p=ParallelTwo(a,b)
        try:
            self.assertEqual(p(ims),[Text(str(i+1),.99) for i in range(len(ims))]);self.assertEqual((a.calls,b.calls),(4,3))
        finally:p.close()
        with self.assertRaises(OCRFailure):p(ims)
        with self.assertRaises(OCRFailure):ParallelTwo(a,a)
    def test_partial_or_misaligned_never_yields_result(self):
        for mode in ('partial','wrong_pixels','invalid_score'):
            p=ParallelTwo(Predictor(mode),Predictor())
            try:
                with self.assertRaises(OCRFailure):p(images())
            finally:p.close()
        with self.assertRaises(OCRFailure):grouped(Predictor('reverse'),images(),'mixed')
    def test_lazy_exact_role_binding_and_no_partial_reuse(self):
        ims=images();calls=[]
        def runner(xs):calls.append(1);return grouped(Predictor(),xs,'single')
        r=FixedRoleReader(ims,runner);self.assertEqual(calls,[])
        for i,im in enumerate(ims):self.assertEqual(r(im),Text(str(i+1),.99))
        self.assertTrue(r.complete);self.assertEqual(calls,[1])
        r=FixedRoleReader(ims,runner);self.assertEqual(r(ims[0]),Text('1',.99));mutated=ims[1].copy();mutated[0,0,0]^=1
        with self.assertRaises(OCRFailure):r(mutated)
        self.assertFalse(r.complete)
        with self.assertRaises(OCRFailure):r(ims[1])
    def test_no_parallel_reentrance(self):
        started=threading.Event();release=threading.Event()
        class Blocking(Predictor):
            def predict(self,ims,batch_size):started.set();release.wait(3);return super().predict(ims,batch_size)
        p=ParallelTwo(Blocking(),Predictor())
        try:
            with ThreadPoolExecutor(max_workers=1) as outer:
                job=outer.submit(p,images());self.assertTrue(started.wait(1))
                try:
                    with self.assertRaises(OCRFailure):p(images())
                finally:release.set()
                self.assertEqual(len(job.result()),7)
        finally:p.close()

if __name__=='__main__':unittest.main()
