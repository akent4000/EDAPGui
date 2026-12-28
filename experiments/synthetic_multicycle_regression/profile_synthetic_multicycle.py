"""Profile the public synthetic multicycle harness only, never gameplay."""
import argparse
import cProfile
import json
import pstats
from statistics import median
import time
from pathlib import Path
import synthetic_multicycle_sim as sim

def ms(start,end):
    return round((end-start)/1_000_000,4)

def one(cycles):
    elapsed=time.perf_counter_ns()
    cpu=time.process_time_ns()
    s=sim.Simulator(cycles)
    starts=(time.perf_counter_ns(),time.process_time_ns())
    init=(ms(elapsed,starts[0]),ms(cpu,starts[1]))
    rows=[]
    for n in range(2*cycles):
        a,b=time.perf_counter_ns(),time.process_time_ns()
        assert s.leg(),s.stopped
        rows.append((ms(a,time.perf_counter_ns()),ms(b,time.process_time_ns())))
    a,b=time.perf_counter_ns(),time.process_time_ns()
    r=s.report()
    report=(ms(a,time.perf_counter_ns()),ms(b,time.process_time_ns()))
    assert r["synthetic_only"] and not r["authorizes_input"] and not r["automatic_resume"]
    assert r["effect_count"]==r["unique_effects"]==r["confirmed_trades"]==2*cycles
    return dict(total=(ms(elapsed,time.perf_counter_ns()),ms(cpu,time.process_time_ns())),
                init=init,report=report,legs=rows,virtual_seconds=r["simulated_seconds"])

def pair_summary(rows):
    # Windows process CPU accounting can be coarse (~15.625 ms here).
    # Average the observed CPU deltas across repeated legs instead of treating
    # zero-resolution individual samples as real zero CPU consumption.
    return [round(median(r[0] for r in rows),4),
            round(sum(r[1] for r in rows)/len(rows),4)]

def timings(repeats):
    sim.simulate(2) # warm imports, ordinary fixture path
    table=[]
    # Interleave sizes to reduce systematic warmup / concurrent load drift.
    by_cycles={c:[] for c in range(1,sim.MAX_CYCLES+1)}
    base=list(by_cycles)
    for rep in range(repeats):
        shift=rep%len(base)
        order=base[shift:]+base[:shift]
        if rep%2:order.reverse()
        for cycles in order:by_cycles[cycles].append(one(cycles))
    for cycles,runs in by_cycles.items():
        table.append(dict(cycles=cycles,virtual_seconds=runs[0]["virtual_seconds"],
            total_ms_elapsed_cpu=pair_summary([r["total"] for r in runs]),
            total_elapsed_min_max_ms=[min(r["total"][0] for r in runs),max(r["total"][0] for r in runs)],
            init_ms_elapsed_cpu=pair_summary([r["init"] for r in runs]),
            report_ms_elapsed_cpu=pair_summary([r["report"] for r in runs]),
            per_leg_ms_elapsed_cpu=[pair_summary([r["legs"][i] for r in runs]) for i in range(2*cycles)]))
    return table

def profile(repeats):
    # cProfile numbers are intentionally separate from nonprofiled measurements.
    pr=cProfile.Profile()
    pr.enable()
    for _ in range(repeats):
        sim.simulate(sim.MAX_CYCLES)
    pr.disable()
    stats=pstats.Stats(pr)
    # No absolute local paths in output.
    rows=[]
    for (file,line,name),(primitive,calls,own,cumulative,_) in stats.stats.items():
        rows.append(dict(file=Path(file).name,line=line,name=name,primitive=primitive,calls=calls,
                         own_ms=round(1000*own,4),cumulative_ms=round(1000*cumulative,4)))
    return dict(profiled_total_ms=round(stats.total_tt*1000,4),
            top_cumulative=sorted(rows,key=lambda x:x["cumulative_ms"],reverse=True)[:30],
            top_own=sorted(rows,key=lambda x:x["own_ms"],reverse=True)[:30])

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats",type=int,default=5)
    parser.add_argument("--profile-repeats",type=int,default=3)
    args=parser.parse_args()
    if not 1<=args.repeats<=20 or not 1<=args.profile_repeats<=10:
        parser.error("bounded synthetic profiling repeats")
    print(json.dumps(dict(synthetic_only=True,
        interpretation="pairs are median elapsed ms / mean process CPU ms across repeated runs; virtual seconds are fixture inputs; Windows process CPU deltas may be coarse",
        repeats=args.repeats,table=timings(args.repeats),profile_repeats=args.profile_repeats,
        profile=profile(args.profile_repeats)),sort_keys=True,indent=2))
if __name__=="__main__":
    main()
