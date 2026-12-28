"""Reproducible benchmark using only synthetic temporary JSON snapshots.

No game files, input, launch, caching or concurrent writer modification. The
stat/read interval is measured with hooks to the exact existing and candidate
read-only functions, including both fstat calls and final path.stat. Results
measure a shorter exposure window, not real-game collision probability.
"""
import argparse,json,os,random,statistics,tempfile,time,tracemalloc
from pathlib import Path
from unittest.mock import patch
from jump_runtime_adapter import _stable_json
from stable_status_read_candidate import stable_json_sized

METHODS=(('current',_stable_json),('sized',stable_json_sized))

def summary(values):
    s=sorted(values);n=len(s)
    return {'p50_ms':round(statistics.median(s),4),'p95_ms':round(s[max(0,int(n*.95)-1)],4),'p99_ms':round(s[max(0,int(n*.99)-1)],4),'max_ms':round(s[-1],4)}


def measure(samples=500):
    if not 20<=samples<=2000:raise ValueError('sample count 20..2000')
    rng=random.Random(42);report=[]
    real_fstat=os.fstat;real_stat=Path.stat
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/'Status.json'
        for padding in (100,1800):
            p.write_text(json.dumps({'event':'Status','timestamp':'2026-12-28T01:25:00Z','Flags':150994968,'Flags2':0,'GuiFocus':0,'Destination':{'System':12,'Body':13,'Name':'Test Terminal'},'padding':'x'*padding}))
            times={n:[] for n,_ in METHODS};windows={n:[] for n,_ in METHODS};peaks={}
            for n,m in METHODS:
                for _ in range(10):m(p)
            for _ in range(samples):
                order=list(METHODS);rng.shuffle(order)
                for n,m in order:
                    t=time.perf_counter_ns();m(p);times[n].append((time.perf_counter_ns()-t)/1e6)
            # Measure race exposure separately so hook overhead isn't included
            # in wall time numbers. getattr/patch overhead is shared by methods.
            marks=[]
            def fstat(fd):
                result=real_fstat(fd);marks.append(time.perf_counter_ns());return result
            def pathstat(path,*a,**kw):
                result=real_stat(path,*a,**kw)
                if path==p:marks.append(time.perf_counter_ns())
                return result
            with patch('os.fstat',new=fstat),patch.object(Path,'stat',new=pathstat):
                for _ in range(samples):
                    order=list(METHODS);rng.shuffle(order)
                    for n,m in order:
                        marks.clear();m(p)
                        if len(marks)!=3:raise AssertionError('expected two handle stats and final path stat')
                        windows[n].append((marks[-1]-marks[0])/1e6)
            for n,m in METHODS:
                tracemalloc.start();m(p);_,peaks[n]=tracemalloc.get_traced_memory();tracemalloc.stop()
            report.append({'bytes':p.stat().st_size,'samples':samples,'methods':{n:{'wall':summary(times[n]),'checked_read_window':summary(windows[n]),'python_peak_bytes':peaks[n]} for n,_ in METHODS}})
    return report

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--samples',type=int,default=300);a=p.parse_args();print(json.dumps(measure(a.samples),indent=2))
