"""Reproduce paired, exploratory ring rescue evaluation; never controls game.
Run from EDAPGui root after hud_detector_benchmark produces its baseline JSON.
"""
import json,time,cv2
from pathlib import Path
from collections import defaultdict
import numpy as np
from hud_detector_benchmark import ROOT,load_frame,score,summarize,confirm_rows,digest_bytes
from hud_ring_fallback_candidate import same_frame_recover,TYPE9_PROFILE


def main():
    from MachineLearning import RapidMachLearn,ModelType
    manifest=confirm_rows(json.loads((ROOT/'hud-detector-fixtures.json').read_text(encoding='utf-8'))['fixtures'])
    report=json.loads((ROOT/'debug-output/hud-detector-benchmark.json').read_text(encoding='utf-8'))
    baseline={r['source']:r for r in report['rows'] if r['model']=='compass' and r['method']=='current_hybrid'}
    net=RapidMachLearn()
    template_bytes=(ROOT/'templates/compass.png').read_bytes()
    template=cv2.imdecode(np.frombuffer(template_bytes,np.uint8),cv2.IMREAD_GRAYSCALE)
    output=[]
    # Paired exploratory comparison: current hybrid baseline already evaluated, re-use its exact outcome.
    for row in manifest:
        if row['model']!='compass':continue
        br=baseline[row['source']];p=br['prediction'];elapsed=0
        if p is None:
            im=load_frame(row); raw=net._predict(ModelType.Compass,im,'');_,conflict=net._complete_compass(raw,im)
            t=time.perf_counter();p=same_frame_recover(im,raw,template,calibration_profile=TYPE9_PROFILE,independent_conflict=conflict);elapsed=(time.perf_counter()-t)*1000
            if p is not None:print('RECOVERED',row['split'],row['source'],p,score(row,p),flush=True)
        output.append({**br,'method':'template_ring_candidate_exploratory','prediction':p,'candidate_extra_ms':round(elapsed,3),'latency_ms':round(br['latency_ms']+elapsed,3),**score(row,p)})
    groups=defaultdict(list)
    for r in output:
        for key in ('all','category:'+r['category'],'scene:'+r['scene']):groups[(r['split'],key)].append(r)
    result={'template_sha256':digest_bytes(template_bytes),'note':'Exploratory paired result; candidate evaluated after first holdout inspected, not independent validation. No training or live controls. Added latency estimate reuses baseline and counts fallback only, no additional model inference required if raw outputs retained. Internal hybrid second-pass conflict is not exposed and must be propagated before any integration.', 'summary':{'/'.join(k):summarize(v) for k,v in groups.items()},'rows':output}
    (ROOT/'debug-output/hud-ring-candidate-exploratory.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in result['summary'].items() if k.endswith('/all')},indent=2))

if __name__=='__main__':main()
