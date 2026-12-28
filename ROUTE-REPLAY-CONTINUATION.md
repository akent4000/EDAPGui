# Published fork 620467d — offline route continuation boundary

Only new synthetic tests and notes; no modifications to production/public tree, no live/game input, no real account or saved game reads, no new executor.

## Existing coverage (avoid duplicating)

test_route_task_orchestrator already drives the RouteTask state machine through two preplotted jumps, station target/SCA/alignment/recovery, docking, exact three service debits, opt-in market buy reconciliation and commit. test_route_departure_contract extends that generated fixture with exact next map route/target receipts and a native departure PREPARED checkpoint. It explicitly asserts dispatch_available=false and automatic_resume=false. test_departure_task_runtime separately tests pure native launch claim and observed completion/uncertainty. test_telemetry_replay separately tests bounded reduced-schema trace capture/replay.

## New reproducible gap

test_route_replay_continuation reuses the exact published mock route/station/trade handoff, rather than recoding that scenario. It invokes the existing pure standalone departure claim (not dispatch_once; no sender, fake callback or actual input) with fresh mock selected label, then independently generates observed active, exact Undocked, and two distinct clear/settled frames 0.7s apart. The standalone checkpoint becomes COMPLETE, carries the exact Undocked identity and a later cursor.

However the actual original RouteTask object remains DEPARTURE_PREPARED, index 4, with fly_to_system as next pending stage. Original route checkpoint remains identical byte-for-value, its cursor is behind the completed departure cursor, automatic_resume and autonomous_route_verified remain false. Both begin and authorize_jump refuse at this phase. There is no API to feed a completed departure checkpoint back into the route. Wrong station Undocked yields standalone UNCERTAIN and still no route resume.

This is the most important coordination gap, not an unexplained flight failure. The components work independently but the safe handoff back to the next segment is not integrated. No unsupported mutation/index advancement/second RouteTask instance was attempted.

A future reviewed continuation contract must accept only a durable exact issued→reconciled COMPLETE lineage from the original prepared handoff (task digest, index, committed trade event, exact route and target receipts, token/revision, original dock/ship identity); validate the exact complete current-session journal tail and one Undocked receipt, distinct fresh native active / clear-settled evidence, current loadout/resource/target identity and no uncertainty/intervening transaction; verify and report whether the handoff is coherent, without mutation or next-step execution. This is a proposed diagnostic boundary, not implemented here.

## Reduced telemetry is not suitable for planner evidence

A separate entirely artificial 17-event synthetic-epoch/virtual-clock trace covers load→jump→dock→services→market trade→new route→undock. Recorder/Replay preserves order and sequence, yields deterministic output on two replays. Concrete tested omissions: Loadout, DockingRequested, DockingGranted, BuyAmmo reduce to Other; Modules/ADC, LandingPad, StationServices, Taxi, Cost/Amount, balance, absolute timestamps and raw anchored cursor identities are absent; FSDTarget.Name aliases in the commodity namespace unlike NavRoute.StarSystem. Independent visual proof is not part of the schema. These are expected privacy/diagnostic restrictions of reduced v1, not a basis to invent omitted evidence or weaken live validators.

A rich synthetic test fixture may provide explicit fake observations, exact synthetic states and anchored synthetic journal records independently of the reduced trace. Do not extend public trace exports with real private account data or hydrate a live planner from this redacted trace. Test-only coordination above uses existing rich synthetic fixtures.

## Tests

At published HEAD 620467d: new 3/3 tests passed; the relevant combined suite passed 48/48 in 0.930s. No real-time flight benchmark or autonomous loop completion claimed.

## Exact proposed READ-ONLY handoff verification (no automatic continuation)

Publication files only:
- test_route_replay_continuation.py (copy to repository root; synthetic fixtures only).
- README.md (optional copy to root as ROUTE-REPLAY-CONTINUATION.md).
No actual journals, snapshots, screenshots, logs, route/task checkpoint files or environment-specific artifacts. In a clean public checkout with existing dependencies installed, after copying these two files:
    python -B -m unittest -q test_route_replay_continuation test_route_departure_contract test_route_task_orchestrator test_departure_task_runtime test_telemetry_replay

A narrow future verifier should take immutable original RouteTask snapshot, original prepared DepartureHandoff, independently preserved synthetic/actual evidence lineage, and separately current independent context. Return only diagnostic verdict/reasons, never mutate/advance RouteTask, write CAS, call dispatch_once, begin/authorize_jump, infer a missing receipt, or trigger next action.

Required checks:
1. Original route phase exactly DEPARTURE_PREPARED; index/task digest and original handoff exact; prior trade commit index=index-1, committed event ID, actual quantity and cursor as originally reconciled; completed station/service receipt, no unresolved trade/station/jump action; original route cursor equals prepared handoff's cursor. Exact route/target receipts and direct next system match next fly_to_system task stage.
2. Original prepared checkpoint integrity and immutable baseline (task next system/current dock station+market, ship+ADC/loadout, current session, cursor), original token and prepared revision. Require independent durable issuance/observation lineage, not merely an asserted terminal COMPLETE checkpoint. Missing/ambiguous lineage is a blocker. No recreate/restore/claim of a real action.
3. For each supplied evidence transition, run existing pure claim/observe on a copy only, with the originally captured timestamps, exact immutable evidence and recorded journal batches; compare returned checkpoint including token, revision, phase, cursor and reason to the durable record. Reject gaps, duplicate tokens/Undocked, cursor/session/identity mismatch, wrong station, altered evidence, timeout or UNCERTAIN. Existing pure replay is diagnostic; no callbacks.
4. Require verified terminal COMPLETE with exact one Undocked receipt, native active independently seen, two distinct fresh station-clear/settled frames separated >=0.5s, unchanged target/ship and original deadline respected at observation time. No HANDOFF/UNDocked alone may substitute for complete. Cross-check final anchored cursor against full exact current journal/session, no unexpected transaction/further travel or stale state after observed clearance.
5. For a current-context verdict, independently attest exact foreground current client and fresh view (existing <=0.5s bound), main-ship current origin and selected intended next-system target, no dock/gear/masslock/unsafe state, exact current ship/loadout, resources/reserve, coherent current status/journal and original route time/fuel limits still satisfied. A historical completion may be reported as historical only if current context unavailable; never extrapolate a next-step readiness claim.
6. Result is a read-only diagnostic (e.g. handoff_verified=true, current_context_verified=true/false, dispatch_available=false, automatic_resume=false, next_pending_index unchanged). Emit no executable token. No next jump/handoff invocation or route index advancement. Separate future reviewed integration would need its own durable one-use consumption/CAS and dedicated runtime; none is proposed or implemented as part of this verification test.
