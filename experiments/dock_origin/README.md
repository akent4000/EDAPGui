# Explicit verified dock-origin trade admission (offline staged candidate)

This does NOT mark a ship's flight or servicing complete from a Docked flag.
No live game capture, input, real registry, migration, production/public edit or
automatic restore. The supplied proof is a read-only adapter contract; tests
use synthetic records/windows/status/cargo and private temporary directories.

## Task schema and route interface

Version 1 route-first parser and RouteTask flight path are unchanged.
Version 2 explicit origin uses the actual parser and a DockOriginTask subtype:
- origin.kind = verified_dock; exact system, system_address, station, market,
  ship_id; service_policy = trade_only_no_service_claim;
- exactly one buy/sell stage at that origin; explicit amount, price limit,
  buy budget and stop reserve/fuel/time; cycles = 1.
- Aircraft-like route flight, departure, multi-order, cyclic use not enabled.
  No StationTask is created or marked ready, no arrivals/milestones/service
  receipts invented. Admission changes DOCK_ORIGIN_ADMISSION -> TRADE_READY
  only after exact evidence and durable owner CAS; historical route version 1
  still exposes genuinely completed station via the same TradeOrigin interface.

## Evidence and owner binding

dock_origin_admission.validate checks complete single latest .01 journal
beginning Fileheader, unique exact current LoadGame, matching ship Loadout
before actual Docked; exact SystemAddress/system/station/MarketID and advertised
commodities service, no taxi/multicrew, safe current docked main-ship status,
no danger/native assist, fresh exact window before/after, current stable
Status/Cargo pairs, no incomplete/advanced tail, current account/cargo/fuel
scope and enough capacity/credits at max price or sale inventory. The cursor
must contain a real SHA-256 anchor schema; production reader must establish
actual file/complete-line anchor consistency. Initial conservative policy
refuses Location-only startup, multi-file journal rollover, contradictory
session/ship changes and any unrecognized/transaction event after Docked.
Those are deliberate blockers, not synthetic proof substitutes.

Admission does not claim price/stock, servicing done, current dialog, physical
manual-input exclusion or submission authority. The stage still requires
fresh Market-open event AFTER admitted cursor plus actual market/confirmation
evidence. Bridge verifies exact previously admitted dock event file/offset/
sequence/data, route owner and revision, exact original cargo inventory/
capacity/balance/fuel, benign journal tail, and existing actual registry
TradeRuntime prepare/claim/receipt. Dedicated coordinator separately binds
admission scope (HWND/PID/session/ship) to actual current owner scope.
Old RouteTask direct authorize_trade/observe_trade are refused for v2; no
parallel claim, no synthetic service state, exactly one durable runtime claim.

admit takes an existing reconciled Registry and actual Owner and checks
canonical prior route-checkpoint bytes + exact manifest digest/revision. The
existing route generation reservation (last_reserved_revision) is consumed
BEFORE validating evidence or writing next route checkpoint; it is an
admission-attempt reservation, not a commodity order. Invalid/stale evidence,
crash before/after file publish, or interrupted admission blocks ordinary
review/close/order and rebuilding the same Task under the same owner.
On success fsync/replace next checkpoint under registry lock, actual
Registry.advance_route digest/revision CAS, then mutate in-memory RouteTask.
Bridge requires admitted revision and specifically consumed prior route
generation; direct manual _accept + public advance without reservation
cannot create a usable bridge. A restarted Registry object cannot reuse old
Owner epoch. Explicit external reconciliation is required on interruption;
no recovery that invents evidence. This is a cooperative Python contract,
not a filesystem/OS security boundary against arbitrary state mutation.

Remaining live blockers: full writer quiescence/migration proof, independent
actual current journal/window/status adapter with measured freshness, service
policy acceptance, real current selected-dialog/quantity confirmation provider,
new final screenshot after durable ISSUED, genuine manual takeover monitoring
and separate owner-bound input sink. Version 2 intentionally allows ONLY
trade-only admission; if servicing is required, use genuine verified service
gate or a regular executed route. No actual game action is enabled here.

## Review and tests

build_dock_origin_patch.py reads public/current selected checkout and generates
isolated modified copies of elite_task_plan.py, route_task_orchestrator.py,
route_single_claim_candidate.py, dedicated_route_fence.py plus dock_origin.patch.
The new dock_origin_admission.py is a separate staged file. Source diff is
review-only, git apply --check passes against source checkout. Do not copy
isolated full sources over production; review exact patch and new module.
For execution tests, place staged dir first on PYTHONPATH/sys.path and use
existing public dependencies with Python -B. Tests cover explicit parser
scope, v1 compatibility, actual read_events on synthetic complete-line journal,
negative identity/status/cargo/cursor/owner cases, repeated/restart admission,
crash before/after file CAS, fabricated unreserved admission, mismatched
dedicated scope, altered cargo, and actual RegistryTradeStore/TradeRuntime
fake one-order commit through the patched real RouteTask without station flight.

From the repository root, generate isolated copies and run the combined tests:

```powershell
python -B experiments/dock_origin/build_dock_origin_patch.py
git apply --check experiments/dock_origin/dock_origin.patch
python -B -c "import sys,unittest; from pathlib import Path; sys.path.insert(0,str(Path('experiments/dock_origin').resolve())); suite=unittest.defaultTestLoader.loadTestsFromNames(['test_dock_origin_admission','test_route_registry_candidate','test_route_single_claim_candidate','test_dedicated_route_fence']); sys.exit(not unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful())"
```

The generator refuses to overwrite the input source root; generated copies/patch are ignored, never used by the running application by default.
