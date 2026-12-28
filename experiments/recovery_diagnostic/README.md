# Read-only durable recovery diagnostic (one admitted dock-origin trade)

This is a diagnostic reader, not a recovery executor. Use an explicit consistent offline copied snapshot directory. No default path, live game, current account, input, registry creation, write lease, checkpoint repair, migration, permit, owner restoration or automatic resumption. It depends only on the already public `route_registry_candidate`, `trade_task_runtime`, `trade_task_orchestrator`, and `trade_snapshot_adapter`; no duplicate copies of those modules. The CLI intentionally emits a JSON diagnosis with `authorizes_input=false` and `automatic_resume=false` in all cases. Outputs are diagnostic, not trusted control input.

## Verdicts

- `re_review_required`: admitted but no ledger, or exact PREPARED ledger. No durable issuance found in this exact bounded artifact roster; external review still needed, no retry permission.
- `unknown_external_action`: ISSUED / WAITING / BLOCKED ledger. Durable records alone cannot establish whether the external action occurred. In the actual test matrix, ISSUED before capture, after simulated effect but before callback return, and after callback return all classify identically.
- `committed_checkpoint_stale`: actual committed receipt exists but exact route checkpoint is still rev 1; receipt not adopted by route.
- `checkpoint_manifest_mismatch`: committed receipt and rev 2 file agree, exact reconstructed rev 1 equals manifest, but manifest remains at old revision. Terminal, not an instruction to advance manifest.
- `both_durable`: exact committed receipt, route file and manifest rev 2 agree; still requires external reconciliation. No old owner can be resumed.
- `migration_required`, `uncertain_write`: terminal conservative refusal when manifest explicitly has no migration receipt or has pending write intent; no positive conclusions from partial evidence.
- `inconsistent_or_unsupported`: unknown, malformed, contradictory, stale lock, changing, or unsupported artifacts. No knowledge of execution asserted.

## Identity checking

Uses existing Registry parser and read-only roster checks, stable bounded bytes, exact inventory/digests, old owner digest, task digest, dock scope/event/session and cursor order, stage/order/ledger identity, exact baseline cargo/balance/capacity, active/pending manifest shape, and committed event/token identity. Requires one admitted dock-origin trade (schema 1 checkpoint with explicit v2 admission, one stage, one route, no historical ledgers). For completed file, compares exact canonical embedded task with actual ledger, verifies event is inside post-observation cursor after issued baseline, reconstructs the earlier admitted rev 1 file **in memory only** and compares its hash to the ledger filename; mismatch-to-manifest case verifies original prior hash as well. This catches accidental or partial substitutions even if a checkpoint digest is recomputed. It does NOT prove authenticity against an actor rewriting the whole coherent chain, establish historical journal anchor contents, confirm actual current game state or external fill, distinguish missing action from lost receipt, or provide OS locks/manual override guarantees. Reads are repeated and lock presence checked before and after; use a quiescent copied directory since a lockless reader cannot exclude all concurrent ABA races. Stale lock or unknown history remains unsupported, not silently deleted. Full multi-order route recovery requires a separate explicit schema/proof protocol.

## Reproduction

From the checkout root, run `python -B experiments/composed_crash/run.py --recovery`. This composes the prior published candidates into a temporary directory, invokes the crash worker on disposable synthetic fixtures and runs the recovery tests. No duplicated source modules.

For the diagnostic CLI only, use an explicit copied snapshot with the public checkout on PYTHONPATH:

```powershell
$env:PYTHONPATH = (Get-Location).Path
python -B experiments/recovery_diagnostic/recovery_diagnostic.py --snapshot-dir C:\path\to\copied-snapshot
```
Final run: **14/14 unittest methods passed in 32.395s**, including the nine distinct real subprocess crash cases from prior experiment, explicit CLI, terminal migration/write intent, and malformed/tampered cases (recomputed checkpoint digest wrong owner/task/account, changed embedded receipt, changed reconstructed prior, relabelled ledger, missing/extra file, registry lock/review, concurrent read mutation, unsupported/duplicate keys). The write-intent negative is an explicit artificial persisted mutation, not a new process-crash test. Test checks file names, byte hashes, file sizes and modification times before/after each normal diagnosis; concurrent mutation test deliberately mutates a synthetic manifest independently and expects refusal. No real registry or game access occurred.
