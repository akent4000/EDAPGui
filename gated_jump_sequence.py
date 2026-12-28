"""One bounded, journal-confirmed hyperspace leg in the Elite Dangerous game.
Input operations are supplied by the UI owner; this module does not discover or send keys.
"""
from dataclasses import dataclass
from EDAP_data import FlagsFsdCharging, FlagsFsdJump, FlagsInMainShip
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
                 reconcile_poll=None,reconcile_continue=None):
    """Authorize once, charge at zero throttle, then move only after verified charging.
    poll(cursor) returns (Batch, fresh Observation). active() guards focus and cancellation.
    reconcile_poll is read-only and optional, without dependence on a failed gate.
    No extra movement/inputs on safety stop, and reconciliation never authorizes continuation.
    """
    if not active():return Result(False,'context_changed')
    out=gate.arm(initial_obs,cursor,now=monotonic(),wall_time=wall_time())
    if out.status!='authorize_once':return Result(False,out.reason or out.status)
    if not active():return Result(False,'context_changed_before_jump')
    max_sent=False;zero_sent=False;last_obs=initial_obs;arrived=False;terminal_safety=False
    observer=(IssuedJumpObserver(initial_obs.current,out.target,gate.route,cursor,gate.arm_wall,
                  initial_obs.fuel_main,initial_obs.fuel_capacity,gate.max_fuel,gate.reserve)
              if reconcile_poll is not None else None)

    def stop_speed_if_possible():
        nonlocal zero_sent
        if zero_sent or not active():return False
        if last_obs.foreground is not True or last_obs.gui_focus!=0 or not last_obs.flags&FlagsInMainShip or last_obs.flags&FlagsFsdJump:return False
        throttle_zero();zero_sent=True;return True

    def safety_stop(reason,deadline):
        nonlocal terminal_safety
        terminal_safety=True
        # Immediately preserve the existing one zero-throttle attempt. If it is
        # not possible, never try again after the safety stop.
        if max_sent and not zero_sent:stop_speed_if_possible()
        if observer is None:return Result(False,reason,arrived)
        cont=reconcile_continue or active
        observe_until=min(deadline,monotonic()+45.)
        result=observer.result(reason);unavailable=None
        # If acceleration was requested but zero-throttle cannot safely be
        # requested right now, return immediately (manual control priority).
        if max_sent and not zero_sent:observe_until=monotonic()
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
            last_obs=obs
            if observer is not None:observer.ingest(batch,obs,wall_time())
            d=gate.ingest(batch,now=monotonic(),wall_time=wall_time())
            if d.status=='failed':return Result(False,d.reason,arrived)
            d=gate.tick(obs,now=monotonic())
            if d.status=='failed':
                if d.reason=='unsafe_game_state':return safety_stop(d.reason,hard_deadline)
                return Result(False,d.reason,arrived)
            if gate.state=='arrived':
                arrived=True
                if not obs.flags&FlagsFsdJump and not zero_sent:stop_speed_if_possible()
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
                    throttle_max();max_sent=True;log('Gated jump: charging confirmed; throttle set')
                elif not max_sent and monotonic()>charge_deadline:return Result(False,'charging_not_confirmed')
            sleep(.12)
        return Result(False,'context_changed' if not active() else 'hard_deadline',arrived)
    finally:
        # Never toggle FSD a second time. No input after a terminal safety stop.
        if max_sent and not zero_sent and not terminal_safety:stop_speed_if_possible()
