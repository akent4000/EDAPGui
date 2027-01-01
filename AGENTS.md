# AGENTS.md — EDAPGui Autonomous Trade Loop Engineering Guide

This guide defines the repository architecture, runtime environment, safety invariants, and verification workflow for coding agents working in `EDAPGui`.

## 1. Environment & Target Setup

- **OS**: Windows (Win32 DirectInput / MSS screen capture / Per-Monitor DPI awareness).
- **Python venv**: `venv\Scripts\python.exe` (Python 3.11.9, PaddleOCR `cyrillic_PP-OCRv5_mobile_rec`, RapidMachLearn YOLO compass/target detector, OpenCV, `rapidfuzz`, `mss`).
- **Always run Python with `-B`** (`PYTHONDONTWRITEBYTECODE=1`) to avoid creating `__pycache__`.
- **Target game setup**: Elite Dangerous Odyssey, 2560×1600 Borderless (scaled HUD profiles supported), Russian HUD interface, keybinds `EDAP-Keyboard.4.2.binds`.
- **Live game data (read-only)**: `%USERPROFILE%\Saved Games\Frontier Developments\Elite Dangerous` (`Status.json`, `Cargo.json`, `Market.json`, `NavRoute.json`, `Journal.*.log`).

## 2. Core Architecture & Module Map

### Entry Points
- **`edap_cli.py`** / **`Start-EDAPCli.cmd`** — Standalone zero-Tkinter CLI (interactive console menu + scriptable subcommands with `--json`, graceful `Ctrl+C` stop, config editor, run history, video quota inspector).
- **`edap_trade_loop.py`** / **`Start-EDAPTradeLoop.cmd`** — Standalone Tkinter GUI launcher + CLI commands (`validate`, `editor`, `cli`, `simulate`, `inspect-current`, `preflight`, `discover-routes`, `calibrate-hud`, `reconcile`, `run`).
- **`trade_loop_editor.py`** / **`Start-EDAPScenarioEditor.cmd`** — Visual scenario editor (route endpoints, dynamic trade, autonomous Spansh settings, Fuel Scoop, ship profile, safety limits).

### Trade Loop Core
- **`trade_loop_config.py`** — Strict JSON schema parser & validator (`TradeLoopRoute`, `DynamicTradeSpec`, `AutonomousSpec`, `FuelScoopSpec`, `SafetySpec`).
- **`trade_loop_engine.py`** — Fail-closed state machine (`TradeLoopEngine`), `evaluate_preflight()`, `plan_leg_purchases()`, `evaluate_cycle_profitability()`, single-session market trading, scoop-aware multi-hop fuel checks, autonomous relocation decision loop.
- **`trade_loop_store.py`** — Crash-safe atomic `CheckpointStore` (`checkpoint.json` + `events.jsonl`) with at-most-once `PendingAction` tokens and Windows `PermissionError` retry on `os.replace`.
- **`trade_loop_live_adapter.py`** — `LiveTradeLoopPorts` & `VirtualTradeLoopPorts` (offline simulator): planetary takeoff & horizon leveling, 3-axis alignment, star clearance & Fuel Scoop refueling (`KGBFOAM`), planet/star occlusion bypass, autolaunch mailslot guard, single-session market OCR navigation & row self-correction, TTL market cache (`configs/market_snapshots.json`).
- **`autonomous_route_discovery.py`** — Live Spansh API client (`POST https://spansh.co.uk/api/stations/search`), local multi-commodity loop optimizer, relocation opportunity-cost switch rule (`NetGain = (R_cand - R_cur) * H_eff - T_reloc * R_cur`), persistent cooldown blacklist (`configs/autonomous_route_blacklist.json`).

### Perception, OCR, Control & Recording
- **`ship_hud_runtime.py`** — Universal ship HUD profiles, PaddleOCR parsers for quick menu / services / market modal / nav panel / contacts / cockpit, `rapidfuzz` Top-1 + Margin label verification (Eurostile ligature + homoglyph normalization), tight-crop 2× re-OCR fallbacks (`item`, `unit`, `qty`, `cargo`), arithmetic-corroborated slash recovery (`_recover_corroborated_qty_fraction`), horizon roll detector, 5-strip center obscured-banner detector, station/ADC banner detector.
- **`smooth_alignment_candidate.py`**, **`alignment_key_adapter.py`**, **`alignment_hold_adapter.py`**, **`ED_AP.py`** — Simultaneous 3-axis steering (`Pitch + Yaw + Roll`) with situational roll and bounded progress tracking. **Note**: `smooth_alignment_candidate.py` has mixed CRLF/LF line endings; prefer narrow single-line targets when editing.
- **`trade_loop_recorder.py`** + **`EDKeys.py`** — Segmented opt-in MP4 recorder (15-min segments ~180–200 MB, 20 GiB rolling auto-pruning, 10 GiB free-space stop, last-2-segment protection on autopilot error via `error_preserved_videos.json`, continuous numbering via `.video_recorder_state.json`, 2-line HUD key overlay + `keys.log`).
- **`EDJournal.py`** — Live Elite Dangerous journal parser (always use `.get()` for optional station/body fields).

## 3. Non-Negotiable Fail-Closed Safety Invariants

