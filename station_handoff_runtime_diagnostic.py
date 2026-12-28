"""Offline diagnostic for stale loaded station-handoff implementation.

Reads only a supplied saved log and source mtimes. A new source file after
startup plus an old output signature suggests outdated loaded code; it cannot
prove process import state. Never restart, issue game input, edit production,
or downgrade safety/freshness checks. A stopped lease is final for that run.
"""
from dataclasses import dataclass
from datetime import datetime
import re

START=re.compile(r'^(\d\d:\d\d:\d\d\.\d+) INFO\s+Starting ED Autopilot',re.M)
STOP=re.compile(r'^(\d\d:\d\d:\d\d\.\d+) INFO\s+Realtime smooth: lease stopped$',re.M)
RESULT=re.compile(r'^(\d\d:\d\d:\d\d\.\d+) INFO\s+Local station alignment stopped: (.*?); after release: (\w+)\s*(.*?); no automatic retry$',re.M)

@dataclass(frozen=True)
class RuntimeDiagnosis:
    kind:str
    startup_local:str|None
    source_newer_than_start:bool
    post_release_seconds:float|None
    reason:str
    evidence:str
    auto_restart:bool=False
    authorizes_input:bool=False


def tod(s):
    dt=datetime.strptime(s,'%H:%M:%S.%f');return dt.hour*3600+dt.minute*60+dt.second+dt.microsecond/1e6


def classify(saved_log,*,source_local_mtime_tod):
    starts=list(START.finditer(saved_log));stops=list(STOP.finditer(saved_log));results=list(RESULT.finditer(saved_log))
    if not starts or not stops or not results:return RuntimeDiagnosis('insufficient_log_evidence',None,False,None,'', 'no complete saved log signature')
    # Within one saved log/day; refuse midnight ordering ambiguity rather than
    # assume a date. Source mtimes supplied using same wall clock/day.
    start=starts[-1].group(1);last=results[-1];stamp,reason,kind,detail=last.groups()
    same=[s for s in stops if starts[-1].end()<s.start()<last.start()]
    if not same:return RuntimeDiagnosis('insufficient_log_evidence',start,False,None,reason,'stop precedes latest startup or absent')
    elapsed=tod(stamp)-tod(same[-1].group(1));start_s=tod(start);result_s=tod(stamp)
    if not 0<=start_s<=result_s<=86400 or elapsed<0:return RuntimeDiagnosis('ambiguous_wall_clock_order',start,False,None,reason,'cross-day or clock discontinuity; do not infer')
    newer=start_s<source_local_mtime_tod<=result_s
    transient=reason in ('Status.json changed while reading','Status.json incomplete during recent write')
    quick_signature=elapsed<.5 and kind=='align' and not detail.strip()
    if newer and transient and quick_signature:
        return RuntimeDiagnosis('loaded_version_mismatch_likely',start,True,elapsed,reason,'source modified after logged start; old quick-probe align with empty reason after transient leaves no native handoff evidence')
    if transient and quick_signature:
        return RuntimeDiagnosis('quick_probe_signature_unexplained',start,newer,elapsed,reason,'loaded source provenance not established')
    if kind=='align' and 'not observed during bounded' in detail:
        return RuntimeDiagnosis('bounded_probe_no_handoff',start,newer,elapsed,reason,'post-release reconciliation did not confirm SCA')
    return RuntimeDiagnosis('other_stop_signature',start,newer,elapsed,reason,'read-only review; no restart authorized')
