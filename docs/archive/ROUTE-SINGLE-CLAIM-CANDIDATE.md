# One durable trade claim and route receipt (offline candidate)

This candidate is not an executable game controller. It does not initialize or
migrate a registry; all tests use synthetic journal records, fake screenshots,
fake callbacks and a temporary directory. No production source changes.

## Contract

- Caller already has one reconciled Registry, exact Owner, a real RouteTask
  ready for trade after its exact station/service stage, and matching immutable
  route-checkpoint.json bytes in that registry's private root. No restore path.
- One actual RegistryTradeStore reserves the route checkpoint generation and
  persists the canonical TradeRuntime PREPARED and ISSUED tasks. The bridge
  mirrors only exact durable returned tasks. RouteTask.authorize_trade and
  RouteTask.observe_trade are never called; neither is an independent claim,
  prepare or observe. Original TradeRuntime still does these operations.
- Route evidence (exact current stage, station/dock record, ship, fresh market
  record, contiguous journal, safe flags, resources and balance) is checked
  alongside Runtime's own independent fixture/foreground/market/cargo proof.
  After durable issuance, reread independent market/cargo and route evidence,
  compare plan inputs, and recheck foreground, freshness, exact ledger/permit.
  If any check fails, no callback. An attempted callback is one-shot even if
  it raises or is interrupted. Runtime BLOCKED/WAITING states mirror the ledger.
- Postflight accepts only exact journal from the issued baseline. Runtime
  reconciles exact receipt, cargo, amount, price and balance. Route checks the
  actual receipt identity, exact order, matching committed ledger and registry
  roster under the registry mutation lock. No second trade observation/claim.
- Before a trade, the route checkpoint file remains at the pinned generation;
  the reserved order ledger is its durable pending state. Pending RouteTask
  fields are mirrors, not a second authority. Following verified COMMITTED,
  write a next route checkpoint in a private temporary file, fsync and atomic
  replacement under the registry lock; then use Registry.advance_route's actual
  checkpoint digest/revision CAS. Only after both writes succeed is the route
  instance advanced. Any failure/crash is terminal; no automatic recovery.
- If crash occurs between file and manifest commits, their digests disagree
  and reserved route revision prevents ordinary review or next order. The
  ledger and route checkpoint are retained for explicit manual reconciliation.
  If crash after complete durable writes, the new process still cannot reuse
  the owner's epoch. Reconciliation must inspect both durable records.
- Existing legacy route methods remain available in original class; callers
  must exclusively use this bridge for a staged trade and prevent other writers.
  Python object references and injected callbacks are trusted cooperative
  boundaries, not a sandbox or OS-enforced ownership. No real foreground/manual
  takeover exclusion, production input binding, external checkpoint discovery,
  global legacy writer fence, route restore or live authority supplied.
- Current candidate uses a single route-checkpoint.json per private registry
  and cooperative process ownership; do not make a live registry from an empty
  file scan. All existing commands and legacy input paths remain separately
  subject to the deployment audit.

## Tests

From the repository root,
then use the existing venv Python with -B and unittest:
  python -B -m unittest test_route_single_claim_candidate.BridgeTests -q

Test fixture imports are existing public synthetic test_route_task_orchestrator
and public test_route_registry_candidate only. They exercise the real RouteTask
previous milestones and actual RegistryTradeStore/TradeRuntime. No game I/O.
