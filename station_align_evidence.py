"""Read-only evidence for a selected local station in Elite Dangerous.
No capture, commands, route plotting, throttle or FSD. A journal station signal
proves name/system; the exact nonzero Body ID is bound to the selected Status
identity (FSSSignalDiscovered may not contain BodyID).
"""
from dataclasses import dataclass
from pathlib import Path
import time
from trade_snapshot_adapter import read_events,timestamp,Rejected
from jump_runtime_adapter import _latest_session_cursor,_stable_json,TransientSnapshot,MAX_TRANSIENT_FUTURE
from jump_validation_lab import System,PRE_BLOCK,UNSAFE2
from EDAP_data import FlagsInMainShip,FlagsSupercruise,Flags2FsdHyperdriveCharging,Flags2FsdScoActive,Flags2SupercruiseAssistActive

@dataclass(frozen=True)
class StationProof:
    system: System
    body: int
    name: str
    signal_type: str
    journal_event: str
    journal_time: int
    session_time: int
    location_time: int

    @property
    def identity(self):return self.system.address,self.body,self.name

@dataclass(frozen=True)
class StationStatus:
    kind: str  # align | native_sca_handoff | transient | blocked
    reason: str = ''



def _identity(destination):
    if not isinstance(destination,dict):raise Rejected('local station destination missing')
    system=destination.get('System');body=destination.get('Body');name=destination.get('Name')
    if type(system) is not int or system<=0 or type(body) is not int or body<=0 or not isinstance(name,str) or not name or name.strip()!=name:
        raise Rejected('local station identity invalid')
    return system,body,name


def _read_status(directory,identity,foreground,*,session_time,location_time):
    if foreground is not True:raise Rejected('game not foreground')
    raw,mtime=_stable_json(Path(directory)/'Status.json');wall=time.time()
    if raw.get('event')!='Status':raise Rejected('invalid Status event')
    stamp=timestamp(raw.get('timestamp'))
    if stamp<session_time or stamp<location_time:
        raise Rejected('local station Status predates current session/arrival')
    future=max(stamp-wall,mtime-wall)
    if future>1:
        detail=f'local station Status time ahead: event-wall={stamp-wall:+.3f}s, mtime-wall={mtime-wall:+.3f}s'
        if future<=MAX_TRANSIENT_FUTURE:raise TransientSnapshot(detail)
        raise Rejected(detail)
    flags=raw.get('Flags');flags2=raw.get('Flags2');focus=raw.get('GuiFocus')
    if type(flags) is not int or type(flags2) is not int or type(focus) is not int or focus!=0 or not(flags&FlagsInMainShip) or not(flags&FlagsSupercruise) or flags&PRE_BLOCK or flags2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive):
        raise Rejected('unsafe game state for local station alignment')
    if _identity(raw.get('Destination'))!=identity:raise Rejected('selected local station changed')
    return raw


def verify_local_station_target(directory,destination,*,foreground,max_records=10000,require_sca=False):
    identity=_identity(destination);address,body,name=identity
    directory=Path(directory);cursor=_latest_session_cursor(directory)
    batch=read_events(directory,cursor,max_records=max_records)
    if batch.pending_line or batch.capped:raise Rejected('station journal baseline incomplete')
    session=None;current=None;location_stamp=None;signals=[];pending=[]
    for r in batch.records:
        d=r.data;event=d.get('event')
        if event=='LoadGame':session=r.time;current=None;location_stamp=None;signals=[];pending=[]
        elif event in ('Shutdown','Died','Resurrect'):
            session=None;current=None;location_stamp=None;signals=[];pending=[]
        elif event in ('Location','FSDJump','CarrierJump'):
            if session is None:continue
            if d.get('Taxi') or d.get('Multicrew') or d.get('OnFoot'):
                current=None;location_stamp=None;signals=[];pending=[];continue
            try:system=System.from_event(d)
            except ValueError as exc:raise Rejected('current journal system invalid') from exc
            current=system;location_stamp=r.time
            # The game's FSSSignalDiscovered records may precede FSDJump in
            # the same arrival batch with identical timestamp and address.
            signals=[candidate for candidate in pending if candidate.time==r.time and candidate.data.get('SystemAddress')==system.address]
            pending=[]
        elif event=='FSSSignalDiscovered' and session is not None and d.get('IsStation') is True and d.get('SystemAddress')==address and d.get('SignalName')==name and isinstance(d.get('SignalType'),str) and (d['SignalType'].startswith('Station') or d['SignalType']=='Outpost'):
            if current is not None and current.address==address:
                if r.time<location_stamp:raise Rejected('station signal predates current arrival')
                signals.append(r)
            else:
                # Only same-second evidence is transferred on exact arrival.
                pending=[candidate for candidate in pending if candidate.time==r.time]
                pending.append(r)
    if session is None or current is None or current.address!=address or location_stamp is None:raise Rejected('local target is not in verified current journal system')
    if not signals:raise Rejected('no exact current-visit journal station signal')
    if len({r.data['SignalType'] for r in signals})!=1:raise Rejected('ambiguous journal station signal types')
    if any('BodyID' in candidate.data and (type(candidate.data['BodyID']) is not int or candidate.data['BodyID']!=body) for candidate in signals):raise Rejected('station BodyID disagrees with Status')
    r=signals[-1]
    if r.time>time.time()+1:raise Rejected('station signal timestamp is in future')
    raw=_read_status(directory,identity,foreground,session_time=session,location_time=location_stamp)
    if require_sca and not raw['Flags2']&Flags2SupercruiseAssistActive:
        raise Rejected('native SCA bit disappeared during current station revalidation')
    # Reject a changed journal across the status read. Caller may request a new
    # alignment after resolving it, never continue on a stale proof.
    tail=read_events(directory,batch.cursor,max_records=max_records)
    if tail.records or tail.pending_line or tail.capped:raise Rejected('journal changed during station verification')
    return StationProof(current,body,name,r.data['SignalType'],r.identity,r.time,session,location_stamp)


