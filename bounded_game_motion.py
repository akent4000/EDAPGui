"""Bounded throttle pulse for the Elite Dangerous video game only.

Callbacks must be wired to the exact game client by its UI owner. No OS input,
network, capture, or game discovery is implemented here. Never use as a
flight controller outside the game. A zero-throttle command is not proof
that speed has settled: caller must verify fresh HUD before subsequent steps.
"""
from dataclasses import dataclass
from math import isfinite
from EDAP_data import (FlagsDocked,FlagsLanded,FlagsSupercruise,FlagsFlightAssistOff,
    FlagsFsdCharging,FlagsFsdJump,FlagsInMainShip,FlagsIsInDanger,FlagsBeingInterdicted,
    FlagsOverHeating,Flags2SupercruiseAssistActive,Flags2FsdHyperdriveCharging,Flags2FsdScoActive)

@dataclass(frozen=True)
class GameObservation:
    observed_at: float
    foreground: bool
    client_id: str
    target: tuple
    flags: int
    flags2: int
    gui_focus: int

@dataclass(frozen=True)
class MotionReport:
    reason: str
    movement_issued: bool
    zero_issued: bool
    native_handoff: bool
    needs_manual_attention: bool
    requires_speed_verification: bool=True


def run_bounded_motion(initial, *, mode, seconds, clear_proof, poll, active,
                       throttle_half, throttle_zero, monotonic, sleep,
                       alert=lambda s:None):
    """One 50% throttle pulse; always attempt guarded zero on exit.

    clear_proof is a caller-provided fresh game-only corridor check, not a
    substitute for actual visual/telemetry proof. No automatic replay. On a
    torn snapshot during movement, stop rather than continuing on cached data.
    Re-read up to .35 seconds for a *safe stop*, never to resume movement.
    A native SCA handoff is never cancelled or overridden by a zero command.
    """
    if mode not in ('normal','sc') or type(seconds) not in (int,float) or not isfinite(seconds) or not 0<seconds<=(12 if mode=='normal' else 7):
        raise ValueError('invalid game motion bound')
    moved=False;zero=False;handoff=False;reason='motion_complete';attention=False
    def context(o):
        return (isinstance(o,GameObservation) and o.foreground is True and active()
                and isinstance(o.client_id,str) and bool(o.client_id) and o.client_id==initial.client_id
                and type(o.target) is tuple and len(o.target)==3 and o.target==initial.target
                and type(o.gui_focus) is int and o.gui_focus==0
                and type(o.flags) is int and type(o.flags2) is int
                and isinstance(o.observed_at,(int,float)) and isfinite(o.observed_at)
                and 0<=monotonic()-o.observed_at<=.5 and bool(o.flags&FlagsInMainShip)
                and bool(o.flags&FlagsSupercruise)==(mode=='sc')
                and not o.flags&(FlagsDocked|FlagsLanded|FlagsFsdCharging|FlagsFsdJump|FlagsFlightAssistOff)
                and not o.flags2&(Flags2FsdHyperdriveCharging|Flags2FsdScoActive))
    def safe_start(o):
        return context(o) and not o.flags&(FlagsIsInDanger|FlagsBeingInterdicted|FlagsOverHeating) and not o.flags2&Flags2SupercruiseAssistActive
    def report():return MotionReport(reason,moved,zero,handoff,attention)
    if not safe_start(initial) or clear_proof is not True:
        reason='preflight_denied';return report()
    try:
        # Mark intent first: an exception in input delivery is potentially issued.
        moved=True;throttle_half();deadline=monotonic()+seconds
        while monotonic()<deadline:
            o=poll()
            if context(o) and o.flags2&Flags2SupercruiseAssistActive:
                handoff=True;reason='native_sca_handoff';break
            if not safe_start(o):reason='context_changed';break
            sleep(min(.1,max(0.,deadline-monotonic())))
    except Exception as exc:
        reason='motion_interrupted:'+type(exc).__name__
    finally:
        if moved and not handoff:
            # Reacquire fresh status; malformed/temporarily empty file never
            # bypasses cleanup, and a stale observation never authorizes input.
            end=monotonic()+.35
            for attempt in range(5):
                if not active():break
                try:o=poll()
                except Exception:o=None
                if context(o):
                    if o.flags2&Flags2SupercruiseAssistActive:
                        handoff=True;reason='native_sca_handoff';break
                    try:throttle_zero();zero=True
                    except Exception:reason='zero_command_outcome_uncertain'
                    break
                if monotonic()>=end:break
                sleep(min(.07,max(0.,end-monotonic())))
            if not zero and not handoff:
                attention=True;alert('game throttle stop not verified; manual intervention required')
    return report()
