# Synthetic-only departure handoff consistency review — ed598d7

This bounded candidate is a read-only test aid, not a live durable proof or continuation executor. Current public RouteTask exposes only a PREPARED handoff, with no independent durable issuance/observation lineage API and no way to consume a completed departure. The new review explicitly accepts only a supplied artificial SyntheticLineage of version edap.synthetic-departure-lineage.v1. It never authenticates real persistence, journal bytes, HUD evidence or a live action. An internally consistent fabricated lineage is not proof of actual gameplay.

## Input and contract

review_synthetic(route_snapshot, task, handoff, lineage, current=None) accepts the original immutable artificial RouteTask snapshot and parsed task, its exact prepared DepartureHandoff, independently specified artificial prefix/prepare/issued/observation samples, and optional separate SyntheticCurrent evidence. It copies bounded artificial inputs (max 64 observations / 5000 journal records, no production or file access) before replay.

- Original phase exactly departure_prepared, unchanged next stage/index/task digest (re-parse canonical task), no pending trade/jump/unconfirmed arrival, exact prior committed trade receipt and completed station service checkpoint, exact original dock/ship/ADC baseline and anchored-shaped synthetic cursor, next system route/target receipts.
- Synthetic prefix includes explicit service event identities, ordered costs/amount, debit reconciliation with existing repair one-credit case. Missing receipts are refused, not inferred. The earlier published mock departure prefix had Music placeholders; tests add explicit known artificial receipt and loadout fields. Already-full service visual proof lineage is not represented and therefore intentionally unsupported by this verifier.
- Existing pure read_baseline, prepare, claim and observe are replayed on copies only. Every artificial recorded checkpoint must exactly equal the computed result; prepared token integrity, issued revision, original deadline/route limits, continuous cursor, exact selected target/ship/window, distinct newer frames, unique event identities, one exact Undocked, native-active and two settled station-clear frames >=0.5s. No callback, dispatch_once, CAS or actual claim/dispatch.
- Optional current artificial context is checked independently of historical lineage: later distinct fresh current view (<=0.5s), exact same ship/window/origin and target, normal non-docked, non-masslocked state, current status timestamp, exact full unchanged synthetic session prefix + observed suffix and terminal cursor, raw route, resource/reserve/fuel-capacity consistency. No unseen extra record/further travel. Current context missing or invalid does not invalidate historical synthetic consistency but cannot be treated as current evidence.
- Returns fixed diagnostic Verdict; synthetic_completion_verified / synthetic_current_context_verified mean only consistency of supplied artificial evidence. durable_lineage_verified, live_context_verified, dispatch_available, automatic_resume and authorization are ALWAYS false. No token, no actual action, no state writes, no route index advancement, no next-step call. Repeated read-only calls have same result and no consumption semantics. No output contains ship/station/profile/journal identifiers.

This is not a parser for adversarial external files; the schema marker and dataclasses identify the test-only contract, not a security authentication method. A maliciously self-consistent synthetic fixture can pass, by design. Actual durable evidence and real execution integration would require separate independent production provenance and verification; cannot be inferred from this result.

## Evidence

16 new synthetic tests plus the relevant 48 existing coordination/departure/route/telemetry tests: 64/64 passed in 0.643s at ed598d7. Includes correct synthetic completion/current context, missing or malformed independent lineage/current evidence, missing service receipt, tampered original snapshot/task constraints/receipt/target, matching altered prepared checkpoint token, issued token/revision/cursor/ship substitution, terminal uncertainty, duplicate/wrong Undocked, repeated/expired observation, stale current view/status, cross-window/ship/target/cursor/resource mismatch and extra current journal record, bound and no fake already-full evidence. Original RouteTask and all supplied artificial evidence unchanged.

## Publication

Only synthetic_departure_handoff_review.py, test_synthetic_departure_handoff_review.py, and optionally this README (as SYNTHETIC-DEPARTURE-HANDOFF-REVIEW.md) in repo root. No private local fixtures, actual screenshots, journals, task/checkpoint JSON or telemetry.

Clean published checkout with existing dependencies:
    python -B -m unittest -q test_synthetic_departure_handoff_review test_route_replay_continuation test_route_departure_contract test_route_task_orchestrator test_departure_task_runtime test_telemetry_replay

No production/public tree edits or real game state access.
