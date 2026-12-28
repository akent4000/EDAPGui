"""Pure orchestration for a bounded 1–2 hop Elite Dangerous game task.

No capture, input, persistence or network of its own. Every game operation and

checkpoint is supplied by the UI owner. No retry or automatic resume.

"""

from dataclasses import dataclass,replace,asdict

from math import isfinite

from jump_validation_lab import System,JumpGate,DISRUPTING_EVENTS

from jump_runtime_adapter import resolve_fuel_bound

from trade_snapshot_adapter import Rejected

from gated_jump_sequence import run_one_jump

@dataclass(frozen=True)

class RoutePlan:

    original: tuple

    remaining: tuple

    requested_hops: int

@dataclass(frozen=True)

class AlignmentProof:

    target: System

    observed_at: float

    aligned: bool

    unobstructed: bool

    source: str

@dataclass(frozen=True)

class ClearanceProof:

    current: System

    observed_at: float

    safe: bool

    obstructed: bool

    source: str

    reason: str=''

@dataclass(frozen=True)

class CompletedLeg:

    origin: System

    target: System

    journal_event: str

    journal_time: int

    cursor: object

@dataclass(frozen=True)

class SequenceReport:

    status: str

    reason: str

    route: tuple

    requested_hops: int

    attempted_hops: int

    completed: tuple

    pending: tuple

    uncertain_target: System | None=None

    observed_unconfirmed_arrival: str | None=None

    cursor: object=None

    def to_dict(self):

        """JSON-safe exact report, not a resumption token or new authorization."""

        return {'schema_version':1,**asdict(self),'automatic_resume':False}



def select_remaining_route(evidence,requested_hops=2):

    """Locate current exact address/name in raw NavRoute, preserve its prefix."""

    if type(requested_hops) is not int or requested_hops not in (1,2):raise Rejected('requested hops must be 1 or 2')

    obs=evidence.observation;raw=tuple(obs.route)

    if not evidence.ready_baseline:raise Rejected('initial evidence baseline not ready')

    if len(raw)<2 or any(not isinstance(s,System) for s in raw) or len({s.address for s in raw})!=len(raw):raise Rejected('invalid raw route')

    matches=[i for i,s in enumerate(raw) if s==obs.current]

    if len(matches)!=1:raise Rejected('current exact system absent/ambiguous in route')

    remaining=raw[matches[0]:]

    if not 2<=len(remaining)<=3:raise Rejected('remaining route must contain 1–2 hops')

    if obs.target!=remaining[1]:raise Rejected('selected target disagrees with remaining route')

    if requested_hops>len(remaining)-1:raise Rejected('requested hops exceed plotted remaining route')

    return RoutePlan(raw,remaining,requested_hops)



def _contiguous(previous,batch):

    if batch.capped:raise Rejected('capped journal batch')

    seq=previous.sequence;file=previous.file;offset=previous.offset

    for r in batch.records:

        if r.sequence!=seq+1 or r.file<file or (r.file==file and r.offset<offset):raise Rejected('journal cursor discontinuity')

        seq=r.sequence;file=r.file;offset=r.offset+1

    c=batch.cursor

    if c.sequence!=seq or c.file<file or (c.file==file and c.offset<offset):raise Rejected('journal cursor mismatch')

    if not batch.records and c.file==previous.file and c!=previous:raise Rejected('unexplained journal cursor movement')



def _proof_is_fresh(proof,now):

    return isinstance(proof.observed_at,(int,float)) and isfinite(proof.observed_at) and 0<=now-proof.observed_at<=.5 and isinstance(proof.source,str) and bool(proof.source.strip())



