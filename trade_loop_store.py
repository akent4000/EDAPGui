"""Crash-safe durable checkpoint store and at-most-once action ledger.

Persists every mutating action token BEFORE dispatch (atomic write + fsync +
replace) and records committed journal event identities. If a process stops or
crashes while an action is pending, automatic resume is refused until an
operator reconciles the saved baseline cursor against the game journal.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import time
import uuid

CHECKPOINT_SCHEMA = "edap.trade-loop-checkpoint.v1"


class StoreError(RuntimeError):
    """Raised on corrupt checkpoint, route mismatch, or duplicate one-shot action."""


@dataclass
class PendingAction:
    token: str
    kind: str
    cycle: int
    leg_index: int
    issued_wall: float
    baseline_cursor: dict
    details: dict = field(default_factory=dict)


@dataclass
class LoopStats:
    cycles_completed: int = 0
    legs_completed: int = 0
    trades_committed: int = 0
    jumps_completed: int = 0
    gross_trade_profit: int = 0
    service_spent: int = 0
    tons_delivered: int = 0


@dataclass
class LoopCheckpoint:
    schema_version: str
    run_id: str
    route_digest: str
    revision: int
    status: str                  # RUNNING | COMPLETED | STOPPED | BLOCKED | UNCERTAIN_NEEDS_REVIEW
    cycle: int                   # 1-based current cycle
    leg_index: int               # 0 = outbound (A->B), 1 = return (B->A)
    phase: str                   # current engine phase name
    reason: str = ""
    updated_wall: float = 0.0
    cursor: dict | None = None
    pending_action: dict | None = None
    consumed_tokens: list[str] = field(default_factory=list)
    committed_events: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=lambda: asdict(LoopStats()))
    last_boundary: dict | None = None


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "xb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt >= 5:
                    raise
                time.sleep(min(0.20, 0.015 * (2 ** attempt)))
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _strict_read_json(path: Path) -> dict:
    def _no_dups(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise StoreError(f"duplicate key in checkpoint: {k}")
            out[k] = v
        return out

    try:
        raw = path.read_text(encoding="utf-8")
        obj = json.loads(raw, object_pairs_hook=_no_dups)
    except StoreError:
        raise
    except Exception as exc:
        raise StoreError(f"corrupt checkpoint {path}: {exc}") from exc
    if not isinstance(obj, dict) or obj.get("schema_version") != CHECKPOINT_SCHEMA:
        raise StoreError(f"unsupported checkpoint schema in {path}")
    return obj


class CheckpointStore:
    """Durable per-run checkpoint & append-only audit log."""

    def __init__(self, run_dir: str | Path, *, run_id: str | None = None, route_digest: str | None = None):
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoint_path = self.run_dir / "checkpoint.json"
        self.events_path = self.run_dir / "events.jsonl"
        self.state: LoopCheckpoint | None = None

        if self.checkpoint_path.exists():
            self.state = self._load_existing(route_digest)
        else:
            if not route_digest:
                raise StoreError("route_digest required to initialize a new checkpoint store")
            self.state = LoopCheckpoint(
                schema_version=CHECKPOINT_SCHEMA,
                run_id=run_id or uuid.uuid4().hex[:16],
                route_digest=route_digest,
                revision=0,
                status="RUNNING",
                cycle=1,
                leg_index=0,
                phase="PREFLIGHT_DOCKED",
                updated_wall=time.time(),
            )
            self._persist("init")

    def _load_existing(self, expected_route_digest: str | None) -> LoopCheckpoint:
        data = _strict_read_json(self.checkpoint_path)
        if expected_route_digest and data.get("route_digest") != expected_route_digest:
            raise StoreError("checkpoint route_digest does not match loaded route config")
        return LoopCheckpoint(
            schema_version=data["schema_version"],
            run_id=data["run_id"],
            route_digest=data["route_digest"],
            revision=int(data["revision"]),
            status=str(data["status"]),
            cycle=int(data["cycle"]),
            leg_index=int(data["leg_index"]),
            phase=str(data["phase"]),
            reason=str(data.get("reason", "")),
            updated_wall=float(data.get("updated_wall", 0.0)),
            cursor=data.get("cursor"),
            pending_action=data.get("pending_action"),
            consumed_tokens=list(data.get("consumed_tokens", [])),
            committed_events=list(data.get("committed_events", [])),
            stats=dict(data.get("stats", asdict(LoopStats()))),
            last_boundary=data.get("last_boundary"),
        )

    def _persist(self, event_kind: str, extra: dict | None = None) -> None:
        assert self.state is not None
        self.state.revision += 1
        self.state.updated_wall = time.time()
        payload = asdict(self.state)
        _atomic_write_json(self.checkpoint_path, payload)
        record = {
            "ts": self.state.updated_wall,
            "rev": self.state.revision,
            "event": event_kind,
            "status": self.state.status,
            "cycle": self.state.cycle,
            "leg_index": self.state.leg_index,
            "phase": self.state.phase,
            "reason": self.state.reason,
        }
        if extra:
            record["extra"] = extra
        line = json.dumps(record, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
        with open(self.events_path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())

    def ensure_resumable(self) -> LoopCheckpoint:
        assert self.state is not None
        if self.state.pending_action is not None:
            raise StoreError(
                f"checkpoint has unresolved pending action '{self.state.pending_action.get('token')}'; "
                "manual journal reconciliation required before resuming"
            )
        if self.state.status == "UNCERTAIN_NEEDS_REVIEW":
            raise StoreError(
                f"checkpoint is in UNCERTAIN_NEEDS_REVIEW ({self.state.reason}); "
                "reconcile journal before starting a new run"
            )
        return self.state

    def is_token_consumed(self, token: str) -> bool:
        assert self.state is not None
        return token in self.state.consumed_tokens

    def is_event_committed(self, event_id: str) -> bool:
        assert self.state is not None
        return event_id in self.state.committed_events

    def issue_action(self, action: PendingAction) -> None:
        """Atomically record a one-shot action token BEFORE dispatching input."""
        assert self.state is not None
        if self.state.pending_action is not None:
            raise StoreError(f"cannot issue {action.token}: another pending action is still open")
        if action.token in self.state.consumed_tokens:
            raise StoreError(f"at-most-once violation: token already consumed: {action.token}")
        self.state.consumed_tokens.append(action.token)
        self.state.pending_action = asdict(action)
        self._persist("issue_action", {"token": action.token, "kind": action.kind})

    def commit_action(
        self,
        token: str,
        *,
        event_ids: tuple[str, ...] = (),
        new_cursor: dict | None = None,
        next_phase: str | None = None,
        stats_delta: dict | None = None,
        boundary: dict | None = None,
    ) -> None:
        assert self.state is not None
        pending = self.state.pending_action
        if not pending or pending.get("token") != token:
            raise StoreError(f"commit_action mismatch: expected {pending}, got {token}")
        for eid in event_ids:
            if eid in self.state.committed_events:
                raise StoreError(f"duplicate committed journal event: {eid}")
            self.state.committed_events.append(eid)
        self.state.pending_action = None
        if new_cursor is not None:
            self.state.cursor = dict(new_cursor)
        if next_phase is not None:
            self.state.phase = next_phase
        if stats_delta:
            for k, v in stats_delta.items():
                self.state.stats[k] = self.state.stats.get(k, 0) + v
        if boundary is not None:
            self.state.last_boundary = dict(boundary)
        self._persist("commit_action", {"token": token, "event_ids": list(event_ids)})

    def set_phase(
        self,
        phase: str,
        *,
        cycle: int | None = None,
        leg_index: int | None = None,
        cursor: dict | None = None,
        boundary: dict | None = None,
        stats_delta: dict | None = None,
    ) -> None:
        assert self.state is not None
        if self.state.pending_action is not None:
            raise StoreError("cannot advance phase while an action is pending")
        self.state.phase = phase
        if cycle is not None:
            self.state.cycle = cycle
        if leg_index is not None:
            self.state.leg_index = leg_index
        if cursor is not None:
            self.state.cursor = dict(cursor)
        if boundary is not None:
            self.state.last_boundary = dict(boundary)
        if stats_delta:
            for k, v in stats_delta.items():
                self.state.stats[k] = self.state.stats.get(k, 0) + v
        self._persist("phase")

    def mark_terminal(self, status: str, reason: str) -> None:
        assert self.state is not None
        if status not in ("COMPLETED", "STOPPED", "BLOCKED", "UNCERTAIN_NEEDS_REVIEW"):
            raise StoreError(f"invalid terminal status: {status}")
        if self.state.pending_action is not None and status != "UNCERTAIN_NEEDS_REVIEW":
            # Never hide an unresolved pending action behind STOPPED/BLOCKED.
            status = "UNCERTAIN_NEEDS_REVIEW"
        self.state.status = status
        self.state.reason = str(reason)
        self._persist("terminal", {"terminal_status": status})

    def resolve_uncertain(self, *, event_ids: tuple[str, ...] = (), next_phase: str, cursor: dict | None = None, note: str = "") -> None:
        """Explicit operator reconciliation after inspecting journal receipts."""
        assert self.state is not None
        for eid in event_ids:
            if eid not in self.state.committed_events:
                self.state.committed_events.append(eid)
        self.state.pending_action = None
        self.state.status = "RUNNING"
        self.state.phase = next_phase
        self.state.reason = ""
        if cursor is not None:
            self.state.cursor = dict(cursor)
        self._persist("operator_reconciled", {"note": note, "event_ids": list(event_ids)})