def station_status_state(directory,proof,*,foreground):
    """One strict raw read, no retry/sleep: safe in the key watchdog."""
    if not isinstance(proof,StationProof):return StationStatus('blocked','station proof missing')
    try:
        raw=_read_status(directory,proof.identity,foreground,session_time=proof.session_time,location_time=proof.location_time)
    except TransientSnapshot as exc:return StationStatus('transient',str(exc))
    except (Rejected,OSError,ValueError,TypeError) as exc:return StationStatus('blocked',str(exc))
    if raw['Flags2']&Flags2SupercruiseAssistActive:
        return StationStatus('native_sca_handoff','fresh exact station Status confirms native Supercruise Assist active')
    return StationStatus('align')


def station_context_ok(directory,proof,*,foreground):
    """Only manual alignment state permits a lease; native SCA releases it."""
    return station_status_state(directory,proof,foreground=foreground).kind=='align'


def _confirm_delayed_handoff(directory,proof,foreground):
    """Revalidate original exact current/historical station proof against
    live journal and a positive raw native SCA snapshot. Historical UI was
    authorized *before* steering; after release no new action is authorized,
    so require its exact visit/HWND-bound proof, not another navigation panel
    capture (opening a panel here would disrupt native assist).
    """
    if not foreground():return StationStatus('blocked','foreground lost during handoff verification')
    destination={'System':proof.identity[0],'Body':proof.identity[1],'Name':proof.identity[2]}
    try:
        # Lazy import prevents the historical module's dependency cycle.
        from historical_station_evidence import (HistoricalStationProof,current_visit,
            historical_identity,_journal_unchanged)
        if isinstance(proof,HistoricalStationProof):
            visit=current_visit(directory,proof.identity)
            if (visit.system,visit.session_time,visit.location_time)!=(proof.system,proof.session_time,proof.location_time):
                raise Rejected('historical station current visit changed after release')
            if historical_identity(directory,proof.system,proof.body,proof.name,before=visit.location_time)!=proof.historical:
                raise Rejected('historical exact station proof changed after release')
            if not foreground():raise Rejected('foreground lost during historical revalidation')
            raw=_read_status(directory,proof.identity,True,session_time=visit.session_time,location_time=visit.location_time)
            if not raw['Flags2']&Flags2SupercruiseAssistActive:
                raise Rejected('native SCA bit disappeared during historical station revalidation')
            _journal_unchanged(directory,visit.cursor,10000)
        else:
            verified=verify_local_station_target(directory,destination,foreground=foreground(),require_sca=True)
            if verified!=proof:raise Rejected('current exact station proof changed after release')
    except TransientSnapshot as exc:return StationStatus('transient',str(exc))
    except (Rejected,OSError,ValueError,TypeError) as exc:return StationStatus('blocked',str(exc))
    if not foreground():return StationStatus('blocked','foreground lost during handoff verification')
    return StationStatus('native_sca_handoff','exact original station proof and fresh native SCA active confirmed after steering release')


def station_handoff_probe(directory,proof,*,foreground,max_wait=.25,await_activation=False,
                          monotonic=None,sleep=None):
    """Read-only after ALL input leases are closed, never retry commands.

    Ordinary quick probe: retry torn raw snapshots only, <=0.25s.
    Explicit delayed reconciliation: poll exact safe align/transient state
    for <=5s, stopping immediately on changed target/focus/unsafe state;
    positive native SCA is revalidated against exact current/historical
    station journal proof. A recovered align state never permits steering.
    """
    monotonic=time.monotonic if monotonic is None else monotonic
    sleep=time.sleep if sleep is None else sleep
    limit=max(0.,min(5. if await_activation else .25,max_wait))
    deadline=monotonic()+limit;retries=0
    if not foreground():return StationStatus('blocked','game not foreground after release')
    status=station_status_state(directory,proof,foreground=True)
    while True:
        if status.kind=='native_sca_handoff':
            if not foreground():return StationStatus('blocked','foreground lost during handoff verification')
            if not await_activation:return status
            if monotonic()>deadline:return StationStatus('blocked','delayed native SCA proof deadline expired')
            status=_confirm_delayed_handoff(directory,proof,foreground)
            if status.kind=='native_sca_handoff':
                if monotonic()>deadline:return StationStatus('blocked','delayed native SCA proof deadline expired')
                return status
            if status.kind!='transient':return status
        if status.kind=='blocked':return status
        if status.kind!='transient' and not (await_activation and status.kind=='align'):return status
        remaining=deadline-monotonic()
        if remaining<=0 or retries>=(50 if await_activation else 3):break
        sleep(min(.10 if await_activation else .05*(retries+1),remaining));retries+=1
        if not foreground():return StationStatus('blocked','foreground lost during handoff verification')
        status=station_status_state(directory,proof,foreground=True)
    if await_activation and status.kind=='align':
        return StationStatus('align','native SCA not observed during bounded post-release reconciliation')
    return status