def normalize_route_evidence(plan,evidence,gate):
    """Normalize only an exact original NavRoute suffix for JumpGate.

    In-flight prefix advance/clear is allowed only for a matching authorized
    StartJump (or existing started/arrived gate); the gate still verifies the
    exact journal sequence. No unrelated route can be silently truncated.
    """
    o=evidence.observation;raw=tuple(o.route)
    indices={system:i for i,system in enumerate(plan.original)}
    origin_idx=indices[plan.remaining[0]];idx=indices.get(o.current)
    if idx is None or idx<origin_idx:raise Rejected('wrong current system')
    def expected_start(record):
        data=record.data
        if data.get('event')!='StartJump' or data.get('JumpType')!='Hyperspace' or data.get('Taxi') or data.get('Multicrew'):return False
        try:return System.from_event(data)==gate.expected
        except ValueError:return False
    moving=gate.state in ('started','arrived') or (gate.state=='armed' and any(expected_start(r) for r in evidence.batch.records))
    if not raw:
        in_final=(gate.index==len(plan.remaining)-2 and moving) or (o.current==plan.remaining[-1] and gate.state in ('arrived','complete'))
        if not in_final:raise Rejected('route cleared early')
        normalized=()
    else:
        starts=[i for i in range(len(plan.original)) if raw==plan.original[i:]]
        if len(starts)!=1:raise Rejected('raw route changed')
        if starts[0]>idx+(1 if moving else 0):raise Rejected('route prefix advanced unexpectedly')
        normalized=plan.remaining[max(0,starts[0]-origin_idx):]
    return replace(evidence,observation=replace(o,route=normalized))


def validate_unarmed_batch(previous,evidence,expected_target):
    """No hidden travel or replot between preflight and a new authorization."""
    _contiguous(previous,evidence.batch)
    if evidence.batch.pending_line:raise Rejected('pending journal line before new action')
    for r in evidence.batch.records:
        event=r.data.get('event')
        if event in DISRUPTING_EVENTS or event in ('StartJump','FSDJump','NavRoute','NavRouteClear'):
            raise Rejected('unexpected event before jump:'+str(event))
        if event=='FSDTarget':
            try:target=System.from_event(r.data,'Name')
            except ValueError:raise Rejected('invalid FSDTarget')
            if target!=expected_target:raise Rejected('target changed before jump')


