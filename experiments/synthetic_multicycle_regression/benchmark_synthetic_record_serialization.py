"""Offline synthetic serialization benchmark.

Compare a JSON-boundary Record projection to recursive dataclasses.asdict.
The pure departure reviewer, all gate checks, all defensive copies there and
the canonical JSON/hash serialization remain untouched. The baseline uses recursive asdict at the two journal JSON sites; the candidate uses the explicit projection.
The harness immediately passes these to its own JSON digest/wire step, which detaches.
"""
import argparse
import json
from statistics import median
import time
from unittest.mock import patch
import synthetic_multicycle_sim as sim

ORIGINAL=sim.asdict

def record_projection(obj):
    if type(obj) is sim.Record:
        return {"file":obj.file,"offset":obj.offset,"sequence":obj.sequence,"data":obj.data}
    return ORIGINAL(obj)

def case(cycles,*,fault=None,fault_leg=1,checkpoint_text=None,stop_after=None,candidate=False):
    a,b=time.perf_counter_ns(),time.process_time_ns()
    if not candidate:
        with patch.object(sim,"_record_json_fields",ORIGINAL):
            report=sim.simulate(cycles,fault=fault,fault_leg=fault_leg,
                checkpoint_text=checkpoint_text,stop_after=stop_after)
    else:
        report=sim.simulate(cycles,fault=fault,fault_leg=fault_leg,
                checkpoint_text=checkpoint_text,stop_after=stop_after)
    return report,((time.perf_counter_ns()-a)/1e6,(time.process_time_ns()-b)/1e6)

def parity():
    n=0
    for cycles in range(1,sim.MAX_CYCLES+1):
        expected,_=case(cycles)
        actual,_=case(cycles,candidate=True)
        assert sim.js(expected)==sim.js(actual)
        n+=1
    cycles=sim.MAX_CYCLES
    for k in (1,2,7,8,15,16):
        prefix,_=case(cycles,stop_after=k-1)
        raw=sim.js(prefix["last_completed_boundary"])
        expected,_=case(cycles,checkpoint_text=raw)
        actual,_=case(cycles,checkpoint_text=raw,candidate=True)
        assert sim.js(expected)==sim.js(actual)
        n+=1
        for f in sim.FAULTS:
            expected,_=case(cycles,fault=f,fault_leg=k)
            actual,_=case(cycles,fault=f,fault_leg=k,candidate=True)
            resumed,_=case(cycles,fault=f,fault_leg=k,checkpoint_text=raw,candidate=True)
            assert sim.js(expected)==sim.js(actual)==sim.js(resumed)
            n+=2
    # Explicit alias test: after JSON return, changing a nested record in the
    # returned snapshot or report must not mutate the source synthetic journal.
    s=sim.Simulator(1); assert s.leg()
    actual=s.snapshot(); report=s.report()
    before=sim.js(s.snapshot())
    loadout=actual["payload"]["journal"][1]["data"]
    loadout["Modules"][0]["Item"]="mutated"
    report["current_journal"][1]["data"]["Modules"][0]["Item"]="mutated_again"
    assert sim.js(s.snapshot())==before
    return n

def summary(rows):
    return dict(elapsed_median_ms=round(median(r[0] for r in rows),4),
        elapsed_min_max_ms=[round(min(r[0] for r in rows),4),round(max(r[0] for r in rows),4)],
        process_cpu_mean_ms=round(sum(r[1] for r in rows)/len(rows),4))

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats",type=int,default=12)
    args=parser.parse_args()
    if not 2<=args.repeats<=24:parser.error("bounded synthetic profiling repeats")
    checked=parity()
    table=[]
    for cycles in (2,4,8):
        baseline=[];candidate=[];paired=[]
        for rep in range(args.repeats):
            runs={}
            for use in ((False,True) if rep%2==0 else (True,False)):
                r,t=case(cycles,candidate=use)
                runs[use]=(r,t)
            assert sim.js(runs[False][0])==sim.js(runs[True][0])
            base,new=runs[False][1],runs[True][1]
            baseline.append(base);candidate.append(new);paired.append(100*(base[0]-new[0])/base[0])
        b=summary(baseline);c=summary(candidate)
        table.append(dict(cycles=cycles,baseline=b,candidate=c,
            elapsed_paired_median_reduction_pct=round(median(paired),2)))
    print(json.dumps(dict(synthetic_only=True,authorizes_input=False,automatic_resume=False,
                          comparisons_equal=checked,repeats=args.repeats,table=table),sort_keys=True,indent=2))
if __name__=="__main__":
    main()
