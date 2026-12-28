# Synthetic telemetry capture / replay (candidate)

Original design inspired only by the idea of collecting related game telemetry in one regression trace; no third-party implementation copied. This is intentionally a test utility, not a feature accessible during game execution.

## Contract

- A fixture root must be a marked temporary directory and all fixture files must resolve inside it. The timestamp epoch is 2000-01-01 UTC, not the current game time. There is deliberately no command-line capture or default Saved Games directory.
- Capture wraps the repository's existing read_events/Cursor and _stable_json readers. The four expected fixture files are Status, NavRoute, Cargo and Market. A journal batch is gathered, all snapshots read twice, then the journal tail checked. Torn/pending, changed, capped or invalid samples produce an empty failure frame; no cursor consumption. No guessed state or fallback to stale records.
- A monotonic injected fixture clock supplies relative nanosecond frame times and timestamps are converted to offsets relative to the synthetic epoch. Bounds: 512 frames, 1 MB serialized trace, 128 journal entries per sample, 600 seconds. Time and byte violations reject without accepting a sample.
- A reduced allowlist preserves flags, selected numeric values and correlation of pseudonymized IDs/names; balances, player identity, unknown strings, raw cursor filenames, offsets, anchors, wall times, and exception text are excluded. Numeric game-shaped quantities are synthetic, NOT eligible to export from actual gameplay. Aliases aren't reversible hashes; they are sequence-local. No actual user telemetry is read.
- Replay validates the trace envelope, monotonic ticks, event continuity, outcome shape and bounds. It uses a virtual clock with no sleeps; each run yields JSON copies in the same order. No game input, live recording, network, CLI action dispatch, or changes to a live observer.

## Evidence and integration

15 offline tests pass. The scenario crosses seven stages (load, undock, jump, supercruise exit, dock, buy, sell), identifies the same synthetic destination/commodity across records and snapshots, and generates the same bytes across independent recorders. Tests demonstrate failure of mixed snapshot generations, journal additions during capture, truncated rotation, replaced journal, cap, transient snapshot, and malformed/non-monotonic replay.

Measured full test suite of this candidate: 0.259 seconds. Useful as an offline reproducible adapter sequencing scaffold; no claim of faster game flights or full planner regression parity.

Minimal next step: move utility and synthetic tests under a dedicated offline-test package in a separate reviewed commit, never import recorder from live paths. Add observer assertions for pure diagnostic stages incrementally. This reduced representation deliberately lacks live freshness proofs, loadout, coordinates, exact market/system identity, absolute account balance, and ship-specific evidence; never pass it to live planners or game input. A complete offline planner regression would instead use a richer explicitly synthetic test fixture adapter with a fake wall clock and hand-authored values, not a redacted user trace. No public raw telemetry samples.

From the repository root:

    python -B -m unittest -v test_telemetry_replay

All fixtures are synthetic temporary files; no gameplay is recorded.
