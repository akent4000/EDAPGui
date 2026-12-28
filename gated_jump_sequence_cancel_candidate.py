"""One bounded, journal-confirmed hyperspace leg in the Elite Dangerous game.
Input operations are supplied by the UI owner; this module does not discover or send keys.
"""
from dataclasses import dataclass
from EDAP_data import (FlagsFsdCharging, FlagsFsdJump, FlagsInMainShip, FlagsSupercruise,
    FlagsIsInDanger, Flags2SupercruiseAssistActive, Flags2FsdScoActive)
from jump_validation_lab import UNSAFE, UNSAFE2
from math import isfinite
from issued_jump_reconciliation import IssuedJumpObserver,Reconciliation,DeferredJumpReceipt,make_deferred_receipt
import json

@dataclass(frozen=True)
class Result:
    success: bool
    reason: str
    arrived: bool=False
    reconciliation: Reconciliation | None=None
    deferred_receipt: DeferredJumpReceipt | None=None


def run_one_jump(gate, initial_obs, cursor, *, poll, active, jump_once, throttle_max, throttle_zero, monotonic, wall_time, sleep, log=lambda s:None,
                 reconcile_poll=None,reconcile_continue=None,cancel_cleanup=None):
    """Authorize once, charge at zero throttle, then move only after verified charging.
    poll(cursor) returns (Batch, fresh Observation). active() guards focus and cancellation.
    reconcile_poll is read-only and optional, without dependence on a failed gate.
    cancel_cleanup is an OPTIONAL separately-owned one-shot zero-only callback.
    It must independently re-read exact local game/owner context and never use
    active() to imply authority. Without it, cancellation fails closed.
    No extra movement/inputs on safety stop, and reconciliation never authorizes continuation.
    """
    if not active():return Result(False,'context_changed')
    out=gate.arm(initial_obs,cursor,now=monotonic(),wall_time=wall_time())
    if out.status!='authorize_once':return Result(False,out.reason or out.status)
    if not active():return Result(False,'context_changed_before_jump')
    max_sent=False;max_attempted=False;zero_sent=False;zero_attempted=False
    last_obs=initial_obs;last_observed_at=monotonic();arrived=False;terminal_safety=False
    observer=(IssuedJumpObserver(initial_obs.current,out.target,gate.route,cursor,gate.arm_wall,
                  initial_obs.fuel_main,initial_obs.fuel_capacity,gate.max_fuel,gate.reserve)
              if reconcile_poll is not None else None)

    def ordinary_zero_context(*,arrival):
        # Only exact current origin or journal-confirmed expected arrival, not
        # stale last observations or a different destination/native controller.
        o=last_obs;elapsed=monotonic()-last_observed_at
        if (o.foreground is not True or type(o.gui_focus) is not int or o.gui_focus!=0
            or type(o.age) not in (int,float) or not isfinite(o.age) or not 0<=o.age+elapsed<=.5
            or elapsed<0 or type(o.flags) is not int or type(o.flags2) is not int
            or min(o.flags,o.flags2)<0 or not o.flags&FlagsInMainShip or o.flags&FlagsFsdJump
            or o.flags2&(UNSAFE2|Flags2SupercruiseAssistActive|Flags2FsdScoActive)):return False
        # Existing active danger-stop zero only (not manual/cancel authority).
        if o.flags&(UNSAFE if arrival else UNSAFE & ~FlagsIsInDanger):return False
        if arrival:
            next_target=gate.route[gate.index+2] if gate.index+2<len(gate.route) else None
            return gate.state=='arrived' and o.current==out.target and o.target in (out.target,next_target) and gate._route_ok(o.route,arrival=True)
        return (o.current==initial_obs.current and o.target==out.target and tuple(o.route)==tuple(initial_obs.route)
                and bool(o.flags&FlagsSupercruise)==bool(initial_obs.flags&FlagsSupercruise))

    def stop_speed_if_possible(*,ordinary=False,arrival=False):
        nonlocal zero_sent,zero_attempted
        if zero_attempted:return zero_sent
        # Claim before callback: exception/async interrupt can happen after
        # input delivery but before the Python assignment following it.
        zero_attempted=True
        if ordinary and active() and ordinary_zero_context(arrival=arrival):
            try:
                throttle_zero();zero_sent=True
            except Exception:
                log('Gated jump zero outcome uncertain; no retry or further input authorized')
                raise
        elif cancel_cleanup is not None:
            # The callback must independently attest cooperative exclusive
            # ownership, fresh journal/Status/window and exact context.
            try:zero_sent=cancel_cleanup() is True
            except Exception:log('Gated jump zero outcome uncertain; no retry or further input authorized')
        if not zero_sent:log('Gated jump zero not verified; manual intervention required; no retry')
        return zero_sent

    def safety_stop(reason,deadline):
        nonlocal terminal_safety
        terminal_safety=True
        # Immediately preserve the existing one zero-throttle attempt. If it is
        # not possible, never try again after the safety stop.
        if max_attempted and not zero_attempted:stop_speed_if_possible(ordinary=True)
        if observer is None:return Result(False,reason,arrived)
        cont=reconcile_continue or active
        observe_until=min(deadline,monotonic()+45.)
        result=observer.result(reason);unavailable=None
        # If acceleration was requested but zero-throttle cannot safely be
        # requested right now, return immediately (manual control priority).
        if max_attempted and not zero_sent:observe_until=monotonic()
        while (result.status!='arrived_but_safety_stop' and not observer.conflict
                and monotonic()<observe_until and cont()):
            try:
                batch,obs=reconcile_poll(observer.cursor)
                observer.ingest(batch,obs,wall_time())
            except Exception as exc:
                # A Status/route-file write race can occur after StartJump and
                # before NavRouteClear: do not convert absence of a readable
                # snapshot into a contradictory journal event.
                unavailable='read_only_snapshot_unavailable:'+type(exc).__name__;break
            result=observer.result(reason)
            if result.status=='arrived_but_safety_stop' or observer.conflict:break
            sleep(.12)
        result=observer.result(unavailable or reason)
        deferred=None
        if result.status!='arrived_but_safety_stop' and observer.conflict is None and zero_sent:
            try:
                deferred=make_deferred_receipt(initial_obs.current,out.target,gate.route,cursor,gate.arm_wall,
                    wall_time(),initial_obs.fuel_main,initial_obs.fuel_capacity,gate.max_fuel,gate.reserve,
                    zero_throttle_requested=True)
                # Read-only receipt remains usable from original cursor even if
                # the live snapshot reader advanced/could not read Status.
                log('Gated jump deferred read-only receipt: '+json.dumps(deferred.to_dict(),sort_keys=True,allow_nan=False))
            except (ValueError,TypeError):
                deferred=None
        log('Gated jump terminal reconciliation: '+result.status+
            '; no continuation or re-arm authorized; original stop='+reason+'; evidence='+result.reason)
        return Result(False,result.status,result.status=='arrived_but_safety_stop',result,deferred)

    try:
        log('Gated jump authorized once: '+out.target.name)
        jump_once()
        charge_deadline=monotonic()+9.
        hard_deadline=monotonic()+90.
        while monotonic()<hard_deadline and active():
            batch,obs=poll(gate.cursor)
            last_obs=obs;last_observed_at=monotonic()
            if observer is not None:observer.ingest(batch,obs,wall_time())
            d=gate.ingest(batch,now=monotonic(),wall_time=wall_time())
            if d.status=='failed':return Result(False,d.reason,arrived)
            d=gate.tick(obs,now=monotonic())
            if d.status=='failed':
                if d.reason=='unsafe_game_state':return safety_stop(d.reason,hard_deadline)
                return Result(False,d.reason,arrived)
            if gate.state=='arrived':
                arrived=True
                if not obs.flags&FlagsFsdJump and not zero_attempted:stop_speed_if_possible(ordinary=True,arrival=True)
                d=gate.confirm_arrival(obs,now=monotonic())
                if d.status=='failed':
                    if d.reason=='unsafe_game_state':return safety_stop(d.reason,hard_deadline)
                    return Result(False,d.reason,arrived)
                if d.status in ('ready','complete') and zero_sent:
                    log('Gated jump confirmed by exact journal arrival; one-leg test complete')
                    return Result(True,'arrival_confirmed',True)
            elif gate.state=='armed':
                if not max_sent and obs.flags&FlagsFsdCharging:
                    if not active():return Result(False,'context_changed_before_throttle')
                    # No movement command until the game has accepted FSD charging.
                    max_attempted=True  # potential delivery even if interrupted
                    throttle_max();max_sent=True;log('Gated jump: charging confirmed; throttle set')
                elif not max_sent and monotonic()>charge_deadline:return Result(False,'charging_not_confirmed')
            sleep(.12)
        return Result(False,'context_changed' if not active() else 'hard_deadline',arrived)
    finally:
        # Never toggle FSD a second time. No input after a terminal safety stop.
        # Do not interpret normal active() as cancellation ownership: the
        # async stop injects an exception before clearing active in legacy GUI.
        if max_attempted and not zero_attempted and not terminal_safety:
            stop_speed_if_possible()
