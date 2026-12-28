"""Offline-only local-owner lease model for the Elite Dangerous video game.

No scheduler, game discovery, I/O, OS calls or deployment wiring.
An independent local owner must supply timely ticks and validated observations.
"""
from dataclasses import dataclass
from math import isfinite
from bounded_game_motion import GameObservation
from EDAP_data import (
    FlagsDocked, FlagsLanded, FlagsSupercruise, FlagsFlightAssistOff,
    FlagsFsdCharging, FlagsFsdJump, FlagsInMainShip, FlagsIsInDanger,
    FlagsBeingInterdicted, FlagsOverHeating, Flags2SupercruiseAssistActive,
    Flags2FsdHyperdriveCharging, Flags2FsdScoActive,
)

def number(value):
    return type(value) in (float, int) and isfinite(value)

@dataclass(frozen=True)
class LeaseReport:
    state: str
    reason: str
    movement_may_have_issued: bool
    zero_issued: bool
    requires_speed_verification: bool
    needs_manual_attention: bool

class MotionExpiryWatchdog:
    """One lease; no renewal of the hard deadline, no replay of movement."""

    TTL = .75
    CLEANUP_GRACE = .35
    MAX_OBSERVATION_AGE = .5

    def __init__(self, *, token, expected_client, expected_target,
                 mode, seconds, monotonic, poll, throttle_half, throttle_zero):
        if not isinstance(token, str) or not token or not isinstance(expected_client, str) or not expected_client:
            raise ValueError("invalid identity")
        if type(expected_target) is not tuple or len(expected_target) != 3:
            raise ValueError("invalid expected target")
        if mode not in ("normal", "sc") or not number(seconds) or not 0 < seconds <= (12 if mode == "normal" else 7):
            raise ValueError("invalid game motion bound")
        self._token, self.client, self.target = token, expected_client, expected_target
        self.mode, self.seconds = mode, seconds
        self._clock, self._poll = monotonic, poll
        self._half, self._zero = throttle_half, throttle_zero
        self._last = None
        self.state, self.reason = "new", ""
        self.moved = self.zero_issued = False

    def report(self):
        return LeaseReport(self.state, self.reason, self.moved, self.zero_issued,
                           self.moved, self.state == "attention")

    def _time(self):
        try:
            now = self._clock()
            if not number(now) or (self._last is not None and now < self._last):
                raise ValueError("invalid local monotonic clock")
            self._last = now
            return now
        except Exception:
            self.state = "attention" if self.moved else "denied"
            self.reason = "clock_unreliable"
            return None

    def _context(self, o, now):
        return (
            isinstance(o, GameObservation) and o.foreground is True
            and type(o.client_id) is str and o.client_id == self.client
            and type(o.target) is tuple and o.target == self.target
            and type(o.gui_focus) is int and o.gui_focus == 0
            and type(o.flags) is int and type(o.flags2) is int
            and number(o.observed_at) and 0 <= now-o.observed_at <= self.MAX_OBSERVATION_AGE
            and bool(o.flags & FlagsInMainShip)
            and bool(o.flags & FlagsSupercruise) == (self.mode == "sc")
            and not o.flags & (FlagsDocked | FlagsLanded | FlagsFsdCharging | FlagsFsdJump | FlagsFlightAssistOff)
            and not o.flags2 & (Flags2FsdHyperdriveCharging | Flags2FsdScoActive)
        )

    def _native(self, o):
        return self.mode == "sc" and bool(o.flags2 & Flags2SupercruiseAssistActive)

    def _safe(self, o, now):
        return self._context(o, now) and not o.flags2 & Flags2SupercruiseAssistActive and not o.flags & (
            FlagsIsInDanger | FlagsBeingInterdicted | FlagsOverHeating
        )

    def _stop(self, reason, now):
        self.state, self.reason = "stopping", reason
        self._cleanup_deadline = now + self.CLEANUP_GRACE

    def start(self, token, *, clear_proof):
        if self.state != "new":
            return self.report()
        if token != self._token or clear_proof is not True:
            self.state, self.reason = "denied", "preflight_denied"
            return self.report()
        try:
            o = self._poll()
        except Exception:
            o = None
        now = self._time()
        if now is None:
            return self.report()
        if not self._safe(o, now):
            self.state, self.reason = "denied", "preflight_denied"
            return self.report()
        self._hard_deadline = now + self.seconds
        self._heartbeat_deadline = now + self.TTL
        # A delivery exception does not prove that the local command failed.
        self.state, self.moved = "moving", True
        try:
            self._half()
        except Exception:
            self._stop("movement_outcome_uncertain", now)
            return self.tick()
        return self.report()

    def heartbeat(self, token):
        if self.state != "moving" or token != self._token:
            return False
        now = self._time()
        if now is None:
            return False
        if now >= min(self._hard_deadline, self._heartbeat_deadline):
            # A late heartbeat cannot resurrect the lease.
            self._stop(self._expiry_reason(now), now)
            return False
        self._heartbeat_deadline = now + self.TTL
        return True

    def _expiry_reason(self, now):
        return "hard_deadline" if now >= self._hard_deadline else "heartbeat_expired"

    def tick(self):
        if self.state not in ("moving", "stopping"):
            return self.report()
        now = self._time()
        if now is None:
            return self.report()
        if self.state == "moving" and now >= min(self._hard_deadline, self._heartbeat_deadline):
            self._stop(self._expiry_reason(now), now)
        if self.state == "stopping" and now > self._cleanup_deadline:
            self.state = "attention"
            return self.report()
        try:
            o = self._poll()
        except Exception:
            o = None
        now = self._time()  # freshness at completion of observation, not before.
        if now is None:
            return self.report()
        if self.state == "moving" and now >= min(self._hard_deadline, self._heartbeat_deadline):
            self._stop(self._expiry_reason(now), now)
        valid = self._context(o, now)
        if valid and self._native(o):
            self.state, self.reason = "handoff", "native_sca_handoff"
            return self.report()
        if self.state == "moving" and not self._safe(o, now):
            self._stop("context_invalid", now)
        if self.state == "stopping":
            if now > self._cleanup_deadline:
                self.state = "attention"
            elif valid and not o.flags2 & Flags2SupercruiseAssistActive:
                try:
                    self._zero()
                    self.zero_issued = True
                    self.state = "stopped"
                except Exception:
                    # Do not retry an uncertain input delivery.
                    self.state, self.reason = "attention", "zero_outcome_uncertain"
            elif now >= self._cleanup_deadline:
                self.state = "attention"
        return self.report()
