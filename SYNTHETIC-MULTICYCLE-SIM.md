# Synthetic-only continuous multi-cycle route simulation

This offline harness demonstrates coordination of the existing pure validators, not a game executor. It uses no real journal, screenshots, account, network, game installation, UI, input callbacks or live command. The artificial systems, station names, IDs, credits, cargo, FSD evidence and times are invented, independent of all private account data. All outputs have synthetic_only=true, authorizes_input=false, automatic_resume=false.

## Architecture

One virtual state is carried across every segment: system, balance, cargo inventory, fuel, virtual clock, one contiguous Record/Cursor journal, unique synthetic trade effects and a hash-linked stage ledger. Initial journal contains one LoadGame and one Loadout only. Each site alternates simulated buy 2 at 100, sell 2 at 135, with 6 service credits per leg (refuel 2, repair 3, restock 1). The synthetic commodity is intentionally fictitious. A full cycle's net is 2×(135−100)−2×6 = 58 synthetic credits. The fictitious ship consumes 1 fuel per hop and refuels to 16. No market forecast or actual game income is implied.

For every leg:
1. Revalidate exact prior synthetic boundary (complete journal cursor, route/target receipts, origin, destination, virtual ship, balance/cargo/fuel and time).
2. Existing RouteTask begin/authorize_jump/observe_jump/confirm_clearance, in explicitly supervised-operator fixture mode (no dispatch).
3. Existing StationTask via RouteTask enter_station/observe_station/authorize_docking, with invented already-active SCA and fresh exact station proof, DockingRequested/Granted/Docked events.
4. Existing ServiceGate through RouteTask authorize_service/observe_station receives explicit invented service events with exact cost and resource deltas.
5. Existing trade prepare/claim/observe through RouteTask authorize_trade/observe_trade; independently generated virtual effect applied only once per synthetic token, even when simulated receipt is wrong/missing. No retry; subsequent virtual legs are blocked. Each exact confirmed journal receipt is unique.
6. Existing RouteTask prepare_departure, pure departure claim/observe, active/Undocked/two distinct clear observations, independent current context and existing review_synthetic. All synthetic-only authority flags remain false; original RouteTask snapshot remains DEPARTURE_PREPARED, unchanged.
7. Only this offline harness carries the validated terminal virtual state to a fresh independent RouteTask for the next leg. Original production task cannot consume completion, so this is not a production route continuation, durable real receipt, live operational readiness or a fix of production ownership.

The stage ledger contains start/end virtual seconds, resource snapshots, exact synthetic record identities and hash links. The artificial journal carries actual contiguous synthetic byte-length offsets and sequence numbers, with a deterministic hash-chain anchor (not the real game journal anchor algorithm). Each successful boundary includes the whole synthetic journal, checkpoint, ledger, effects and context. CLI summary omits bulky data; checkpoint JSON and the Python simulate() return contain all of it.

## Restart and failures

Only a verified completed-leg boundary can be saved using an exclusive new checkpoint JSON file (flush/fsync, never overwritten). To recover, the harness deterministically replays pure fixture validators from the initial seed to that boundary, compares the full serialized artifact and continues the single virtual state; no persisted or external operation is submitted in replay. A rehashed damaged artifact, partial bytes, schema/count mismatch or duplicate JSON key is rejected. Tests exit a separate synthetic Python process abruptly with os._exit(79) *after* a fsynced boundary, then continue from that exact copy in another process. This tests deterministic virtual replay at known committed boundaries, not true power-loss/filesystem atomicity or production crash recovery. It also cannot prove an unseen external effect or detect rollback to an older valid checkpoint in a different process; no real effects exist here.

Five synthetic fault scenarios (duplicate trade receipt, wrong market receipt, unexpected service event, wrong Undocked, trade effect with missing receipt/deadline) stop the current leg with conservative unknown_requires_review=true, preserve its one virtual effect if it occurred, refuse later legs/retry and refuse checkpoint export. A stopped report has no last_completed_boundary. Boundary drift rejects before the next effect. Current state and journal remain visible for offline diagnosis. No actual continuation after a mid-leg unknown operation is claimed.

## Verification

Public dependency checkout: 4a101c67ee6b007bf2b14c21ad2bd194523c0fba. Nine new tests plus relevant 64 existing synthetic route/departure/replay assertions: 73/73 passed in 9.594 s.

Three complete cycles = 6 legs, 107 contiguous journal records, 6 unique synthetic effects and 6 confirmed receipts, credits 1000→1174, cargo sequence 2→0 repeated 3 times, final fuel16; 503 virtual seconds, partitioned into 5 initial setup + 36 navigation + 348 station/dock + 54 servicing + 12 trade + 48 departure. These durations are deliberately assigned fixture inputs, **not measured gameplay nor a speed forecast**. Warm standalone test-harness real elapsed ~0.06 s on one run, not real capture/model/game timing. Eight cycles = 16 legs, 277 records, 16 unique effects/receipts, final virtual credits1464; 1333 virtual seconds. All 0..6-leg restart boundaries compare byte-for-value against uninterrupted three-cycle result. Both normal process exit and real abrupt synthetic subprocess termination after the fsynced checkpoint were tested. Mid-leg unknown actions deliberately cannot resume.

## Reproduce

Publish only synthetic_multicycle_sim.py, test_synthetic_multicycle_sim.py and this README (as SYNTHETIC-MULTICYCLE-SIM.md) in the repository root. No private local fixtures, saved checkpoints or other files.

From the clean public checkout after copying these files, using the existing Python dependencies:

    python -B synthetic_multicycle_sim.py --cycles 3
    python -B synthetic_multicycle_sim.py --cycles 8
    python -B synthetic_multicycle_sim.py --cycles 3 --stop-after-legs 3 --checkpoint virtual-checkpoint.json
    python -B synthetic_multicycle_sim.py --cycles 3 --resume virtual-checkpoint.json
    python -B synthetic_multicycle_sim.py --cycles 3 --fault duplicate_trade_receipt --fault-leg 3
    python -B -m unittest -q test_synthetic_multicycle_sim test_synthetic_departure_handoff_review test_route_replay_continuation test_route_departure_contract test_route_task_orchestrator test_departure_task_runtime test_telemetry_replay

The fault CLI returns nonzero intentionally. Successful checkpoints are optional, explicitly named, never overwrite a file. No production/source changes or game state access.
