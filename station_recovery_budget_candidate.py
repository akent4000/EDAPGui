"""Offline-only bounded recovery proposal for Elite Dangerous station alignment.

Does not execute, start, retry, capture, or read game state. Consumes externally
collected evidence only. A candidate is NOT permission for game input.
"""
from dataclasses import dataclass
from station_reentry_recommendation import Identity, Stop, review, finite, valid_id

@dataclass(frozen=True)
class RecoveryDecision:
    state: str
    reason: str
    attempt: int
    next_run_id: str | None = None
    expires_mono: float | None = None
    authorizes_input: bool = False

class RecoveryBudget:
    """One local owner, one route leg, at most two new preflight proposals."""
    MAX_NEW_RUNS = 2
    MAX_POST_IDLE = 6.
    MAX_TOTAL = 20.
    FRESH = .1

    def __init__(self, *, initial_run_id, identity, automation_authorized):
        if not isinstance(initial_run_id, str) or not initial_run_id or not valid_id(identity):
            raise ValueError("invalid scope")
        self.identity = identity
        self.current_run_id = initial_run_id
        self.authorized = automation_authorized is True
        self._used = {initial_run_id}
        self._count = 0
        self._first_idle = None
        self._last_now = None
        self._last_idle = None
        self._last_consumed_at = None
        self._terminal = False
        self._pending_stop = None
        self._used_status = set()
        self._used_frames = set()

    def _decision(self, state, reason, **kwargs):
        return RecoveryDecision(state, reason, self._count, **kwargs)

    def _hold(self, reason):
        self._terminal = True
        return self._decision("terminal_hold", reason)

    def consider(self, stop, observations, *, now_mono, next_run_id):
        """May allocate a fresh run ID once; never resurrect a stopped lease.

        The subsequent owner's independent full preflight must be run anew
        before the expiry; no input is authorized by this result. A malformed
        or hard failure permanently closes the recovery budget. The only
        repeated action permitted by this function is read-only evidence review.
        """
        if self._terminal:
            return self._decision("terminal_hold", "budget_closed")
        if not self.authorized:
            return self._hold("operation_scope_not_authorized")
        if not finite(now_mono) or (self._last_now is not None and now_mono < self._last_now):
            return self._hold("invalid_or_regressing_clock")
        self._last_now = now_mono
        if not isinstance(stop, Stop) or stop.original != self.identity or stop.run_id != self.current_run_id:
            return self._hold("wrong_original_scope_or_run")
        if self._pending_stop is None:
            self._pending_stop = stop
        elif stop != self._pending_stop:
            return self._hold("stop_receipt_changed")
        if not finite(stop.idle_mono) or not 0 <= now_mono-stop.idle_mono <= self.MAX_POST_IDLE:
            return self._hold("post_idle_window_expired_or_invalid")
        if self._last_consumed_at is not None and stop.idle_mono <= self._last_consumed_at:
            return self._hold("old_idle_or_run_replay")
        if self._last_idle is not None and stop.idle_mono < self._last_idle:
            return self._hold("idle_clock_regressed")
        self._last_idle = stop.idle_mono
        if self._first_idle is None:
            self._first_idle = stop.idle_mono
        if now_mono-self._first_idle > self.MAX_TOTAL:
            return self._hold("recovery_deadline_expired")
        r = review(stop, observations, now_mono=now_mono)
        if r.state == "observe_native_sca_only":
            self._terminal = True
            return self._decision("observe_native_sca_only", r.reason)
        if r.state == "need_post_stop_evidence":
            return self._decision("observe_only", r.reason)
        if r.state != "review_new_alignment_attempt":
            return self._hold(r.reason)
        if self._count >= self.MAX_NEW_RUNS:
            return self._hold("recovery_attempt_budget_exhausted")
        if not isinstance(next_run_id, str) or not next_run_id or next_run_id in self._used:
            return self._hold("new_run_identity_invalid_or_replayed")
        if any(o.status_sha in self._used_status or o.frame_sha in self._used_frames for o in observations):
            return self._hold("cross_attempt_evidence_replay")
        latest = observations[-1]
        # An action owner would have to complete a second independent full
        # preflight within this short proposal validity window. This code cannot
        # execute a lease or validate input authority.
        expires = min(latest.status_read_mono+.25, latest.frame_capture_mono+.25,
                      latest.observed_mono+.25, now_mono+self.FRESH,
                      stop.idle_mono+self.MAX_POST_IDLE, self._first_idle+self.MAX_TOTAL)
        if expires <= now_mono:
            return self._decision("observe_only", "latest_evidence_expired")
        self._used_status.update(o.status_sha for o in observations)
        self._used_frames.update(o.frame_sha for o in observations)
        self._pending_stop = None
        self._count += 1
        self._last_consumed_at = now_mono
        self._used.add(next_run_id)
        self.current_run_id = next_run_id
        return self._decision("new_preflight_candidate", "new independent preflight required; no input granted",
                              next_run_id=next_run_id, expires_mono=expires)
