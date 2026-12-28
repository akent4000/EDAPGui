"""Synthetic concurrent writer benchmark, no live game file or process access.

A temporary JSON writer repeatedly truncates and writes two fragments with a
small artificial gap. Random balanced assignment at the same 10ms read cadence
compares current and sized readers. This is deliberately adversarial synthetic
load, not a measured real-game collision probability. Every accepted payload is
verified against its self-contained sequence/checksum; stale data is not used.
"""
import argparse,hashlib,json,random,tempfile,threading,time
from pathlib import Path
from collections import Counter
from jump_runtime_adapter import _stable_json,TransientSnapshot
from stable_status_read_candidate import stable_json_sized
from trade_snapshot_adapter import Rejected


def payload(seq):
    marker=(str(seq).zfill(8)+'_')*40
    digest=hashlib.sha256(marker.encode()).hexdigest()
    return json.dumps({'event':'Status','timestamp':'2026-12-28T01:25:00Z','Flags':150994968,'Flags2':0,'GuiFocus':0,'Destination':{'System':12,'Body':13,'Name':'Synthetic Terminal'},'seq':seq,'marker':marker,'digest':digest}).encode()


def valid(data):
    try:
        seq=data['seq'];marker=(str(seq).zfill(8)+'_')*40
        return data['event']=='Status' and type(seq) is int and data['marker']==marker and data['digest']==hashlib.sha256(marker.encode()).hexdigest()
    except (TypeError,KeyError):return False


def simulate(samples=500,writer_period=.020,fragment_gap=.001):
    if not 100<=samples<=2000 or not .005<=writer_period<=.1 or not 0<=fragment_gap<writer_period:raise ValueError('invalid synthetic simulation bounds')
    rng=random.Random(632);methods={'current':_stable_json,'sized':stable_json_sized}
    order=['current','sized']*(samples//2);rng.shuffle(order)
    results={k:Counter() for k in methods};written=[0];writer_errors=[];stop=threading.Event()
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/'Status.json';p.write_bytes(payload(0))
        def writer():
            seq=1;deadline=time.perf_counter()
            while not stop.is_set():
                b=payload(seq);cut=len(b)//2
                try:
                    with p.open('wb',buffering=0) as f:
                        f.write(b[:cut]);time.sleep(fragment_gap);f.write(b[cut:])
                    written[0]+=1;seq+=1
                except OSError as exc:writer_errors.append(type(exc).__name__)
                deadline+=writer_period
                if stop.wait(max(0,deadline-time.perf_counter())):break
        thread=threading.Thread(target=writer,daemon=True);thread.start();deadline=time.perf_counter()+.006
        try:
            for k in order:
                time.sleep(max(0,deadline-time.perf_counter()))
                deadline+=.010
                try:
                    data,_=methods[k](p)
                    results[k]['valid' if valid(data) else 'BAD_ACCEPTED']+=1
                except TransientSnapshot as exc:results[k]['transient']+=1;results[k]['transient:'+str(exc)]+=1
                except Rejected as exc:results[k]['hard_rejected']+=1;results[k]['hard:'+str(exc)]+=1
        finally:stop.set();thread.join(2)
        if thread.is_alive():raise RuntimeError('synthetic writer did not terminate')
    return {'samples_per_method':samples//2,'writer_period_ms':writer_period*1000,'fragment_gap_ms':fragment_gap*1000,'writer_completed':written[0],'writer_errors':writer_errors,'results':{k:dict(v) for k,v in results.items()}}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--samples',type=int,default=500);p.add_argument('--writer-period',type=float,default=.020);p.add_argument('--fragment-gap',type=float,default=.001);a=p.parse_args();print(json.dumps(simulate(a.samples,a.writer_period,a.fragment_gap),indent=2))
