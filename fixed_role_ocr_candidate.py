"""Offline fixed-crop OCR experiment helpers. No capture, validation or authority.

Each call consumes only current immutable crops, no cache across frames.
Mixed/equal-width modes for benchmark; parallel uses independently initialized
local predictors, never shared inference concurrently. Caller owns calibration.
"""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import math,threading
import numpy as np
from trade_dialog_recognition import Text

class OCRFailure(ValueError):pass

def images_checked(images):
    if not isinstance(images,(list,tuple)) or not 1<=len(images)<=12:raise OCRFailure('invalid role crop count')
    out=[];size=0
    for im in images:
        if not isinstance(im,np.ndarray) or im.ndim!=3 or im.shape[2]!=3 or im.dtype!=np.uint8 or not im.size:raise OCRFailure('invalid role crop')
        size+=im.nbytes
        if size>2*1024*1024:raise OCRFailure('role crop byte bound exceeded')
        # Detached immutable copy, never trust mutable caller views.
        out.append(np.ascontiguousarray(im).copy())
    return out

def checked_predict(model,imgs,batch_size):
    # Compare independently retained exact BGR input against output association;
    # feed separate copies so a mutating backend cannot change the comparison.
    rows=list(model.predict([im.copy() for im in imgs],batch_size=batch_size))
    if len(rows)!=len(imgs):raise OCRFailure('partial OCR result')
    out=[]
    for r,im in zip(rows,imgs):
        pixels=r['input_img'];text=r['rec_text'];score=float(r['rec_score'])
        if not isinstance(pixels,np.ndarray) or pixels.dtype!=im.dtype or pixels.shape!=im.shape or not np.array_equal(pixels,im):raise OCRFailure('OCR role pixel association mismatch')
        if type(text) is not str or not math.isfinite(score) or not 0<=score<=1:raise OCRFailure('invalid OCR result')
        out.append(Text(text,score))
    return out

def padded_width(im):
    h,w=im.shape[:2];return min(3200,int(48*max(320/48,w/h)))

def grouped(model,images,variant):
    imgs=images_checked(images)
    if variant=='mixed':return checked_predict(model,imgs,len(imgs))
    if variant=='same_width':
        buckets=defaultdict(list)
        for i,im in enumerate(imgs):buckets[padded_width(im)].append(i)
        result={}
        for ids in buckets.values():
            for idx,answer in zip(ids,checked_predict(model,[imgs[i] for i in ids],len(ids))):result[idx]=answer
        return [result[i] for i in range(len(imgs))]
    if variant=='single':return [checked_predict(model,[im],1)[0] for im in imgs]
    raise OCRFailure('unknown OCR experiment variant')

class ParallelTwo:
    """Two independent local predictors, at most one frame batch in flight.

    Experimental only, explicit model instances from caller, no fallback on
    error, no result if partial group; fresh station should remain direct.
    """
    def __init__(self,a,b):
        if a is b:raise OCRFailure('independent predictor instances required')
        self.models=(a,b);self.lock=threading.Lock();self.pool=ThreadPoolExecutor(max_workers=2);self.closed=False

    def __call__(self,images):
        if not self.lock.acquire(False):raise OCRFailure('OCR batch already active')
        try:
            if self.closed:raise OCRFailure('OCR session closed')
            imgs=images_checked(images)
            def work(model,indices):return {i:checked_predict(model,[imgs[i]],1)[0] for i in indices}
            jobs=[self.pool.submit(work,self.models[j],list(range(j,len(imgs),2))) for j in range(2) if j<len(imgs)]
            # Always join all jobs before releasing the predictor ownership.
            result={};error=None
            for job in jobs:
                try:result.update(job.result())
                except Exception as e:error=e
            if error is not None or len(result)!=len(imgs):raise OCRFailure('parallel OCR incomplete')
            return [result[i] for i in range(len(imgs))]
        finally:self.lock.release()

    def close(self):
        with self.lock:
            if not self.closed:self.closed=True;self.pool.shutdown(wait=True)


class FixedRoleReader:
    """One observation's fixed ordered crops; lazy after first validator read.

    Intended for an already reviewed confirmation role plan. Do not preguess
    quantity zero or positive state; a quantity workflow needs a separate
    conditional total read after its independently validated quantity.
    """
    def __init__(self,images,runner):
        self.images=images_checked(images);self.runner=runner;self.answers=None;self.calls=0;self.failed=False

    @property
    def complete(self):return not self.failed and self.calls==len(self.images)

    def __call__(self,image):
        try:
            if self.failed or self.calls>=len(self.images):raise OCRFailure('fixed role reader exhausted/failed')
            expected=self.images[self.calls]
            if not isinstance(image,np.ndarray) or image.dtype!=expected.dtype or image.shape!=expected.shape or not np.array_equal(image,expected):raise OCRFailure('unexpected role/order/current pixels')
            if self.answers is None:
                answers=self.runner([im.copy() for im in self.images])
                if type(answers) is not list or len(answers)!=len(self.images) or any(type(a) is not Text or type(a.text) is not str or not math.isfinite(a.confidence) or not 0<=a.confidence<=1 for a in answers):raise OCRFailure('invalid complete role results')
                self.answers=answers
            answer=self.answers[self.calls];self.calls+=1;return answer
        except Exception:
            self.failed=True;self.answers=None;raise