def run_sequence(initial,*,requested_hops,poll,align,clearance,active,jump_once,throttle_max,throttle_zero,monotonic,wall_time,sleep,checkpoint=lambda r:None,log=lambda s:None,leg_runner=run_one_jump):

    """Owner-supplied callbacks only; no automatic retry.

    poll(cursor)->Evidence (contiguous raw batch, fresh snapshot)

    align(expected, evidence)->AlignmentProof (no jump)

    clearance(arrived, evidence)->ClearanceProof (verified post-arrival star

      clearance, may decline; no jump or blind maneuver)

    checkpoint(SequenceReport.to_dict()) persists/report progress, never resumes.

    Caller must enforce focus/context and release its own movement commands.

    """

    plan=select_remaining_route(initial,requested_hops)

    fuel=resolve_fuel_bound(initial.loadout)

    gate=JumpGate(plan.remaining,max_fuel_per_jump=fuel.value)

    cursor=initial.cursor;last=initial;completed=[];attempts=0;observed_arrival=None

    attempted_target=None

    def report(status,reason=''):

        pending=tuple(plan.remaining[len(completed)+1:])

        uncertain=attempted_target if attempts>len(completed) else None

        return SequenceReport(status,reason,plan.remaining,plan.requested_hops,attempts,tuple(completed),pending,uncertain,observed_arrival,cursor)

    def save(status,reason=''):

        r=report(status,reason);checkpoint(r.to_dict());return r

    def ensure_active():

        if not active():raise Rejected('context_changed')

    def normalize(e):
        return normalize_route_evidence(plan,e,gate)

    def next_evidence(expected_cursor):

        nonlocal cursor,last,observed_arrival

        ensure_active()

        if expected_cursor!=cursor:raise Rejected('orchestrator journal cursor disagreement')

        e=poll(expected_cursor)

        _contiguous(expected_cursor,e.batch)

        if e.loadout!=initial.loadout:raise Rejected('ship/loadout changed')

        e=normalize(e)

        if e.observation.foreground is not True:raise Rejected('foreground lost')

        for r in e.batch.records:

            if r.data.get('event')=='FSDJump':

                try:destination=System.from_event(r.data)

                except ValueError:raise Rejected('invalid arrival record')

                if destination==gate.expected:observed_arrival=r.identity

        cursor=e.cursor;last=e

        return e

    def outside_jump(e,expected_target,*,final=False):

        """No uncommanded travel or route changes while aligning/clearing."""

        for r in e.batch.records:

            event=r.data.get('event')

            if event in DISRUPTING_EVENTS or event in ('StartJump','FSDJump','NavRoute') or (event=='NavRouteClear' and not final):

                raise Rejected('unexpected event outside commanded jump:'+str(event))

            if event=='FSDTarget':

                try:target=System.from_event(r.data,'Name')

                except ValueError:raise Rejected('invalid FSDTarget')

                if target!=expected_target:raise Rejected('target changed outside commanded jump')

        if e.batch.pending_line:raise Rejected('pending journal line before new action')

        if gate.cursor is not None and gate.state=='ready':

            result=gate.ingest(e.batch,now=monotonic(),wall_time=wall_time())

            if result.status=='failed':raise Rejected(result.reason)

    def preflight(e):

        if not e.ready_baseline:raise Rejected('preflight evidence not ready')

        if e.observation.current!=plan.remaining[gate.index] or e.observation.target!=gate.expected:raise Rejected('preflight exact current/target changed')

        fault=gate._basic(e.observation,pre=True)

        if fault:raise Rejected(fault)

    def issued():

        nonlocal attempts,attempted_target,observed_arrival

        ensure_active();attempted_target=gate.expected;observed_arrival=None;attempts+=1

        # Mark intent first. If callback throws, physical arrival remains uncertain;

        # never issue another jump after this task's failure.

        save('jump_requested')

        jump_once()

    try:

        last=normalize(initial);preflight(last);save('validated')

        while len(completed)<plan.requested_hops:

            ensure_active();expected=gate.expected;origin=plan.remaining[gate.index]

            # Explicit, fresh HUD proof supplied by caller; no jump in align.

            proof=align(expected,last)

            if not isinstance(proof,AlignmentProof) or proof.target!=expected or proof.aligned is not True or proof.unobstructed is not True or not _proof_is_fresh(proof,monotonic()):raise Rejected('alignment proof missing, obstructed or stale')

            e=next_evidence(cursor);outside_jump(e,expected);preflight(e)

            if not _proof_is_fresh(proof,monotonic()):raise Rejected('alignment proof expired while reading evidence')

            obs=replace(e.observation,aligned=True,unobstructed=True)

            arrival_records=[]

            def poll_leg(c):

                value=next_evidence(c)

                for r in value.batch.records:

                    if r.data.get('event')=='FSDJump':arrival_records.append(r)

                return value.batch,value.observation

            result=leg_runner(gate,obs,cursor,poll=poll_leg,active=active,jump_once=issued,throttle_max=throttle_max,throttle_zero=throttle_zero,monotonic=monotonic,wall_time=wall_time,sleep=sleep,log=log)

            if not result.success:raise Rejected('leg stopped: '+result.reason)

            if gate.index!=len(completed)+1 or gate.cursor!=cursor or gate.state not in ('ready','complete') or len(arrival_records)!=1 or System.from_event(arrival_records[0].data)!=expected:

                raise Rejected('leg success missing exact arrival evidence')

            record=arrival_records[0];completed.append(CompletedLeg(origin,expected,record.identity,record.time,cursor))

            observed_arrival=None;attempted_target=None;save('arrival_confirmed')

            # Runner has already confirmed FSD cooldown and zero throttle;

            # settle before fresh clearance proof. No blind post-arrival turn.

            sleep(.25);ensure_active()

            e=next_evidence(cursor);outside_jump(e,gate.expected,final=gate.state=='complete')

            if e.observation.current!=expected:raise Rejected('post-arrival current system changed')

            fault=gate._basic(e.observation,pre=False)

            if fault:raise Rejected('post-arrival '+fault)

            clear=clearance(expected,e)

            if not isinstance(clear,ClearanceProof) or clear.current!=expected or clear.safe is not True or clear.obstructed is not False or not _proof_is_fresh(clear,monotonic()):

                raise Rejected('post-arrival clearance unverified or obstructed'+(': '+clear.reason if isinstance(clear,ClearanceProof) and clear.reason else ''))

            e=next_evidence(cursor);outside_jump(e,gate.expected,final=gate.state=='complete')

            if e.observation.current!=expected or not _proof_is_fresh(clear,monotonic()):raise Rejected('post-arrival clearance expired/changed')

            fault=gate._basic(e.observation,pre=False)

            if fault:raise Rejected('post-clearance '+fault)

            if gate.state=='ready':preflight(e)

            save('clearance_confirmed')

        return save('complete','requested hop count confirmed; no further jump requested')

    except Exception as exc:

        r=report('uncertain' if attempts>len(completed) else 'blocked',str(exc))

        # Report precise progress even if checkpoint persistence itself failed.

        try:checkpoint(r.to_dict())

        except Exception:pass

        return r
