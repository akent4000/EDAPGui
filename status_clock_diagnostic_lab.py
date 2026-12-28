"""Read-only classifier of Elite Dangerous Status-clock diagnostics in saved logs.

Does not correct time, read live Status, change freshness rules, issue control,
restart the autopilot, or infer station clearance. An apparent transient is still
blocking; later observations must pass unchanged authority/context/freshness
checks by the caller. A diagnostic pair cannot prove file identity without a
snapshot hash/mtime identifier.
"""
from dataclasses import dataclass
import math,re

# Exactly mirrors the existing station gate boundaries, not a new tolerance.
FUTURE_LIMIT=1.0
TRANSIENT_MAX=2.5
RECENT_MTIME_MIN=-.35
RECENT_MTIME_MAX=.05
LOG_RE=re.compile(r'local station Status time ahead: event-wall=([+-]\d+\.\d+)s, mtime-wall=([+-]\d+\.\d+)s')

@dataclass(frozen=True)
class ClockSample:
    event_minus_wall:float
    mtime_minus_wall:float

@dataclass(frozen=True)
class Diagnostic:
    kind:str
    event_minus_wall:float|None
    mtime_minus_wall:float|None
    event_minus_mtime:float|None
    existing_gate_disposition:str
    authorizes_input:bool=False
    automatic_retry:bool=False

@dataclass(frozen=True)
class PairDiagnostic:
    first:Diagnostic
    second:Diagnostic
    compatible_with_same_snapshot:bool
    elapsed_by_event_delta:float|None
    elapsed_by_mtime_delta:float|None
    reason:str
    fresh_snapshot_proven:bool=False
    authorizes_input:bool=False
    automatic_retry:bool=False


def parse_clock_samples(logline):
    if not isinstance(logline,str):return ()
    return tuple(ClockSample(float(a),float(b)) for a,b in LOG_RE.findall(logline))


def diagnostic(sample):
    if not isinstance(sample,ClockSample) or not all(type(v) in (float,int) and math.isfinite(v) for v in (sample.event_minus_wall,sample.mtime_minus_wall)):
        return Diagnostic('invalid_or_unreported_clock_sample',None,None,None,'blocked_unknown')
    event,mtime=sample.event_minus_wall,sample.mtime_minus_wall
    future=max(event,mtime);delta=event-mtime
    if future>TRANSIENT_MAX:
        return Diagnostic('future_timestamp_exceeds_existing_transient_bound',event,mtime,delta,'blocked')
    if future>FUTURE_LIMIT:
        if mtime>FUTURE_LIMIT:
            kind='future_file_timestamp_or_wall_clock_discontinuity'
        elif RECENT_MTIME_MIN<=mtime<=RECENT_MTIME_MAX and event>FUTURE_LIMIT:
            kind='event_timestamp_ahead_recent_file'
        else:
            kind='future_event_timestamp_file_age_uncertain'
        return Diagnostic(kind,event,mtime,delta,'transient_blocked')
    return Diagnostic('not_future_by_reported_offsets_other_checks_unknown',event,mtime,delta,'other_checks_required')


def examine_pair(first,second):
    a,b=diagnostic(first),diagnostic(second)
    if a.event_minus_wall is None or b.event_minus_wall is None:
        return PairDiagnostic(a,b,False,None,None,'missing or invalid diagnostic')
    de=a.event_minus_wall-b.event_minus_wall;dm=a.mtime_minus_wall-b.mtime_minus_wall
    # The rounded offsets both fall by elapsed wall time if the same snapshot
    # remains unchanged. This is diagnostic compatibility, NOT proven identity.
    consistent=de>=0 and dm>=0 and abs(de-dm)<=.005 and abs((a.event_minus_mtime or 0.)-(b.event_minus_mtime or 0.))<=.005
    return PairDiagnostic(a,b,consistent,de,dm,'compatible with unchanged snapshot aging; no new observation established' if consistent else 'offsets differ; snapshot identity and clock cause unknown')
