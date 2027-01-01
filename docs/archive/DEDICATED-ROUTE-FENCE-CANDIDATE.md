# Dedicated route coordinator: staged denial fence + synthetic execution harness

No production installation, live configuration, process or game input. The
existing Registry/Owner remains sole route ownership authority. This is a
**one trade-stage** local coordinator, not a full navigation executor.

## Denial latch and owner contract

- Fixed project-local deployment path: configs/dedicated-route-mode/. The
  candidate creates no directory or initial mode. Missing, malformed, unknown,
  stale-lock mode denies legacy execution. Explicit operator commissioning of a
  legacy mode is required if the patch is installed. No automatic fallback.
- Arm only with actual current Registry Owner and independently attested
  prior writers stopped, all workers joined, all held keys released, queued
  actions reconciled, exclusive cooperative coordinator. These external facts
  are REQUIRED, not proven by a Boolean or empty ledger scan. No live evidence
  provider implemented.
- Durable exclusive latch created *before* atomic dedicated mode publish.
  A crash between writes, accidental mode rewrite, or missing marker denies
  legacy. One-way external/manual revoke sentinel denies all dedicated action
  and never reenables legacy. No delete, reset, owner rebind or auto-recovery.
  A restarted process cannot recreate the DedicatedCoordinator from its marker.
- Legacy keydown must return SendInput count exactly 1 before it creates
  process-local held ownership. Keyup for that scan code consumes one cleanup
  edge before invoking it, even when mode is revoked, missing or corrupt.
  Another thread in the same process (the existing key lease watchdog) can
  consume that exact edge, not any new keydown. No unowned/duplicate cleanup
  keyup is emitted in denied mode; legacy mode still permits proactive keyup
  for release_all_keys. Failed/ambiguous keydown doesn't fabricate ownership;
  uncertain delivery blocks further tracked starts and local arm. Failed or
  interrupted keyup stays uncertain, no retry. A process killed between the
  OS call and confirmation cannot prove what happened; manual reconciliation.
- Per-edge legacy lock prevents a mode transition during a legacy keydown,
  proactive legacy keyup, mouse click or focus edge. It does NOT prove old
  helpers released keys between edges.
  Stop/join/release all prior workers and inspect queued requests before arm.
  Physical global Windows input, unpatched scripts/processes, old copies of
  code, direct ctypes/pynput calls, and OS-level focus/input races are not
  fenced by Python. Deployment must disable or account for all those paths.
- Coordinator binds exactly one existing Bridge for one trade stage and
  serializes prepare, submit, observe. Before fake callback and its one
  bounded synchronous edge, verify actual issued Ledger/SubmissionPermit,
  exact route owner/epoch/revision/digest, durable route-checkpoint bytes,
  exact journal session file/offset/sequence/ship, fresh independent game
  scope incl HWND/PID/foreground/override monitor and no manual takeover,
  and preview/deadline. Edge TTL .25s, no replay after failure, restart,
  expired edge, saved edge, or foreign thread. A successful fake edge followed
  by revocation is uncertain, not a retry. Post-revoke observation that would
  mutate the ledger requires explicit reconciliation; read-only status allowed.

## Actual-source patch (review artifact, NOT installed)

The generated legacy_denial.patch wraps the original legacy final edges in directinput.py
(PressKey/ReleaseKey: exact one-event count; process-owned release-only
cleanup), MousePt.do_click (release in finally) and Screen.set_focus_elite_window.
EDKeys.send(state=0) and send_key(Up) avoid focus change and early mode gate;
raw tracker makes the final release decision. Partial combined/modifier
keydown failures and bulk release attempt every relevant cleanup even after
errors. This preserves normal legacy proactive release but never turns a
denied cleanup into an unowned keyup.
It denies early starts via EDAPGui.cli_start/check_cb/direct start callbacks,
engine set_* enable/throttle, EDKeys send/send_key, waypoint execute_trade,
buy/sell/colonisation, carrier transfers, and standalone station_menu_cli/
departure_live_once --execute. Existing GUI/CLI/hotkey Stop revokes before
legacy stop logic. CLI status and preview reads are preserved.

This deliberately **does not enable** any actual dedicated input path.
Dedicated execution must eventually have a separately reviewed input sink
that accepts only the scope-bound callback/edge; it must not call legacy
wrappers or temporarily switch mode. Require production provider that really
checks independent current state and manual takeover. Do not treat synthetic
Quiescence or Evidence booleans as game authority. Real physical ownership
cannot be guaranteed; supervised opt-in with explicit takeover is the
remaining operating boundary.

Direct legacy TradeStore calls outside the registered gate can still write
files (not game input); there is no non-test production instantiation today.
Registry exact roster detects unexpected changes within its canonical root
and stops. Untracked stores elsewhere are not known authority. Future
integration must either gate direct durable writers to the actual registry
adapter or exclude them and prove inventory completeness; do not activate
from a guessed empty registry.

## Validation / deployment sequence

1. Offline source patch review (exact source hashes/AST, no runtime changes),
   synthetic concurrency, stale marker, interrupted arm and restart tests.
2. Before any activation: verify full writer/process/root inventory, disable
   old copies and standalone direct input, drain stale mailbox, join workers
   and verify release. Keep manual stop available. Dedicated mode commissioning
   must use actual existing reconciled Registry; no test attestation reused.
3. Deploy denial-first patch in isolated checkout with explicit known mode;
   prove status and previews continue working, all legacy starts and actual
   input edges denied when dedicated, no raw sink enabled.
4. Only after independent review implement real evidence providers and separate
   sink, verify read-only parked game scope, then consider one small supervised
   trade within user budget. Existing route navigation, UI purchase quantity,
   dock/market menu dispatch, departure and service still need owner-bound
   reviewed adapters; no all-route live claim here.
5. On fault/restart preserve latch and ledgers. Reconcile actual journal,
   route file, manifest and worker/held-key state explicitly; no automatic
   legacy fallback, no automatic new owner, no duplicate order.

Synthetic tests require existing route-single-claim candidate plus checkout
dependencies. From the repository root
and run python -B -m unittest test_dedicated_route_fence.CoordinatorTests
test_dedicated_route_fence.PatchTests. Patch generator reads selected checkout
(EDAP_SOURCE_ROOT optional); all writes are to its staged diff only.

The patch is not applied or included as an active source change. Generate it explicitly with python -B build_denial_patch.py and review git apply --check legacy_denial.patch; do not activate without the stated commissioning requirements. The generator writes only a patch, not source. Public checkout: 41 standalone synthetic tests passed; the tests extract actual source AST but never execute native OS input, live game, real marker or registry.