1. **Never send live game input without explicit user confirmation** (`--yes` / `--confirm-live` in CLI, confirmation dialog in GUI). Agents must only run read-only diagnostics (`status`, `preflight`, `validate`, `discover`, `simulate`, unit tests) unless explicitly instructed otherwise.
2. **Never weaken OCR/numeric verification** without independent mathematical or multi-field corroboration (e.g., `total == qty * unit` on an independent high-confidence ROI, or exact normalized full-dictionary match).
3. **Never double-submit market trades**: retry `UI_Select` at most once and only when ALL 4 invariants hold (no journal event, unchanged cargo & balance & `GuiFocus == 5`, modal still `verified=True` on `action`, clean final race-check poll).
4. **Never bypass hazard/abort guards**: immediately release all keys, zero throttle, and halt on `FlagsOverHeating`, `FlagsBeingInterdicted`, hull drop, foreground loss, `End` hotkey / `Ctrl+C`, or `UNCERTAIN_NEEDS_REVIEW` pending actions.
5. **Never block or crash autopilot due to video recording**: `GameSessionRecorder` must fail softly on capture/codec/disk errors and always release its `VideoWriter` cleanly on exit or low disk space (`< 10 GiB`).
6. **Keep `self._cycle_durations` clean**: only record full 2-leg cycles started docked at Station A (exclude mid-leg resumes and relocation flight time).

## 4. Verification Commands

Run the canonical offline verification gate (all 5 unit test suites + route `validate`, zero live game input, zero network access):
```powershell
.\Start-EDAPCli.cmd test --json
# Fast targeted iteration:
.\Start-EDAPCli.cmd test --fast -k <test_name_substring> --json
```

Read-only CLI diagnostics:
```powershell
.\Start-EDAPCli.cmd status --json
.\Start-EDAPCli.cmd preflight --json
.\Start-EDAPCli.cmd inspect-run --latest --json
.\Start-EDAPCli.cmd runs --limit 10 --json
.\Start-EDAPCli.cmd videos --json
.\Start-EDAPCli.cmd simulate --cycles 2 --json
```

## 5. Agent Incident & Self-Healing Playbook

When a live run halts or misbehaves and an agent is asked to diagnose and fix the issue, follow this loop:

1. **Pull the full incident bundle in one call**:
   ```powershell
   .\Start-EDAPCli.cmd inspect-run --latest --extract-frames 6 --json
   ```
   This returns `checkpoint` (status, phase, cycle, reason, `pending_action`), automatic `diagnosis_hint`, tails of `run.log` / `events.jsonl` / `keys.log`, `halt_frame.png`, video segments, extracted PNG frames from the final 12 seconds of video, and current `live_game` state.
2. **If `checkpoint.status == "UNCERTAIN_NEEDS_REVIEW"`**, always reconcile before resuming:
   ```powershell
   .\Start-EDAPCli.cmd reconcile --latest --json
   ```
3. **Inspect visual evidence** (`halt_frame.png` and `extracted_frames` via image-reading tool) alongside `keys_tail` and `log_tail` before editing code.
4. **Root-cause routing table**:
   - `market_modal_verification_failed` / `low_ocr_confidence` / `modal_numeric_mismatch` → `ship_hud_runtime.py` (`inspect_market_modal`, `verify_commodity_ocr`, `_recover_corroborated_qty_fraction`) and `trade_loop_live_adapter.py` (`execute_market_trade`).
   - `failed_to_align_station_in_supercruise` / `no_progress` / `unconfirmed_forward_target` → `trade_loop_live_adapter.py` (`_align_compass_in_supercruise`, `align_and_jump`), `smooth_alignment_candidate.py`, `ED_AP.py`.
   - Star / planet occlusion / late bypass → `ship_hud_runtime.py` (`detect_sc_target_obscured_banner`, `star_ahead_coverage`) and `trade_loop_live_adapter.py` (`select_and_approach_station`, `_bypass_obscured_jump_target`).
   - Docking / autolaunch / contacts → `trade_loop_live_adapter.py` (`request_docking_and_dock`, `undock_and_clear`) and `ship_hud_runtime.py` (`inspect_contacts_panel`, `detect_inside_station_or_adc_banner`).
   - Autonomous Spansh switching / Fuel Scoop → `autonomous_route_discovery.py`, `trade_loop_engine.py` (`_maybe_relocate_autonomous`), `trade_loop_live_adapter.py` (`_scoop_fuel_at_star`).
5. **Reproduce & lock with an offline regression test** in `test_trade_loop_system.py` (never weaken fail-closed checks without independent mathematical/multi-field corroboration).
6. **Verify before handing back or re-running**:
   ```powershell
   .\Start-EDAPCli.cmd test --json
   .\Start-EDAPCli.cmd preflight --json
   ```
7. **Live run orchestration (only when explicitly authorized by the user)**:
   - Stream live events: `.\Start-EDAPCli.cmd run --cycles 1 --record-video --ndjson --yes`
   - Monitor active run from another shell: `.\Start-EDAPCli.cmd inspect-run --latest --json`
   - Graceful remote stop (works for both CLI and GUI runs): `.\Start-EDAPCli.cmd stop --wait 10 --json`
   - Update route endpoints safely: `.\Start-EDAPCli.cmd config set-station-current A --json` or `.\Start-EDAPCli.cmd discover --apply 1 --json`.

## 6. Repository Hygiene & Privacy

- Never commit personal journal files, gameplay captures/videos, `runs/`, `debug-output/`, `autopilot*.log`, `configs/market_snapshots.json`, `configs/autonomous_route_blacklist.json`, `configs/trade_loop_ui.json`, or credentials/API keys.
- Historical Dec 27–28 research/candidate notes live in `docs/archive/`. Keep the repository root focused on active entry points, core modules, and canonical docs (`readme.md`, `AGENTS.md`, `TWO-SYSTEM-TRADE-LOOP-RU.md`, `EDAP-ARCHIVE-DIAGNOSTICS.md`, `ChangeLog.md`).
- When verifying fixes against a recorded live run (`runs/trade-loop/live-*/`), inspect `run.log`, `events.jsonl`, `keys.log`, `halt_frame.png`, and `session_*.mp4`, then add an offline regression test in `test_trade_loop_system.py`.
