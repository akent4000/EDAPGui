# EDAPGui Development Fork

This is an experimental fork of [SumZer0-git/EDAPGui](https://github.com/SumZer0-git/EDAPGui), based on `eaff732`. Upstream license and attribution are preserved (MIT).

## Current Status

- **Integrated & live-verified**:
  - Universal fail-closed **Autonomous Two-System Trade Loop** (`trade_loop_config.py`, `trade_loop_store.py`, `trade_loop_engine.py`, `trade_loop_live_adapter.py`) with GUI launcher (`Start-EDAPTradeLoop.cmd`), visual scenario editor (`Start-EDAPScenarioEditor.cmd`), and standalone zero-Tkinter CLI (`Start-EDAPCli.cmd` / `edap_cli.py`).
  - Dynamic multi-commodity trading (`dynamic_trade`), TTL market snapshot cache, single-session Commodities Market trading with OCR row self-correction, and fail-closed `rapidfuzz` + PaddleOCR verification (`ship_hud_runtime.py`).
  - Autonomous Spansh route discovery & relocation (`autonomous_route_discovery.py`) and star Fuel Scooping (`KGBFOAM`) with thermal/exclusion/stall guards.
  - Planetary takeoff with horizon-roll leveling, simultaneous 3-axis steering (`Pitch + Yaw + Roll`), and star/planet occlusion bypass.
  - Segmented MP4 session recorder (`trade_loop_recorder.py`): 15-minute fragments, 20 GiB rolling auto-pruning, 10 GiB free-space stop, last-2-segment protection on autopilot errors, and continuous numbering.
  - Agent self-healing CLI workflow (`inspect-run --extract-frames`, `stop`, `test`, `run --ndjson`, documented in `AGENTS.md`).
- **Disclaimer**: Game automation may violate game rules; check the current Frontier terms before live use. Local HUD profiles should be verified on your own resolution and setup (`Start-EDAPCli.cmd calibrate`).

## Offline Validation

The public checkout intentionally omits private gameplay captures, journal records, local market caches, credentials, and personal route configurations.

From the repository root (using Python 3.11+ with project dependencies):
```powershell
python -B -m unittest -q test_smooth_alignment_candidate test_behind_progress_holdtime test_trade_loop_system test_trade_loop_editor test_edap_archive_diagnostics
```

See [readme.md](readme.md), [TWO-SYSTEM-TRADE-LOOP-RU.md](TWO-SYSTEM-TRADE-LOOP-RU.md), and [AGENTS.md](AGENTS.md) for full usage and architecture documentation.
