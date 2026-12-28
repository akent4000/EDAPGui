# Independent final observation AFTER durable ISSUED — synthetic candidate

No real game, UI capture, native input, production edit or live registry.
Synthetic-only profile and fake image provider. No publication or installation.

## Contract

- Existing actual RegistryTradeStore remains sole issuer and TradeRuntime
  performs exactly one prepare/claim/receipt. MirrorStore starts a hard 0.25s
  global final-observation deadline immediately after actual durable ISSUED CAS
  returns, BEFORE its readback/adoption. The old runtime's final foreground
  and old-fixture sanity checks remain additional conservative checks.
- Configured FinalObservationGate must call independent capture_provider once
  after issuance (no expected old frame/order/labels passed to that function).
  Require a new typed capture identity, distinct fixture object and PNG digest,
  strictly newer acquisition timestamp, exact scope, same validated HWND/PID/
  client geometry and synthetic profile, acquisition monotonic/wall brackets
  after actual issuance. Synthetic fixtures differ only outside relevant body;
  exact relevant body pixels compared byte-for-byte, all required synthetic
  station/side/commodity/quantity/price/total/confirmation/balance/cargo roles
  lie in that body. Any change, missing capture, wrong schema/profile/window,
  old/replayed image, blank/malformed frame, stale evidence => no fake edge.
  Identical full PNG conservatively rejected; independent real acquisition
  provenance would be needed before permitting identical image bytes in live
  UI. A synthetic profile does not establish a real HUD calibration.
- Bridge invokes actual Runtime._evidence with NEW fixture; same independent
  dialog verifier reads only that PNG, actual reader independently supplies
  current market/cargo/status and complete exact baseline/context. Existing
  runtime trade validation rechecks price, plan state, cargo/balance, exact
  issued permit, and actual Registry owner route revision/digest. Final gate
  binds new fixture+full evidence digest to actual issued ledger/token/owner.
- Global deadline includes actual registry readback, both images decoded,
  source callback, fresh dialog/context verification, foreground checks,
  actual coordinator checks and stop-monitor reads. Additional existing
  coordinator .25s local clock cannot reset post-ISSUED deadline. Clock
  reversal or discontinuity, delay, manual revoke or missing healthy scope
  stops before fake action, leaves ISSUED uncertain, never retries.
- The configured fake edge requires synchronous edge(fake_action), not a
  detachable boolean permission. The coordinator rechecks actual registry
  owner, marker, exact permit and evidence immediately before consuming one
  edge and invoking fake action. No saved/foreign-thread/repeated edge. A fake
  callback that returns without consuming the gate is uncertain. Real OS-send
  timing/TOCTOU and physical exclusivity are not established by this API.
- Existing no-gate Bridge/Coordinator remains historical offline compatibility
  only; no fallback if configured gate fails. A future production path must
  require the final provider explicitly rather than permit old path.

## Tests and timing

build_final_observation_patch.py reads selected public checkout and writes only
isolated Bridge/Coordinator copies plus review-only final_observation.patch.
The final_observation.py module is a new staged file; patch not applied.
Python -B, staged directory first in sys.path/PYTHONPATH, public dependencies.
20 synthetic tests cover one durable claim + one fake edge + exact receipt
commit, distinct capture, changed body/context/dialog, missing/old capture,
wrong profile/window/bracket/digest, provider/mirror-readback/edge timeouts,
manual revoke and monitor delay, context mutation, clock jump, detached
boolean edge. No actual OS input.

benchmark_final_observation.py uses actual monotonic/wall-correlated clock and
actual temporary RegistryTradeStore/Bridge/dedicated locks, 200x100 synthetic
PNG and fake verifier+reader. Five observed post-ISSUED-to-fake-edge samples:
140, 125, 141, 125, 172 ms (min 125, median 140, max 172; all five below .25s).
This leaves just 78 ms in the worst synthetic sample for real capture,
real OCR and larger current journal (NOT included; not measured here).
Consequently no claim real live provider can meet .25s. Actual full-size
capture, model/OCR and independent manual-override proof remain blocking
until measured with explicit read-only approval. If full provider cannot
meet .25s, optimize pre-claim warm-up/immutable relevant-body validation and
bounded incremental data reads, or refuse the real action; do not extend
the deadline, fabricate capture provenance, use a stale image or weaken
identity/owner/manual override checks.

Diff is based on current public Bridge/Coordinator before optional dock-origin
patch; if combining, review exact source changes and retest. No autonomous
live controller or real game readiness is implied.

From the repository root, generate isolated copies and run the combined tests:

```powershell
python -B experiments/final_observation/build_final_observation_patch.py
git apply --check experiments/final_observation/final_observation.patch
python -B -c "import sys,unittest; from pathlib import Path; sys.path.insert(0,str(Path('experiments/final_observation').resolve())); suite=unittest.defaultTestLoader.loadTestsFromNames(['test_final_observation','test_route_single_claim_candidate','test_dedicated_route_fence']); sys.exit(not unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful())"
```

Generator refuses to overwrite the input source root; generated copies/patch are ignored. This is a separate synthetic test experiment, not loaded by the current application.
