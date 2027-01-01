# Warm Type-9 private read-only observation adapter (candidate)

Purpose: compose existing exact dock/session/window/status/profile validators, fixed neutral recognizer, current full proof candidate and repair-only cached line recognition into a warm in-memory evidence adapter for the pure ServiceNavigationReview. No sender, no UI control, no ServiceGate, no executable approval, no file/checkpoint/screenshot writes, no automatic capture on import or construction.

## Caller contract

Instantiate WarmType9Observer(directory=..., graphics=..., scope_reader=..., capture=..., window_reader=..., line=..., ocr=...). Scope is the same explicit separately reviewed local scope file as type9_service_review_cli. Caller must explicitly establish DPI context before any real window query and provide trained/cached LocalLineOCR and existing isolated OCR reader; both are already initialized outside the evidence interval. Explicit trusted current game-client capture and window adapters only (for future supervised use, game_hud_diagnostic.live_frame/windows_reader). This module provides no default live adapters or CLI. The module itself performs no automatic capture.

- construction warms current exact context without capturing;
- observation('neutral'|'full') acquires exactly one new frame through the supplied independent capture, checks and copies it, performs exact current same-frame neutral/full proof, independently attests current context after recognition and returns private typed Observation;
- current_context() independently checks current context for diagnostic token consumption without capture;
- caller may feed Observation to ServiceNavigationReview.observe and current_context to its consume method, which are still diagnostic-only. Never use public redacted CLI output (no frame/cursor/identity proof), never pass old saved image as a live capture or fake timestamps.
- No automatic retries. Any failure permanently blocks observer instance; actual caller must stop and independently reassess. No new gate from old Docked or previous service receipt.

## Exact context and reduced parsing

Initial dock_context validates the actual session/Docked/type9 visit. A genuine dock cursor is derived from the exact complete Docked line end + anchored bytes, same current journal file required (navigation contract). First current profile is independently resolved by existing live_hud_profile.resolve_profile. Actual session language and ship plus complete journal file identity and anchored tail are retained only while those identities are unchanged. Each witness rechecks unchanged anchored journal and whole file metadata before and after, recomputes current graphics layout/profile using actual cached session identity and existing profile selector, checks exact stable private reviewed scope and profile registry/generations, validates status before/after, and checks exact foreground window. Thus full journal parsing/profile resolver initialization is not repeated on every observation, but no stale cached actual profile may be reused across changed generation.

Status semantic fingerprint hashes every status field except authentic timestamp. Stable unchanged raw status after actual Docked may be old as existing read-only review permits; it is checked against unchanged actual current session and exact window on every witness. If the stable raw generation changes, permit only independently read coherent semantically identical data, strictly advanced mtime, nonregressed authentic timestamp, and both new timestamp and mtime within 1.5s of real wall time. Stale rewrite or unrelated field change fails. No timestamp edits or assumed identical generation. DockIdentity.status_fingerprint here is the verified full semantic fingerprint, not a raw generation fingerprint: the in-memory adapter explicitly enforces the raw generation transition before supplying it.

Real monotonic and wall clocks have no fake injection option. Windows monotonic tick granularity can cause two genuine independent reads to share a timestamp; wait at most 50ms for authentic clock progress, never fabricate a timestamp. Capture must timestamp during the explicit call and be strictly newer than prior actual capture. End-to-end age from captured timestamp is <=1.5s after all proof and final context work. Any slow OCR/context, changed journal or frame/window/profile rejects. Diagnostic durations use perf_counter for accuracy but never replace the actual proof clock.

## Evidence and limits

10/10 tests pass in 3.066s. Full pure navigation sequence neutral→restock→repair→refuel using actual existing profile resolver against synthetic local graphics/profile registry and actual temporary game-shaped journal/status files, real clocks, synthetic frames and fake OCR/window/capture only. Fresh coherent timestamp-only Status generations accepted with same semantic identity; stale rewrite, semantic change, old capture stamp, slow OCR (actual 1.55s sleep), foreign window, changed graphics generation, journal advance/rotation, missing expected profile blocked. Real existing resolver instrumented and invoked exactly once over full four-observation sequence. No actual user game state or private local profile read in these tests.

Measured synthetic warm context 41.5ms; witnesses 3.5–28.9ms including actual tick wait; recognition 25.7–28.8ms (fake OCR), all measured frame ages 47ms. Real OCR initialization and actual game frame capture are explicitly not benchmarked here. Caller would initialize both cached OCR readers once before the warm review. Actual saved fixture OCR measurements from other candidates cannot be added precisely to these synthetic measurements or claimed as real end-to-end speed.

Run from repository root:
    python -B -m unittest -q test_type9_service_warm_observer

The observer is standalone and does not change the live controller. It provides no sender or live control.

## Supervised live diagnostic

A separate operator-owned diagnostic used the actual warmed OCR, independently verified PMv2, genuine current game-client frames and an allowlist of directional menu moves only. Neutral, refuel, repair, restock, and restored neutral were recognized in 4.781 s (five frame ages 0.469-0.875 s, strict original 1.5 s limit). Model initialization took 13.687 s on that run; warm time excludes it. All three labels indicated already-full services; no Select, payment, purchase, departure, or new receipt. No sender, private calibration, game frame or game identity is included here. This is a supervised diagnostic, not a fully autonomous runtime or payment test.
