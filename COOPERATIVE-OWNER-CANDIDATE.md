# Cooperative owner protocol candidate (offline; Elite Dangerous game only)

Current evidence:
- edap_local_cli.py v1 has an allowlisted command-only schema and durable
  .claimed mailbox nonce per request. It cannot bind an explicit stop to a
  current run/owner. The nonce is a replay barrier, not an ownership proof.
- EDAPGui.cli_stop, GUI checkbox stop, and stop-all hotkey ultimately call
  ED_AP.set_fsd_assist(False). That setter currently injects EDAP_Interrupt
  before clearing fsd_assist_enabled. It conflates manual takeover with
  cooperative stop and can interrupt before max_sent bookkeeping.
- The already-reviewed pure OneShotZero handles intent-before-delivery,
  exact fresh raw game and journal evidence and no replay, but it does not
  provide actual proof of exclusive local controller ownership.

## Minimal new protocol (candidate only)

Keep all *existing* stop paths release-only. Introduce a separate
stop-and-hold CLI command (zero-throttle request, not holding down a key).
It is not the existing stop command and must not silently change its meaning.

Strict optional v2 JSON schema (v1 remains untouched):
  version: 2
  command: "stop_and_hold"
  nonce: existing fresh mailbox UUID
  created/expires: wall times with <=2 second bounded TTL
  run_id: exact local current run UUID
  owner_nonce: exact one-time owner token from the local worker

The candidate parser accepts only those fields and rejects wrong schema,
nonce, TTL, expired requests. The existing durable mailbox claim before
dispatch must be retained for v2; a caller-supplied run/owner value does
not prove local exclusive control. Do not expose owner_nonce via public
status/logs or command line; deliver it only via a private local owner
channel if that channel is later implemented. No such channel is installed.

One independently verified local worker opens a short-lived scope pinned
to run, exact game HWND/PID, exact game session journal identity, ship,
original route/target and lease epoch. No new run before previous worker
completion and tracked-release proof; no token reuse in this process.
Process restart has no automatic resume or authority.

State machine under a small RLock:
  idle -> running
  running -> stop_requested (explicit correct v2 request and current
      independent foreground/session/exact-state/exclusive ownership,
      manual-override-monitor healthy, no manual override, no other assist)
  stop_requested -> claimed (one fresh cleanup after read-only preflight)
  claimed -> consumed (one callback attempt, successful or uncertain)
  any active state -> revoked (GUI/manual/legacy stop, takeover, another
      assist, lost foreground/session, expiry, invalid evidence)
  consumed/revoked -> idle only after actual worker finished, tracked
      keys empty, no callback in flight.

Correct cooperative request makes normal_continue false atomically and
starts immutable 0.75 second monotonic cleanup deadline. Wrong/stale
run or owner nonce never stops a different live run. Correct owner
request with missing independent evidence explicitly revokes/release-only.
Claim and callback are consumed before invocation; fresh owner proof
again required at final send edge, one edge only. The revocation Event is
supplied to the sink so a manual revoke after an edge check but before
delivery can be detected; no retry on exceptions, no FSD toggling or
additional jump. A requested zero is not proof the ship's game speed
has settled.

The included make_offline_cleanup adapter binds Protocol to existing
OneShotZero with actual fake independent observations and fake sink.
dispatch_fake is only a synthetic test boundary, not a game key sender.

## Minimal future integration map (not applied)

1. edap_local_cli.py: preserve v1 validation/handlers and exclusive .claimed
   nonce barrier. Optionally add a *separate* v2 parser path for the exact
   stop_and_hold request and an explicitly registered handler(request).
   No generic command args, no auto replay, no other v2 actions. Handler
   absent => reject. The existing API stop remains unchanged.
2. ED_AP.gated_jump_test: only when a validated local exclusive owner proof
   is truly available, create Protocol scope after existing exact arm
   preflight, bind a prospective OneShotZero with the existing raw
   independent collector and *separate owned sink*. Normal active()
   conditions remain mandatory; additionally require normal_continue
   for that owner before normal keys. If owner cannot be established,
   do not create a positive cleanup capability.
3. EDAPGui.cli_stop_and_hold(request): verify current mode is jump and exact
   current run, call Protocol.request_stop_and_hold with fresh independent
   owner proof. Accepted path cooperatively disables normal movement:
   set the engine's normal enable false directly (or use worker-visible
   normal_continue false). DO NOT call legacy set_fsd_assist(False),
   checkbox check_cb, or async exception injection. Retain the GUI busy
   flag and controls until actual worker completion. Result is acknowledged
   request only, not a verified stop or zero. Worker exits normal loop and
   the existing staged OneShotZero may act exactly once if separately proved.
4. Manual action paths: GUI checkbox stop, stop-all hotkey, existing CLI
   stop, other-assist start, and any real takeover detector call
   Protocol.manual_stop before legacy release-only behavior. Their stop
   operation never creates a cooperative ticket. A late manual revoke
   invalidates pending/claimed capability even when normal enabled is
   already false. Actual worker terminal callback reports Idle only
   after proper release/join/cleanup completion, then calls worker_idle
   with actual worker-finished / tracked-release proof. Do not start a
   competing assist merely because normal enabled was cleared early.

## Why this is not yet a production cleanup capability

The existing keyboard hotkey handler monitors specific stop/start
shortcuts only. It does not reliably distinguish every manual control,
keyboard, mouse, joystick/controller axis, other synthetic input or
focus changes. A user clicking Stop is not evidence that they temporarily
grant an exclusive zero operation. Even a low-level keyboard hook alone
does not establish this; Windows global SendInput has a last-check versus
delivery foreground/manual-override race. A Python RLock can serialize
internal ownership state, not atomically bind OS input to one HWND or
prevent physical takeover. Do not treat user confirmation, unchanged
Status, absence of observed keypress or fresh mailbox request as reliable
manual override exclusion.

Accordingly no positive real owner provider, mailbox handler or live
input sink is supplied. If actual local authority cannot demonstrate
exclusive control and override revocation, cooperative stop-and-hold
must fail closed; standard manual Stop releases only. Ask for supervised
external confirmation of the *actual* game state and have the user
manually request zero if appropriate, rather than automatically issuing
it under an unverifiable owner claim. No guaranteed live P0 fix is
claimed until this owner/sink requirement can be met.

## Offline tests
Run from the checkout root, with the project environment:
```powershell
python -B -m unittest -q test_cooperative_owner_protocol_candidate test_cancel_cleanup_candidate test_cancel_cleanup_collector
```
Includes synthetic concurrency, invalid numeric data, nonce provider failure and explicit revocation. No actual game input, live authority, or production handler is installed.
