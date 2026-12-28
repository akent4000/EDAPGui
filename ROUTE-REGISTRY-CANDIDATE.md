# Staged route-level registry / PendingGuard authority (offline game-only)

Candidate implements a persistent serialization contract around existing
TradeStore, not actual game authority. No real registry, lease, game UI,
runtime/public repository changes or automatic dispatch. All tests use
TemporaryDirectory and synthetic journal/screenshots.

## Why this is needed

TradeStore uses one O_EXCL lock and exact CAS per order file, but cannot prove
another order directory or writer does not exist. RouteTask is a pure
coordinator with checkpoint() output, no durable global roster or restore
authority. PendingGuard expects an independent complete LedgerUniverse
and an exclusive review lease, refuses unknown entries and per-order locks,
and requires every checkpoint to be fully committed. No inference from empty
directories, existing process labels or idle game observations.

## Candidate state and behavior

Private dedicated root (created only in synthetic fixtures for this task):
registry.json plus registry.lock outside a dedicated ledgers/ folder.
A new registry initializes migration_required, not ready. An explicit
Migration binds exact prior registry generation, exact complete roster of
existing checkpoint identities, external coordinator attestation that all
prior writers stopped, every checkpoint reconciled and this is the complete
exclusive universe. Prior route/review IDs must match. Empty import still
requires this proof. The digest of the reconciliation proof and its prior
generation are persisted as migration audit identity, not authentication.

Each ledger identity includes exact filename, order ID, task token, revision,
phase, SHA256 of stable bytes and exact committed journal event ID. The
registry checks whole roster equality, unique order/token and globally unique
committed receipt; a one-order ledger cannot hide extra seen-events or token
history. Historical committed entries are immutable across explicit
reconciliation. Missing active or pending-write ledger is NOT accepted even
with empty roster and all external booleans. Conservatively blocks any
abandonment until a future explicit no-execution reconciliation protocol.
No automatic deletion, auto-expiry, retry or lock removal.

One route owner, tied to task digest and route checkpoint revision/digest,
one active order. A coordinator epoch is ephemeral per Registry instance and
persisted into owner scope; restarting/reopening cannot resume an old route
or review lease from copied tokens. Explicit external reconciliation of
prior owner/review is needed before a new route. New order must consume a
fresh route checkpoint generation, never repeat same stage or order/token.
A route revision CAS must advance after committed transaction before new
order or review. Route checkpoint digest/revision are supplied by the
future authoritative coordinator; no claim its actual durable RouteTask file
has been independently checked here.

RegistryTradeStore duck-types existing TradeRuntime .create/.load/.cas.
Global registry lock then per-order TradeStore lock. Persist a write intent,
active reservation and consumed order/token identity BEFORE creating/casing
the actual per-order checkpoint. Finish checks exact new ledger and whole
roster, then records its new identity. Crash or ambiguous write retains
pending intent; no direct replay or automatic recovery. Actual callback
remains outside registry lock, existing TradeRuntime durable issue consumes
single token; active issued checkpoint prevents review/new order during
callback. Noncommitted/blocked/uncertain ledger remains a blocker. Exact
already-committed receipt cannot be consumed by another order even if
other tokens differ. This is separate from transaction/UI safety gates.

Review lease is a persistent, explicit one-owner lease, only with exact
committed roster, no active order/write, route checkpoint reconciled
and no other review. All cooperating writers blocked while it exists.
authority(lease) is read-only, verifies matching current instance,
generation, owner/lease ID, exact complete committed roster, unchanged
manifest and no mutation lock. Returns existing LedgerUniverse for
PendingGuard (not an input/action permit). Existing PendingGuard then
independently rechecks actual ledger identities and lock absence.
Malformed/stale/foreign review arguments fail closed. Explicit end_review
checks same scope and roster; a stale/crashed review never auto-releases.

## Next integration, not applied

1. A sole local route coordinator creates its private dedicated ledger
   universe, discovers all prior checkpoint stores across its actual
   known locations, explicitly reconciles them and stops all old writers.
   Only then creates a migration receipt; never use arbitrary empty
   directory as proof. Conflicts/uncertain evidence may require local
   supervised reconciliation rather than deleting checkpoints.
2. Persist actual RouteTask checkpoint separately under the same owner.
   Bind registry route revision/digest to that durable checkpoint and update
   only via exact CAS after verified route/transaction transition. Replace
   all direct TradeStore creation with RegistryTradeStore from that sole
   owner, including any external/manual flow. No legacy bypass.
3. Before any quantity review, acquire persisted review lease only when
   all prior orders committed and route generation reconciled. Use
   PendingGuard(ledger_dir, lambda:registry.authority(review)) and existing
   independent WindowsQuantityAdapter game/context validation. End the review
   under same owner after review completes; prepare next order afterwards
   under fresh route evidence. No action authorization from review.
4. Keep TradeRuntime preview/foreground/durable one-shot transaction gates
   unchanged. Pending/uncertain issue remains terminal for automation; no
   retries, duplicate receipt, or new stage while unresolved.

## Limitations

This is a cooperating-process registry, not OS-level enforcement or proof
of current game authority. Existing direct TradeStore or another process
outside the declared universe can bypass it. Empty initial folder or a
matching manifest is insufficient to attest completion; actual external
coordinator must establish completeness and exclude all old writers.
Manifest/private ACL and owner token do not protect from malicious local
code with file access; tokens are coordination identities, not auth.
The O_EXCL lock and atomic replace/fsync make interrupted writes explicit
under ordinary failures, but Windows directory durability after physical
power loss and cross-filesystem semantics are not guaranteed; deployment
must validate recovery/ACL/backup. On stale lock or missing active checkpoint
stop; do not remove or guess evidence. No automatic restore/resume,
no actual game owner/foreground/manual-input permit or movement capability.

72/72 local tests passed: 20 new synthetic registry tests plus existing
WindowsQuantityAdapter/PendingGuard, TradeRuntime, TradeTask and RouteTask
regressions. The public subset below passed 60/60 (the internal full TradeRuntime test module is not required). Reproduce from project root:

```powershell
.\venv\Scripts\python.exe -B -m unittest -q test_route_registry_candidate test_windows_quantity_adapter test_trade_task_orchestrator test_route_task_orchestrator
```
