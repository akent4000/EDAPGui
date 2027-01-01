"""Standalone zero-GUI Command-Line Interface (CLI) for EDAPGui Trade Loop.

Provides both direct scriptable subcommands (human-readable output by default,
or --json for automation) and an interactive terminal menu (`menu` / default
when invoked without arguments). Never imports Tkinter.

Examples:
    edap_cli.py                        # Interactive CLI menu
    edap_cli.py status                 # Current ship, station, cargo, fuel, credits
    edap_cli.py preflight              # Read-only preflight check
    edap_cli.py validate               # Validate route JSON
    edap_cli.py simulate --cycles 3    # Offline route simulation
    edap_cli.py discover               # Spansh autonomous route search
    edap_cli.py config show            # Show route, autonomous & fuel-scoop settings
    edap_cli.py config set --cycles 20 --autonomous on --scoop-below 95
    edap_cli.py run --cycles 1 --record-video --yes
    edap_cli.py run --resume-latest --yes
    edap_cli.py runs                   # Recent live/sim runs & halt reasons
    edap_cli.py videos                 # Video storage quota (20 GB) & protected error clips
    edap_cli.py reconcile --latest     # Reconcile latest checkpoint against journal
    edap_cli.py calibrate              # Read-only live HUD calibration
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Callable

from edap_trade_loop import (
    ACTIVE_RUN_FILE,
    DEFAULT_ROUTE_PATH,
    DEFAULT_UI_PREFS_PATH,
    ROOT,
    RUNS_DIR,
    STOP_SIGNAL_FILENAME,
    _ensure_route_file,
    _load_ui_prefs,
    _save_ui_prefs,
    cmd_calibrate_hud,
    cmd_discover_routes,
    cmd_inspect_current,
    cmd_preflight,
    cmd_reconcile,
    cmd_run_live,
    cmd_simulate,
    cmd_validate,
)
from trade_loop_config import load_route_file, parse_route_json, route_to_dict
from trade_loop_recorder import (
    DEFAULT_MAX_TOTAL_BYTES,
    DEFAULT_MIN_FREE_BYTES,
    DEFAULT_SEGMENT_DURATION_S,
    _PRESERVED_MANIFEST_FILENAME,
)


def _fmt_cr(val: int | float | None) -> str:
    if val is None:
        return "—"
    return f"{int(round(val)):,}".replace(",", " ") + " Cr"


def _fmt_gb(num_bytes: int | float) -> str:
    return f"{float(num_bytes) / (1024 ** 3):.2f} ГБ"


def _fmt_mb(num_bytes: int | float) -> str:
    return f"{float(num_bytes) / (1024 ** 2):.1f} МБ"


def _parse_bool_arg(raw: str) -> bool:
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "y", "on", "вкл", "да"):
        return True
    if s in ("0", "false", "no", "n", "off", "выкл", "нет"):
        return False
    raise argparse.ArgumentTypeError(f"Ожидается on/off (true/false), получено: {raw!r}")


def _find_latest_live_run(runs_dir: Path = RUNS_DIR) -> Path | None:
    if not runs_dir.is_dir():
        return None
    live_dirs = [
        p for p in runs_dir.iterdir()
        if p.is_dir() and p.name.startswith("live-") and (p / "checkpoint.json").is_file()
    ]
    if not live_dirs:
        return None
    live_dirs.sort(key=lambda p: (p.name, p.stat().st_mtime_ns), reverse=True)
    return live_dirs[0]


def cmd_runs_summary(*, runs_dir: Path = RUNS_DIR, limit: int = 12, include_sim: bool = False) -> dict:
    """List recent runs from runs/trade-loop with status, profit, videos, and reason."""
    items: list[dict] = []
    if runs_dir.is_dir():
        dirs = [p for p in runs_dir.iterdir() if p.is_dir()]
        if not include_sim:
            dirs = [p for p in dirs if p.name.startswith("live-")]
        dirs.sort(key=lambda p: (p.name, p.stat().st_mtime_ns), reverse=True)
        for d in dirs[: max(1, int(limit))]:
            cp_path = d / "checkpoint.json"
            status = "—"
            reason = ""
            cycles = 0
            profit = 0
            tons = 0
            trades = 0
            updated = ""
            if cp_path.is_file():
                try:
                    cp = json.loads(cp_path.read_text(encoding="utf-8"))
                    status = str(cp.get("status", "—"))
                    reason = str(cp.get("reason", ""))
                    st = cp.get("stats") or {}
                    cycles = int(st.get("cycles_completed", 0))
                    profit = int(st.get("gross_trade_profit", 0))
                    tons = int(st.get("tons_delivered", 0))
                    trades = int(st.get("trades_committed", 0))
                    uw = cp.get("updated_wall")
                    if isinstance(uw, (int, float)) and uw > 0:
                        updated = datetime.fromtimestamp(uw).strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    status = "CORRUPT"
            vids = sorted(
                [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in (".mp4", ".avi")],
                key=lambda p: p.name,
            )
            vid_bytes = sum(p.stat().st_size for p in vids)
            preserved = (d / _PRESERVED_MANIFEST_FILENAME).is_file()
            items.append({
                "run_id": d.name,
                "path": str(d),
                "updated": updated,
                "status": status,
                "cycles_completed": cycles,
                "trades_committed": trades,
                "tons_delivered": tons,
                "gross_trade_profit": profit,
                "video_count": len(vids),
                "video_bytes": vid_bytes,
                "error_preserved": preserved,
                "reason": reason,
            })
    return {"ok": True, "runs_dir": str(runs_dir), "count": len(items), "runs": items}


def cmd_videos_summary(
    *,
    runs_dir: Path = RUNS_DIR,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
) -> dict:
    """Summarize recorded video files, 20 GB rolling quota usage, disk free space, and error-protected clips."""
    vids: list[dict] = []
    protected_paths: set[str] = set()
    if runs_dir.is_dir():
        for mf in runs_dir.rglob(_PRESERVED_MANIFEST_FILENAME):
            try:
                raw = json.loads(mf.read_text(encoding="utf-8"))
                for fname in raw.get("files", []):
                    if isinstance(fname, str) and fname:
                        p = Path(fname)
                        if not p.is_absolute():
                            p = mf.parent / fname
                        protected_paths.add(os.path.normcase(str(p.resolve())))
            except Exception:
                continue
        for p in runs_dir.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in (".mp4", ".avi"):
                continue
            try:
                st = p.stat()
                key = os.path.normcase(str(p.resolve()))
                vids.append({
                    "run_id": p.parent.name,
                    "name": p.name,
                    "path": str(p),
                    "size_bytes": int(st.st_size),
                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    "mtime_ns": int(st.st_mtime_ns),
                    "protected": key in protected_paths,
                })
            except OSError:
                continue
    vids.sort(key=lambda x: x["mtime_ns"], reverse=True)
    total_bytes = sum(v["size_bytes"] for v in vids)
    protected_list = [v for v in vids if v["protected"]]
    protected_bytes = sum(v["size_bytes"] for v in protected_list)

    free_bytes = None
    try:
        probe = runs_dir if runs_dir.exists() else runs_dir.parent
        probe.mkdir(parents=True, exist_ok=True)
        free_bytes = int(shutil.disk_usage(probe).free)
    except Exception:
        free_bytes = None

    for v in vids:
        v.pop("mtime_ns", None)

    return {
        "ok": True,
        "runs_dir": str(runs_dir),
        "video_count": len(vids),
        "total_bytes": total_bytes,
        "max_total_bytes": int(max_total_bytes),
        "free_disk_bytes": free_bytes,
        "min_free_bytes": int(min_free_bytes),
        "protected_count": len(protected_list),
        "protected_bytes": protected_bytes,
        "latest": vids[:12],
        "protected": protected_list[:12],
    }


def cmd_config_show(route_path: Path, *, ui_prefs_path: Path | None = None) -> dict:
    route_path = _ensure_route_file(route_path)
    route = load_route_file(route_path)
    data = route_to_dict(route)
    data.setdefault("dynamic_trade", asdict(route.dynamic_trade))
    data.setdefault("autonomous", asdict(route.autonomous))
    data.setdefault("fuel_scoop", asdict(route.fuel_scoop))
    prefs = _load_ui_prefs(ui_prefs_path)
    return {
        "ok": True,
        "route_path": str(route_path),
        "record_video_pref": bool(prefs.get("record_video", False)),
        "config": data,
    }


def cmd_config_set(
    route_path: Path,
    *,
    cycles: int | None = None,
    credit_reserve: int | None = None,
    autonomous: bool | None = None,
    search_radius_ly: float | None = None,
    dynamic_trade: bool | None = None,
    max_commodities: int | None = None,
    min_cycle_profit: int | None = None,
    fuel_scoop: bool | None = None,
    scoop_below_pct: float | None = None,
    scoop_target_pct: float | None = None,
    record_video: bool | None = None,
    ui_prefs_path: Path | None = None,
) -> dict:
    """Validate and atomically update common route/UI settings from CLI."""
    route_path = _ensure_route_file(route_path)
    route = load_route_file(route_path)
    data = route_to_dict(route)
    data.setdefault("limits", asdict(route.limits))
    data.setdefault("dynamic_trade", asdict(route.dynamic_trade))
    data.setdefault("autonomous", asdict(route.autonomous))
    data.setdefault("fuel_scoop", asdict(route.fuel_scoop))
    changes: list[str] = []

    if cycles is not None:
        data["limits"]["cycles"] = int(cycles)
        changes.append(f"limits.cycles={cycles}")
    if credit_reserve is not None:
        data["limits"]["credit_reserve"] = int(credit_reserve)
        changes.append(f"limits.credit_reserve={credit_reserve}")
    if autonomous is not None:
        data["autonomous"]["enabled"] = bool(autonomous)
        changes.append(f"autonomous.enabled={autonomous}")
    if search_radius_ly is not None:
        data["autonomous"]["search_radius_ly"] = float(search_radius_ly)
        changes.append(f"autonomous.search_radius_ly={search_radius_ly}")
    if dynamic_trade is not None:
        data["dynamic_trade"]["enabled"] = bool(dynamic_trade)
        changes.append(f"dynamic_trade.enabled={dynamic_trade}")
    if max_commodities is not None:
        data["dynamic_trade"]["max_commodities_per_leg"] = int(max_commodities)
        changes.append(f"dynamic_trade.max_commodities_per_leg={max_commodities}")
    if min_cycle_profit is not None:
        data["dynamic_trade"]["min_cycle_profit"] = int(min_cycle_profit)
        changes.append(f"dynamic_trade.min_cycle_profit={min_cycle_profit}")
    if fuel_scoop is not None:
        data["fuel_scoop"]["enabled"] = bool(fuel_scoop)
        changes.append(f"fuel_scoop.enabled={fuel_scoop}")
    if scoop_below_pct is not None:
        data["fuel_scoop"]["scoop_below_pct"] = float(scoop_below_pct)
        changes.append(f"fuel_scoop.scoop_below_pct={scoop_below_pct}")
    if scoop_target_pct is not None:
        data["fuel_scoop"]["scoop_target_pct"] = float(scoop_target_pct)
        changes.append(f"fuel_scoop.scoop_target_pct={scoop_target_pct}")

    if changes:
        raw_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        # Strict validation BEFORE touching disk!
        parse_route_json(raw_text)
        tmp = route_path.with_suffix(route_path.suffix + ".tmp")
        tmp.write_text(raw_text, encoding="utf-8")
        os.replace(tmp, route_path)

    if record_video is not None:
        _save_ui_prefs({"record_video": bool(record_video)}, ui_prefs_path)
        changes.append(f"record_video={bool(record_video)}")

    return {
        "ok": True,
        "route_path": str(route_path),
        "changes": changes,
        "record_video_pref": bool(_load_ui_prefs(ui_prefs_path).get("record_video", False)),
    }


def _apply_station_endpoints(
    route_path: Path,
    *,
    station_a: dict | None = None,
    station_b: dict | None = None,
) -> dict:
    """Atomically update Station A and/or Station B (mirroring outbound & return legs) with strict validation."""
    route_path = _ensure_route_file(route_path)
    route = load_route_file(route_path)
    data = route_to_dict(route)
    changes: list[str] = []
    if station_a is not None:
        ep_a = {
            "system": str(station_a["system"]),
            "system_address": int(station_a["system_address"]),
            "station": str(station_a["station"]),
            "market_id": int(station_a["market_id"]),
            "body_id": station_a.get("body_id"),
        }
        data["outbound"]["origin"] = dict(ep_a)
        data["return_leg"]["destination"] = dict(ep_a)
        changes.append(f"station_a={ep_a['system']}/{ep_a['station']}")
    if station_b is not None:
        ep_b = {
            "system": str(station_b["system"]),
            "system_address": int(station_b["system_address"]),
            "station": str(station_b["station"]),
            "market_id": int(station_b["market_id"]),
            "body_id": station_b.get("body_id"),
        }
        data["outbound"]["destination"] = dict(ep_b)
        data["return_leg"]["origin"] = dict(ep_b)
        changes.append(f"station_b={ep_b['system']}/{ep_b['station']}")
    raw_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    parse_route_json(raw_text)
    tmp = route_path.with_suffix(route_path.suffix + ".tmp")
    tmp.write_text(raw_text, encoding="utf-8")
    os.replace(tmp, route_path)
    return {"ok": True, "route_path": str(route_path), "changes": changes}


def cmd_config_set_station_current(route_path: Path, slot: str, *, journal_dir: Path | None = None) -> dict:
    """Update Station A or Station B from the currently docked station in live journal."""
    slot_u = str(slot or "").strip().upper()
    if slot_u not in ("A", "B"):
        raise ValueError(f"slot must be 'A' or 'B', got {slot!r}")
    cur = cmd_inspect_current(journal_dir=journal_dir)
    if not cur.get("docked"):
        raise RuntimeError("Корабль не пристыкован — невозможно записать текущую станцию.")
    ep = cur.get("endpoint_snippet") or {}
    if not ep.get("station") or not ep.get("market_id"):
        raise RuntimeError("В журнале отсутствуют StationName/MarketID текущей станции.")
    return _apply_station_endpoints(
        route_path,
        station_a=ep if slot_u == "A" else None,
        station_b=ep if slot_u == "B" else None,
    )


def _is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return False
                return int(code.value) == STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_active_run(active_file: Path = ACTIVE_RUN_FILE) -> dict | None:
    if not active_file.is_file():
        return None
    try:
        data = json.loads(active_file.read_text(encoding="utf-8"))
        pid = int(data.get("pid", 0))
        if _is_pid_alive(pid):
            return data
        # Stale lock file from crashed process: clean up quietly
        try:
            active_file.unlink()
        except OSError:
            pass
    except Exception:
        pass
    return None


def cmd_stop_active(
    *,
    active_file: Path = ACTIVE_RUN_FILE,
    wait_s: float = 0.0,
    reason: str = "cli_stop_command",
) -> dict:
    """Signal a running live trade loop (CLI or GUI) to stop gracefully via .stop_requested."""
    act = _read_active_run(active_file)
    if act is None:
        return {"ok": True, "active": False, "stopped": False, "message": "Нет активного live-запуска."}

    stop_file = Path(act.get("stop_file") or (Path(act["run_dir"]) / STOP_SIGNAL_FILENAME))
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    stop_file.write_text(
        json.dumps({"requested_at": datetime.now().isoformat(timespec="seconds"), "reason": reason}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    waited = 0.0
    exited = False
    if wait_s > 0:
        deadline = time.monotonic() + float(wait_s)
        while time.monotonic() < deadline:
            if _read_active_run(active_file) is None:
                exited = True
                break
            time.sleep(0.25)
        waited = round(min(float(wait_s), max(0.0, float(wait_s) - max(0.0, deadline - time.monotonic()))), 2)
    else:
        exited = _read_active_run(active_file) is None
    return {
        "ok": True,
        "active": not exited,
        "stopped": True,
        "exited": exited,
        "waited_s": waited,
        "pid": act.get("pid"),
        "run_id": act.get("run_id"),
        "run_dir": act.get("run_dir"),
        "stop_file": str(stop_file),
    }


def cmd_exit_game(*, active_file: Path = ACTIVE_RUN_FILE, timeout_s: float = 30.0) -> dict:
    """Request a normal Windows WM_CLOSE on the game window without focusing or terminating any process."""
    import win32con
    import win32gui
    import win32process
    from trade_loop_live_adapter import _find_game_window, read_live_game_snapshot

    if _read_active_run(active_file):
        return {"ok": False, "error": "stop_autopilot_first"}
    hwnd, _ = _find_game_window()
    if not hwnd:
        return {"ok": True, "closed": True}
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    snap = read_live_game_snapshot()
    if (
        snap.in_danger
        or snap.interdicted
        or snap.overheating
        or snap.gui_focus
        or not snap.in_main_ship
        or _find_game_window()[0] != hwnd
        or _read_active_run(active_file)
    ):
        return {"ok": False, "error": "unsafe_exit_state"}
    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    while time.monotonic() < deadline:
        time.sleep(0.25)
        if not _is_pid_alive(pid):
            return {"ok": True, "closed": True}
    return {"ok": False, "closed": False, "error": "normal_close_not_confirmed"}


def _diagnose_halt_reason(status: str, reason: str) -> dict:
    """Map a run status/reason to likely root-cause files, symbols, and agent repair steps."""
    r = str(reason or "").lower()
    st = str(status or "").upper()
    hints = {
        "category": "unknown",
        "primary_files": ["trade_loop_engine.py", "trade_loop_live_adapter.py"],
        "symbols": [],
        "next_steps": ["Просмотрите log_tail, events_tail, keys_tail и halt_frame.png."],
    }
    if st == "COMPLETED":
        return {
            "category": "completed",
            "primary_files": [],
            "symbols": [],
            "next_steps": ["Запуск завершился успешно, исправления не требуются."],
        }
    if "market_modal" in r or "low_ocr_confidence" in r or "modal_numeric" in r or "modal_identity" in r:
        hints = {
            "category": "market_modal_ocr",
            "primary_files": ["ship_hud_runtime.py", "trade_loop_live_adapter.py"],
            "symbols": ["inspect_market_modal", "verify_commodity_ocr", "_recover_corroborated_qty_fraction", "execute_market_trade"],
            "next_steps": [
                "Проверьте halt_frame.png и OCR-поля в run.log.",
                "Прогоните ship_hud_runtime.inspect_market_modal на halt_frame.png и добавьте регрессионный тест.",
            ],
        }
    elif "align_station_in_supercruise" in r or "compass" in r or "no_progress" in r or "unconfirmed_forward" in r:
        hints = {
            "category": "alignment_or_compass",
            "primary_files": ["trade_loop_live_adapter.py", "smooth_alignment_candidate.py", "ED_AP.py"],
            "symbols": ["_align_compass_in_supercruise", "align_and_jump", "SmoothAlignmentController"],
            "next_steps": [
                "Извлеките последние кадры видео (--extract-frames 6) и сопоставьте с keys_tail.",
                "Проверьте состояние компаса (rim/behind/roll) и добавьте офлайн-тест.",
            ],
        }
    elif "obscured" in r or "star" in r or "occlusion" in r or "bypass" in r:
        hints = {
            "category": "star_or_planet_occlusion",
            "primary_files": ["ship_hud_runtime.py", "trade_loop_live_adapter.py"],
            "symbols": ["detect_sc_target_obscured_banner", "_bypass_obscured_jump_target", "select_and_approach_station"],
            "next_steps": [
                "Извлеките кадры перед остановкой (--extract-frames 6) и проверьте распознавание баннера затенения / пунктирного маркера.",
            ],
        }
    elif "scoop" in r or "overheat" in r or "fuel" in r:
        hints = {
            "category": "fuel_or_scooping",
            "primary_files": ["trade_loop_live_adapter.py", "trade_loop_engine.py"],
            "symbols": ["_scoop_fuel_at_star", "clear_star_after_jump", "evaluate_preflight"],
            "next_steps": ["Проверьте Fuel/FlagsOverHeating в run.log и пороги fuel_scoop в конфиге."],
        }
    elif "dock" in r or "contacts" in r or "autolaunch" in r or "undock" in r:
        hints = {
            "category": "docking_or_departure",
            "primary_files": ["trade_loop_live_adapter.py", "ship_hud_runtime.py"],
            "symbols": ["request_docking_and_dock", "undock_and_clear", "inspect_contacts_panel", "detect_inside_station_or_adc_banner"],
            "next_steps": ["Проверьте halt_frame.png, keys_tail и баннеры шлюза/контактов."],
        }
    elif "foreground_lost" in r:
        hints = {
            "category": "foreground_lost",
            "primary_files": ["trade_loop_live_adapter.py"],
            "symbols": ["_ensure_foreground"],
            "next_steps": ["Окно Elite Dangerous потеряло фокус Windows — проверьте сторонние всплывающие окна."],
        }
    elif "preflight_failed" in r:
        hints = {
            "category": "preflight",
            "primary_files": ["trade_loop_engine.py", "trade_loop_config.py"],
            "symbols": ["evaluate_preflight"],
            "next_steps": ["Запустите `Start-EDAPCli.cmd preflight --json` чтобы увидеть проваленные проверки."],
        }
    if st == "UNCERTAIN_NEEDS_REVIEW":
        hints["next_steps"] = [
            "Сначала выполните `Start-EDAPCli.cmd reconcile --latest --json` для сверки незавершённого действия с журналом!",
            *hints["next_steps"],
        ]
    return hints


def _extract_tail_frames(video_path: Path, out_dir: Path, *, count: int = 6, window_s: float = 12.0) -> list[str]:
    """Extract `count` evenly spaced PNG frames from the final `window_s` seconds of `video_path`."""
    if count <= 0 or not video_path.is_file():
        return []
    import cv2

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []
    saved: list[str] = []
    try:
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 4.0)
        if fps <= 0.1:
            fps = 4.0
        if total_frames <= 0:
            return []
        win_frames = max(1, int(round(window_s * fps)))
        start_f = max(0, total_frames - win_frames)
        end_f = total_frames - 1
        if count == 1 or start_f == end_f:
            indices = [end_f]
        else:
            step = (end_f - start_f) / float(count - 1)
            indices = sorted({min(end_f, max(0, int(round(start_f + i * step)))) for i in range(count)})

        out_dir.mkdir(parents=True, exist_ok=True)
        for i, fidx in enumerate(indices, 1):
            cap.set(cv2.CAP_PROP_POS_FRAMES, fidx)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            rem_s = max(0.0, (end_f - fidx) / fps)
            dst = out_dir / f"tail_{i:02d}_t-{rem_s:04.1f}s.png"
            if cv2.imwrite(str(dst), frame):
                saved.append(str(dst))
    finally:
        cap.release()
    return saved


def _read_tail_lines(path: Path, n: int) -> list[str]:
    if n <= 0 or not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-n:]
    except Exception:
        return []


def cmd_inspect_run(
    run_dir: Path,
    *,
    tail: int = 35,
    keys_tail: int = 25,
    events_tail: int = 15,
    extract_frames: int = 0,
    frames_out: Path | None = None,
    include_live_game: bool = True,
    active_file: Path = ACTIVE_RUN_FILE,
) -> dict:
    """One-shot diagnostic bundle for an agent analyzing a live run or halt."""
    run_dir = Path(run_dir)
    if not run_dir.is_dir():
        return {"ok": False, "error": f"run_dir_not_found: {run_dir}"}

    act = _read_active_run(active_file)
    is_active = bool(act is not None and os.path.normcase(str(Path(act.get("run_dir", "")).resolve())) == os.path.normcase(str(run_dir.resolve())))

    cp: dict = {}
    cp_path = run_dir / "checkpoint.json"
    if cp_path.is_file():
        try:
            cp = json.loads(cp_path.read_text(encoding="utf-8"))
        except Exception as exc:
            cp = {"status": "CORRUPT", "reason": str(exc)}

    events: list[dict] = []
    for raw_ln in _read_tail_lines(run_dir / "events.jsonl", events_tail):
        try:
            events.append(json.loads(raw_ln))
        except Exception:
            events.append({"raw": raw_ln})

    vids = sorted(
        [p for p in run_dir.iterdir() if p.is_file() and p.suffix.lower() in (".mp4", ".avi")],
        key=lambda p: (p.stat().st_mtime_ns, p.name),
    )
    vid_entries = [
        {
            "name": p.name,
            "path": str(p),
            "size_bytes": int(p.stat().st_size),
            "mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        }
        for p in vids
    ]

    preserved_manifest = None
    pm_path = run_dir / _PRESERVED_MANIFEST_FILENAME
    if pm_path.is_file():
        try:
            preserved_manifest = json.loads(pm_path.read_text(encoding="utf-8"))
        except Exception:
            preserved_manifest = None

    halt_png = run_dir / "halt_frame.png"
    extracted: list[str] = []
    if extract_frames > 0 and vids:
        target_out = frames_out or (run_dir / "inspect_frames")
        extracted = _extract_tail_frames(vids[-1], target_out, count=int(extract_frames))

    live_game = None
    if include_live_game:
        try:
            live_game = cmd_inspect_current()
        except Exception as exc:
            live_game = {"ok": False, "error": str(exc)}

    status = str(cp.get("status", "UNKNOWN"))
    reason = str(cp.get("reason", ""))
    return {
        "ok": True,
        "run_id": run_dir.name,
        "run_dir": str(run_dir),
        "active": is_active,
        "active_pid": act.get("pid") if is_active and act else None,
        "checkpoint": {
            "status": status,
            "phase": cp.get("phase"),
            "cycle": cp.get("cycle"),
            "leg_index": cp.get("leg_index"),
            "reason": reason,
            "pending_action": cp.get("pending_action"),
            "stats": cp.get("stats"),
            "updated": datetime.fromtimestamp(cp["updated_wall"]).strftime("%Y-%m-%d %H:%M:%S")
            if isinstance(cp.get("updated_wall"), (int, float)) and cp.get("updated_wall", 0) > 0
            else None,
        },
        "diagnosis_hint": _diagnose_halt_reason(status, reason),
        "log_tail": _read_tail_lines(run_dir / "run.log", tail),
        "events_tail": events,
        "keys_tail": _read_tail_lines(run_dir / "keys.log", keys_tail),
        "artifacts": {
            "halt_frame": str(halt_png) if halt_png.is_file() else None,
            "videos": vid_entries,
            "preserved_error_videos": preserved_manifest,
            "extracted_frames": extracted,
        },
        "live_game": live_game,
    }


DEFAULT_TEST_MODULES: tuple[str, ...] = (
    "test_smooth_alignment_candidate",
    "test_behind_progress_holdtime",
    "test_trade_loop_system",
    "test_trade_loop_editor",
    "test_edap_archive_diagnostics",
)


def cmd_run_tests(
    *,
    fast: bool = False,
    pattern: str | None = None,
    route_path: Path | None = None,
    skip_validate: bool = False,
) -> dict:
    """Canonical offline regression verification gate for repair agents."""
    modules = ("test_trade_loop_system",) if fast else DEFAULT_TEST_MODULES
    cmd = [sys.executable, "-B", "-m", "unittest", "-q", *modules]
    if pattern:
        cmd.extend(["-k", str(pattern)])
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    dur = round(time.monotonic() - t0, 2)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    ran_m = re.search(r"Ran\s+(\d+)\s+test", combined)
    tests_run = int(ran_m.group(1)) if ran_m else 0
    tests_ok = proc.returncode == 0

    validate_res = None
    validate_ok = True
    if not skip_validate:
        rp = route_path or DEFAULT_ROUTE_PATH
        try:
            validate_res = cmd_validate(rp)
            validate_ok = bool(validate_res.get("ok"))
        except Exception as exc:
            validate_res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            validate_ok = False

    # Keep failure excerpt compact for agent context windows
    excerpt_lines: list[str] = []
    if not tests_ok:
        all_lines = [ln for ln in combined.splitlines() if ln.strip()]
        excerpt_lines = all_lines[-40:]

    return {
        "ok": bool(tests_ok and validate_ok),
        "tests_ok": tests_ok,
        "tests_run": tests_run,
        "duration_s": dur,
        "modules": list(modules),
        "pattern": pattern,
        "validate_ok": validate_ok,
        "validate_error": None if validate_ok else (validate_res or {}).get("error"),
        "failure_excerpt": excerpt_lines,
    }


# ---------------------------------------------------------------------------
# Human-readable formatters
# ---------------------------------------------------------------------------

def _print_header(title: str) -> None:
    print("=" * 68)
    print(f"  {title}")
    print("=" * 68)


def _format_status(d: dict) -> None:
    _print_header("Текущее состояние корабля и станции")
    ep = d.get("endpoint_snippet") or {}
    print(f"  Корабль      : {d.get('ship_type')} (id={d.get('ship_id')}, {d.get('ship_ident')})")
    print(f"  Трюм / Топл. : {d.get('cargo_count', 0)} / {d.get('cargo_capacity', 0)} т | бак {d.get('fuel', '—')} т")
    print(f"  Прыжок / Мод.: {d.get('max_jump_range_ly', 0)} ly | ADC={'OK' if d.get('has_adc') else 'НЕТ'} | SCA={'OK' if d.get('has_sca') else 'НЕТ'} | Scoop={'OK' if d.get('has_fuel_scoop') else 'НЕТ'}")
    print(f"  HUD-профиль  : {d.get('hud_profile')} (проверен={'ДА' if d.get('hud_profile_verified') else 'НЕТ'})")
    print(f"  Баланс       : {_fmt_cr(d.get('balance'))}")
    dock_str = f"пристыкован ({ep.get('station')}, MarketID {ep.get('market_id')})" if d.get("docked") else "в космосе"
    print(f"  Позиция      : {ep.get('system')} — {dock_str}")
    print(f"  Окно игры    : {'в фокусе' if d.get('foreground') else 'не в фокусе'}")


def _format_preflight(d: dict) -> None:
    ok_tag = "OK — ГОТОВ К ЗАПУСКУ" if d.get("ok") else "BLOCKED — ЕСТЬ ПРОБЛЕМЫ"
    _print_header(f"Preflight Check: {ok_tag}")
    print(f"  Маршрут : {d.get('route_name')}")
    print(f"  Корабль : {d.get('detected_ship')} ({d.get('detected_cargo_capacity')} т)")
    print("-" * 68)
    for chk in d.get("checks", []):
        mark = "[ OK ]" if chk.get("ok") else "[FAIL]"
        print(f"  {mark} {chk.get('check'):<18s} {chk.get('detail')}")


def _format_validate(d: dict) -> None:
    _print_header("Проверка конфигурации маршрута: OK")
    print(f"  Название : {d.get('route_name')}")
    print(f"  Туда     : {d.get('outbound')}")
    print(f"  Обратно  : {d.get('return_leg')}")
    print(f"  Циклов   : {d.get('cycles')}")
    ship = d.get("ship") or {}
    print(f"  Корабль  : {ship.get('ship_type')} (трюм={ship.get('cargo_capacity') or 'auto'}, мин. топливо={ship.get('min_fuel_tons')} т)")


def _format_config(d: dict) -> None:
    cfg = d.get("config") or {}
    out = cfg.get("outbound") or {}
    ret = cfg.get("return_leg") or {}
    lim = cfg.get("limits") or {}
    dyn = cfg.get("dynamic_trade") or {}
    auto = cfg.get("autonomous") or {}
    scoop = cfg.get("fuel_scoop") or {}
    ship = cfg.get("ship") or {}
    _print_header(f"Конфигурация: {d.get('route_path')}")
    print(f"  Станция A     : {out.get('origin', {}).get('system')} / {out.get('origin', {}).get('station')} (MarketID {out.get('origin', {}).get('market_id')})")
    print(f"  Станция B     : {out.get('destination', {}).get('system')} / {out.get('destination', {}).get('station')} (MarketID {out.get('destination', {}).get('market_id')})")
    print(f"  Корабль       : {ship.get('ship_type')} | трюм={ship.get('cargo_capacity', 'auto')} | ADC={ship.get('require_adc')} | SCA={ship.get('require_sca')}")
    print(f"  Циклы / Резерв: {lim.get('cycles')} циклов | резерв {_fmt_cr(lim.get('credit_reserve'))} | бюджет сервиса {_fmt_cr(lim.get('service_budget_per_dock'))}")
    print(f"  Дин. торговля : {'ВКЛ' if dyn.get('enabled') else 'ВЫКЛ'} | до {dyn.get('max_commodities_per_leg')} товаров/плечо | мин. круг {_fmt_cr(dyn.get('min_cycle_profit'))}")
    print(f"  Автономность  : {'ВКЛ' if auto.get('enabled') else 'ВЫКЛ'} | радиус {auto.get('search_radius_ly')} ly | до {auto.get('max_arrival_ls')} ls | горизонт {auto.get('horizon_cycles')} ц.")
    print(f"  Топливозабор  : {'ВКЛ' if scoop.get('enabled') else 'ВЫКЛ'} | заправка < {scoop.get('scoop_below_pct')}% -> {scoop.get('scoop_target_pct')}% (макс {scoop.get('max_scoop_seconds')} с)")
    print(f"  Запись видео  : {'ВКЛ' if d.get('record_video_pref') else 'ВЫКЛ'} (фрагменты {int(DEFAULT_SEGMENT_DURATION_S // 60)} мин, лимит {_fmt_gb(DEFAULT_MAX_TOTAL_BYTES)}, стоп < {_fmt_gb(DEFAULT_MIN_FREE_BYTES)})")
    print(f"  Обратный товар: {ret.get('order', {}).get('commodity')} | стоп-клавиша: {cfg.get('safety', {}).get('emergency_stop_hotkey')}")


def _format_discover(d: dict) -> None:
    _print_header(f"Spansh поиск маршрутов от {d.get('reference_system')}")
    print(
        f"  Корабль: {d.get('ship')} ({d.get('cargo_capacity')} т, прыжок {d.get('max_jump_range_ly')} ly, "
        f"Scoop={'ДА' if d.get('has_fuel_scoop') else 'НЕТ'}) | просканировано станций: {d.get('stations_scanned')}"
    )
    print(
        f"  Текущий маршрут : {_fmt_cr(d.get('current_cycle_profit'))}/круг "
        f"({_fmt_cr(d.get('current_credits_per_hour'))}/ч)"
    )
    print(f"  Решение         : {'ПЕРЕЛЕТЕТЬ' if d.get('should_switch') else 'ОСТАТЬСЯ'} — {d.get('reason')}")
    cands = d.get("top_candidates") or []
    if cands:
        print("-" * 68)
        for i, c in enumerate(cands, 1):
            print(
                f"  #{i} {c['route']} | {c['leg_ly']:.1f} ly | "
                f"{c['credits_per_hour'] / 1e6:.1f}M Cr/ч | {_fmt_cr(c['cycle_profit'])}/круг | "
                f"перелёт {c['reloc_ly']:.1f} ly ({c['reloc_hops']} пр.) | net {c['net_gain_cr'] / 1e6:+.1f}M Cr"
            )
            if c.get("outbound_items"):
                print(f"       Туда   : {', '.join(c['outbound_items'][:3])}")
            if c.get("return_items"):
                print(f"       Обратно: {', '.join(c['return_items'][:3])}")


def _format_run_result(d: dict, title: str = "Результат запуска") -> None:
    res = d.get("result") or {}
    _print_header(f"{title}: {res.get('status', 'OK' if d.get('ok') else 'FAILED')}")
    print(f"  Причина  : {res.get('reason') or d.get('error') or '—'}")
    print(f"  Циклы    : {res.get('cycles_completed', 0)} | Плечи: {res.get('legs_completed', 0)} | Сделки: {res.get('trades_committed', 0)}")
    print(f"  Прибыль  : {_fmt_cr(res.get('gross_trade_profit', 0))} | Сервис: {_fmt_cr(res.get('service_spent', 0))} | Перевезено: {res.get('tons_delivered', 0)} т")
    if res.get("checkpoint_path"):
        print(f"  Чекпоинт : {res['checkpoint_path']}")
    vid = d.get("video")
    if isinstance(vid, dict):
        seg_n = vid.get("segment_count", 0)
        sz = _fmt_mb(vid.get("size_bytes", 0))
        extra = []
        if vid.get("stopped_reason"):
            extra.append(f"стоп: {vid['stopped_reason']}")
        if vid.get("preserved_segments"):
            extra.append(f"защищено при ошибке: {len(vid['preserved_segments'])}")
        if vid.get("deleted_segments"):
            extra.append(f"удалено по квоте: {len(vid['deleted_segments'])}")
        suffix = f" ({', '.join(extra)})" if extra else ""
        print(f"  Видео    : {seg_n} фрагм., {sz}, последний: {vid.get('path') or '—'}{suffix}")


def _format_runs(d: dict) -> None:
    _print_header(f"Последние запуски ({d.get('count', 0)}) — {d.get('runs_dir')}")
    runs = d.get("runs") or []
    if not runs:
        print("  Запусков пока нет.")
        return
    for r in runs:
        prot = " [ERR-SAVED]" if r.get("error_preserved") else ""
        vid_s = f"{r['video_count']} vid ({_fmt_mb(r['video_bytes'])})" if r.get("video_count") else "no vid"
        print(
            f"  {r['run_id']} | {r['status']:<10s} | ц:{r['cycles_completed']:<2d} | "
            f"{_fmt_cr(r['gross_trade_profit']):>15s} | {vid_s}{prot}"
        )
        if r.get("reason") and r["status"] != "COMPLETED":
            print(f"      -> {r['reason'][:96]}")


def _format_videos(d: dict) -> None:
    _print_header(f"Видеозаписи — {d.get('runs_dir')}")
    free_s = _fmt_gb(d["free_disk_bytes"]) if d.get("free_disk_bytes") is not None else "—"
    print(f"  Всего видео    : {d.get('video_count', 0)} файл(ов), {_fmt_gb(d.get('total_bytes', 0))} / {_fmt_gb(d.get('max_total_bytes', DEFAULT_MAX_TOTAL_BYTES))}")
    print(f"  Свободно диск  : {free_s} (стоп записи < {_fmt_gb(d.get('min_free_bytes', DEFAULT_MIN_FREE_BYTES))})")
    print(f"  Защищено (ош.) : {d.get('protected_count', 0)} файл(ов), {_fmt_gb(d.get('protected_bytes', 0))}")
    latest = d.get("latest") or []
    if latest:
        print("-" * 68)
        print("  Последние фрагменты:")
        for v in latest[:8]:
            tag = " [PROTECTED]" if v.get("protected") else ""
            print(f"    {v['mtime']} | {v['run_id']}/{v['name']} ({_fmt_mb(v['size_bytes'])}){tag}")


def _format_inspect_run(d: dict) -> None:
    cp = d.get("checkpoint") or {}
    hint = d.get("diagnosis_hint") or {}
    art = d.get("artifacts") or {}
    act_tag = f" [ACTIVE PID={d.get('active_pid')}]" if d.get("active") else ""
    _print_header(f"Разбор запуска: {d.get('run_id')} ({cp.get('status')}){act_tag}")
    print(f"  Папка    : {d.get('run_dir')}")
    print(f"  Фаза     : {cp.get('phase')} (цикл {cp.get('cycle')}, плечо {cp.get('leg_index')}) | обновлён: {cp.get('updated') or '—'}")
    print(f"  Причина  : {cp.get('reason') or '—'}")
    if cp.get("pending_action"):
        print(f"  Pending  : {cp['pending_action']}")
    print(f"  Диагноз  : {hint.get('category')} | файлы: {', '.join(hint.get('primary_files') or []) or '—'}")
    for step in hint.get("next_steps") or []:
        print(f"    * {step}")
    print(f"  Артефакты: halt_frame={art.get('halt_frame') or 'нет'} | видео={len(art.get('videos') or [])} | кадры={len(art.get('extracted_frames') or [])}")
    if d.get("log_tail"):
        print("-" * 68)
        print("  run.log (хвост):")
        for ln in d["log_tail"][-12:]:
            print("    " + ln)
    if d.get("keys_tail"):
        print("-" * 68)
        print("  keys.log (хвост):")
        for ln in d["keys_tail"][-10:]:
            print("    " + ln)


def _format_stop(d: dict) -> None:
    if not d.get("stopped"):
        print(d.get("message") or "Нет активного запуска.")
        return
    st = "завершился" if d.get("exited") else "сигнал отправлен (останавливается)"
    print(f"Стоп для {d.get('run_id')} (PID {d.get('pid')}): {st} -> {d.get('stop_file')}")


def _format_tests(d: dict) -> None:
    tag = "OK" if d.get("ok") else "FAILED"
    _print_header(f"Проверка офлайн-тестов: {tag}")
    print(f"  Тесты    : {d.get('tests_run', 0)} за {d.get('duration_s', 0)} с ({', '.join(d.get('modules') or [])})")
    print(f"  Validate : {'OK' if d.get('validate_ok') else d.get('validate_error')}")
    if d.get("failure_excerpt"):
        print("-" * 68)
        for ln in d["failure_excerpt"]:
            print("  " + ln)


def _emit(payload: dict, formatter: Callable[[dict], None], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        formatter(payload)
    return 0 if payload.get("ok") else 1


def _run_live_with_ctrl_c(
    route_path: Path,
    *,
    cycles: int | None,
    resume_dir: Path | None,
    record_video: bool,
    wait_focus_s: float,
    log_cb: Callable[[str], None],
    on_run_dir: Callable[[Path], None] | None = None,
) -> dict:
    """Execute cmd_run_live with clean Ctrl+C (SIGINT) -> stop_event graceful halt."""
    stop_event = threading.Event()
    prev_handler = None
    installed = False

    def _on_sigint(_signum, _frame):
        if not stop_event.is_set():
            stop_event.set()
            log_cb("!!! Ctrl+C: запрошена безопасная остановка цикла (финализация видео и отпускание клавиш)...")

    if threading.current_thread() is threading.main_thread():
        try:
            prev_handler = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _on_sigint)
            installed = True
        except Exception:
            installed = False
    try:
        return cmd_run_live(
            route_path,
            cycles=cycles,
            resume_dir=resume_dir,
            stop_event=stop_event,
            wait_focus_s=wait_focus_s,
            record_video=record_video,
            log_cb=log_cb,
            on_run_dir=on_run_dir,
        )
    finally:
        if installed and prev_handler is not None:
            try:
                signal.signal(signal.SIGINT, prev_handler)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Interactive terminal menu (zero-Tkinter replacement for the GUI launcher)
# ---------------------------------------------------------------------------

def _is_interactive_stdin() -> bool:
    if not sys.stdin or sys.stdin.closed or not sys.stdin.isatty():
        return False
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt
            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            mode = ctypes.c_uint32()
            # NUL device has isatty()==True on Windows, but GetConsoleMode fails on NUL!
            return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
        except Exception:
            return False
    return True


def _prompt(text: str, input_fn: Callable[[str], str] = input) -> str | None:
    try:
        return input_fn(text).strip()
    except (EOFError, KeyboardInterrupt):
        return None


def run_interactive_menu(
    route_path: Path,
    *,
    ui_prefs_path: Path | None = None,
    input_fn: Callable[[str], str] = input,
) -> int:
    route_path = _ensure_route_file(route_path)

    def _log_stderr(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    while True:
        prefs = _load_ui_prefs(ui_prefs_path)
        rec_on = bool(prefs.get("record_video", False))
        print()
        _print_header("EDAPGui Trade Loop — CLI (без GUI)")
        print(f"  Маршрут : {route_path}")
        print(
            f"  Видео   : {'ВКЛ' if rec_on else 'ВЫКЛ'} "
            f"(фрагменты {int(DEFAULT_SEGMENT_DURATION_S // 60)} мин, лимит {_fmt_gb(DEFAULT_MAX_TOTAL_BYTES)}, "
            f"стоп < {_fmt_gb(DEFAULT_MIN_FREE_BYTES)})"
        )
        print("-" * 68)
        print("   1. Статус корабля и станции (status)")
        print("   2. Предполётная проверка (preflight)")
        print("   3. Запустить 1 цикл (контролируемый)")
        print("   4. Запустить все циклы по конфигу (live)")
        print("   5. Продолжить последний запуск (resume)")
        print("   6. Поиск выгодных маршрутов Spansh (discover)")
        print("   7. Офлайн-симуляция маршрута (simulate)")
        print("   8. Показать / изменить настройки маршрута (config)")
        print(f"   9. Переключить запись видео (сейчас: {'ВКЛ' if rec_on else 'ВЫКЛ'})")
        print("  10. История запусков и статистика видео (runs / videos)")
        print("  11. Калибровка HUD корабля (calibrate live)")
        print("  12. Сверка последнего чекпоинта с журналом (reconcile)")
        print("   0. Выход")
        print("-" * 68)
        choice = _prompt("Выберите пункт [0-12]: ", input_fn)
        if choice is None or choice in ("0", "q", "quit", "exit"):
            print("Выход из EDAPGui CLI.")
            return 0
        if choice == "":
            continue

        try:
            if choice == "1":
                _format_status(cmd_inspect_current())
            elif choice == "2":
                _format_preflight(cmd_preflight(route_path))
            elif choice in ("3", "4", "5"):
                resume_dir = None
                cycles = 1 if choice == "3" else None
                if choice == "5":
                    resume_dir = _find_latest_live_run()
                    if resume_dir is None:
                        print("Не найдено ни одного предыдущего live-запуска для продолжения.")
                        continue
                    print(f"Будет продолжен запуск: {resume_dir}")
                info = cmd_validate(route_path)
                cyc_show = cycles if cycles is not None else info["cycles"]
                print(
                    f"\nГотов к живому запуску:\n"
                    f"  Туда   : {info['outbound']}\n"
                    f"  Обратно: {info['return_leg']}\n"
                    f"  Циклов : {cyc_show} | Видео: {'ВКЛ' if rec_on else 'ВЫКЛ'}\n"
                    f"  Стоп   : клавиша End в игре или Ctrl+C в консоли"
                )
                ans = (_prompt("Подтвердить живой запуск? [y/N]: ", input_fn) or "").lower()
                if ans not in ("y", "yes", "д", "да"):
                    print("Запуск отменён.")
                    continue
                out = _run_live_with_ctrl_c(
                    route_path,
                    cycles=cycles,
                    resume_dir=resume_dir,
                    record_video=rec_on,
                    wait_focus_s=15.0,
                    log_cb=_log_stderr,
                )
                _format_run_result(out, title="Живой запуск")
            elif choice == "6":
                rad_s = _prompt("Радиус поиска в ly (Enter = из конфига): ", input_fn)
                rad = float(rad_s) if rad_s else None
                _format_discover(cmd_discover_routes(route_path, radius_ly=rad))
            elif choice == "7":
                cyc_s = _prompt("Сколько циклов симулировать (Enter = из конфига): ", input_fn)
                cyc = int(cyc_s) if cyc_s else None
                out = cmd_simulate(route_path, cycles=cyc, log_cb=_log_stderr)
                _format_run_result(out, title="Офлайн-симуляция")
            elif choice == "8":
                _format_config(cmd_config_show(route_path, ui_prefs_path=ui_prefs_path))
                print("\nБыстрое изменение (Enter — пропустить):")
                c_val = _prompt("  Циклов (cycles): ", input_fn)
                auto_val = _prompt("  Автономный режим Spansh (on/off): ", input_fn)
                scoop_val = _prompt("  Заправка у звёзд Fuel Scoop (on/off): ", input_fn)
                sb_val = _prompt("  Порог заправки scoop_below_pct (%): ", input_fn)
                st_val = _prompt("  Цель заправки scoop_target_pct (%): ", input_fn)
                mc_val = _prompt("  Макс. товаров на плечо (1-10): ", input_fn)
                res_cfg = cmd_config_set(
                    route_path,
                    cycles=int(c_val) if c_val else None,
                    autonomous=_parse_bool_arg(auto_val) if auto_val else None,
                    fuel_scoop=_parse_bool_arg(scoop_val) if scoop_val else None,
                    scoop_below_pct=float(sb_val) if sb_val else None,
                    scoop_target_pct=float(st_val) if st_val else None,
                    max_commodities=int(mc_val) if mc_val else None,
                    ui_prefs_path=ui_prefs_path,
                )
                if res_cfg["changes"]:
                    print("Сохранено:", ", ".join(res_cfg["changes"]))
                else:
                    print("Изменений не внесено.")
            elif choice == "9":
                new_val = not rec_on
                _save_ui_prefs({"record_video": new_val}, ui_prefs_path)
                print(f"Запись видео переключена: {'ВКЛ' if new_val else 'ВЫКЛ'}")
            elif choice == "10":
                _format_runs(cmd_runs_summary())
                print()
                _format_videos(cmd_videos_summary())
            elif choice == "11":
                out = cmd_calibrate_hud(save=True, wait_focus_s=15.0, log_cb=_log_stderr)
                print(json.dumps(out, indent=2, ensure_ascii=False))
            elif choice == "12":
                latest = _find_latest_live_run()
                if latest is None:
                    print("Чекпоинты не найдены.")
                else:
                    print(f"Сверка чекпоинта: {latest}")
                    out = cmd_reconcile(latest)
                    print(json.dumps(out, indent=2, ensure_ascii=False))
            else:
                print(f"Неизвестный пункт: {choice!r}")
        except Exception as exc:
            print(f"ОШИБКА: {type(exc).__name__}: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Argument parser & main entry point
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="edap_cli.py",
        description="EDAPGui Trade Loop — standalone CLI (без GUI)",
    )
    parser.add_argument("--route", default=str(DEFAULT_ROUTE_PATH), help="Путь к JSON конфигурации маршрута")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Выводить результат в JSON вместо таблиц")
    sub = parser.add_subparsers(dest="cmd")

    def _add_json(p: argparse.ArgumentParser) -> None:
        p.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS, help="Выводить результат в JSON")

    def _add_route(p: argparse.ArgumentParser) -> None:
        p.add_argument("--route", default=argparse.SUPPRESS, help="Путь к JSON конфигурации маршрута")

    p_menu = sub.add_parser("menu", help="Интерактивное текстовое меню (по умолчанию без аргументов)")
    _add_route(p_menu)

    p_st = sub.add_parser("status", aliases=["inspect"], help="Статус корабля, станции, трюма, топлива и баланса")
    _add_json(p_st)

    p_pre = sub.add_parser("preflight", help="Предполётная проверка (только чтение)")
    _add_route(p_pre)
    _add_json(p_pre)

    p_val = sub.add_parser("validate", help="Строгая проверка JSON маршрута")
    _add_route(p_val)
    _add_json(p_val)

    p_sim = sub.add_parser("simulate", help="Офлайн-симуляция маршрута")
    _add_route(p_sim)
    _add_json(p_sim)
    p_sim.add_argument("--cycles", type=int, default=None)
    p_sim.add_argument("--hops", type=int, default=2)
    p_sim.add_argument("--ship", default=None)

    p_disc = sub.add_parser("discover", aliases=["discover-routes"], help="Поиск выгодных маршрутов через Spansh")
    _add_route(p_disc)
    _add_json(p_disc)
    p_disc.add_argument("--radius", type=float, default=None)
    p_disc.add_argument("--apply", type=int, default=None, help="Применить кандидата #N (1..5) к JSON маршрута")

    p_cal = sub.add_parser("calibrate", aliases=["calibrate-hud"], help="Калибровка HUD корабля (только чтение)")
    _add_json(p_cal)
    p_cal.add_argument("--ship", default=None)
    p_cal.add_argument("--image", default=None)
    p_cal.add_argument("--station", default=None)
    p_cal.add_argument("--no-save", action="store_true")
    p_cal.add_argument("--wait-focus", type=float, default=15.0)

    p_rec = sub.add_parser("reconcile", help="Сверка чекпоинта с журналом игры")
    _add_json(p_rec)
    p_rec.add_argument("--checkpoint", default=None, help="Папка запуска с checkpoint.json")
    p_rec.add_argument("--latest", action="store_true", help="Использовать последний live-запуск")

    p_runs = sub.add_parser("runs", help="Список последних запусков и причин остановок")
    _add_json(p_runs)
    p_runs.add_argument("--limit", type=int, default=12)
    p_runs.add_argument("--all", action="store_true", dest="include_sim", help="Включить офлайн-симуляции")

    p_ir = sub.add_parser("inspect-run", help="Полный диагностический пакет запуска (логи, ключи, диагноз, кадры видео)")
    _add_json(p_ir)
    p_ir.add_argument("--run", default=None, help="Путь к папке запуска (по умолчанию — последний live-запуск)")
    p_ir.add_argument("--latest", action="store_true", help="Выбрать последний live-запуск")
    p_ir.add_argument("--tail", type=int, default=35, help="Сколько последних строк run.log показать")
    p_ir.add_argument("--keys-tail", type=int, default=25, help="Сколько последних строк keys.log показать")
    p_ir.add_argument("--events-tail", type=int, default=15, help="Сколько последних событий events.jsonl показать")
    p_ir.add_argument("--extract-frames", type=int, default=0, help="Извлечь N кадров из последних 12 с видео")
    p_ir.add_argument("--frames-out", default=None, help="Папка для извлечённых PNG кадров")
    p_ir.add_argument("--no-live-game", action="store_true", help="Не читать текущий Status.json игры")

    p_exit = sub.add_parser("exit-game", help="Штатно закрыть игру после остановки автопилота (WM_CLOSE)")
    _add_json(p_exit)
    p_exit.add_argument("--yes", "--confirm-live", dest="confirm_live", action="store_true")
    p_cancel = sub.add_parser("cancel-jump", help="Остановить автопилот и отменить активную зарядку FSD до отсчёта")
    _add_json(p_cancel)
    p_cancel.add_argument("--yes", "--confirm-live", dest="confirm_live", action="store_true")

    p_stop = sub.add_parser("stop", help="Мягко остановить активный фоновый live-запуск (CLI или GUI)")
    _add_json(p_stop)
    p_stop.add_argument("--wait", type=float, default=10.0, help="Ждать завершения процесса до N сек (0 — не ждать)")

    p_test = sub.add_parser("test", help="Запустить эталонный офлайн-набор регрессионных тестов + validate")
    _add_route(p_test)
    _add_json(p_test)
    p_test.add_argument("--fast", action="store_true", help="Запустить только test_trade_loop_system")
    p_test.add_argument("-k", "--pattern", default=None, help="Фильтр имён тестов unittest -k")
    p_test.add_argument("--skip-validate", action="store_true", help="Не запускать validate конфига")

    p_vid = sub.add_parser("videos", help="Статистика видеозаписей (лимит 20 ГБ, остаток диска, защищённые ошибки)")
    _add_json(p_vid)

    p_cfg = sub.add_parser("config", help="Просмотр и изменение настроек маршрута")
    _add_route(p_cfg)
    _add_json(p_cfg)
    cfg_sub = p_cfg.add_subparsers(dest="cfg_cmd")
    p_cfg_show = cfg_sub.add_parser("show", help="Показать текущие настройки")
    _add_route(p_cfg_show)
    _add_json(p_cfg_show)

    p_cfg_set = cfg_sub.add_parser("set", help="Изменить параметры маршрута / записи видео")
    _add_route(p_cfg_set)
    _add_json(p_cfg_set)
    p_cfg_set.add_argument("--cycles", type=int, default=None)
    p_cfg_set.add_argument("--credit-reserve", type=int, default=None)
    p_cfg_set.add_argument("--autonomous", type=_parse_bool_arg, default=None)
    p_cfg_set.add_argument("--search-radius", type=float, default=None)
    p_cfg_set.add_argument("--dynamic-trade", type=_parse_bool_arg, default=None)
    p_cfg_set.add_argument("--max-commodities", type=int, default=None)
    p_cfg_set.add_argument("--min-cycle-profit", type=int, default=None)
    p_cfg_set.add_argument("--fuel-scoop", type=_parse_bool_arg, default=None)
    p_cfg_set.add_argument("--scoop-below", type=float, default=None)
    p_cfg_set.add_argument("--scoop-target", type=float, default=None)
    p_cfg_set.add_argument("--record-video", type=_parse_bool_arg, default=None)

    p_cfg_cur = cfg_sub.add_parser("set-station-current", help="Записать текущую станцию из игры как Станцию A или B")
    _add_route(p_cfg_cur)
    _add_json(p_cfg_cur)
    p_cfg_cur.add_argument("slot", choices=["A", "B", "a", "b"], help="Слот станции: A (origin) или B (destination)")

    p_run = sub.add_parser("run", help="Запуск живого торгового цикла")
    _add_route(p_run)
    _add_json(p_run)
    p_run.add_argument("--cycles", type=int, default=None)
    p_run.add_argument("--resume", default=None, help="Папка чекпоинта для продолжения")
    p_run.add_argument("--resume-latest", action="store_true", help="Продолжить последний live-запуск")
    vid_grp = p_run.add_mutually_exclusive_group()
    vid_grp.add_argument("--record-video", dest="record_video", action="store_true", default=None, help="Включить запись видео")
    vid_grp.add_argument("--no-record-video", dest="record_video", action="store_false", help="Выключить запись видео")
    p_run.add_argument("--wait-focus", type=float, default=15.0, help="Ожидание фокуса окна игры, сек (по умолчанию 15)")
    p_run.add_argument("--ndjson", action="store_true", help="Потоковый NDJSON-вывод событий в stdout в реальном времени")
    p_run.add_argument("--yes", "--confirm-live", dest="confirm_live", action="store_true", help="Подтвердить живой ввод без интерактивного запроса")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    route_path = Path(getattr(args, "route", None) or DEFAULT_ROUTE_PATH)
    as_json = bool(getattr(args, "as_json", False))

    if args.cmd is None or args.cmd == "menu":
        return run_interactive_menu(route_path)

    log_cb = lambda m: print(m, file=sys.stderr, flush=True)

    try:
        if args.cmd in ("status", "inspect"):
            return _emit(cmd_inspect_current(), _format_status, as_json=as_json)

        if args.cmd == "preflight":
            return _emit(cmd_preflight(route_path), _format_preflight, as_json=as_json)

        if args.cmd == "validate":
            return _emit(cmd_validate(route_path), _format_validate, as_json=as_json)

        if args.cmd == "simulate":
            out = cmd_simulate(route_path, cycles=args.cycles, hops=args.hops, ship=args.ship, log_cb=log_cb)
            return _emit(out, lambda d: _format_run_result(d, title="Офлайн-симуляция"), as_json=as_json)

        if args.cmd in ("discover", "discover-routes"):
            out = cmd_discover_routes(route_path, radius_ly=args.radius)
            if args.apply is not None:
                cands = out.get("top_candidates") or []
                idx = int(args.apply)
                if not (1 <= idx <= len(cands)):
                    return _emit(
                        {"ok": False, "error": f"candidate_index_out_of_range({idx}, total={len(cands)})"},
                        lambda d: print(d["error"], file=sys.stderr),
                        as_json=as_json,
                    )
                chosen = cands[idx - 1]
                applied = _apply_station_endpoints(
                    route_path,
                    station_a=chosen["station_a"],
                    station_b=chosen["station_b"],
                )
                out["applied"] = applied
            return _emit(out, _format_discover, as_json=as_json)

        if args.cmd in ("calibrate", "calibrate-hud"):
            out = cmd_calibrate_hud(
                args.ship,
                image_path=Path(args.image) if args.image else None,
                expected_station=args.station,
                save=not args.no_save,
                wait_focus_s=float(args.wait_focus),
                log_cb=log_cb,
            )
            return _emit(out, lambda d: print(json.dumps(d, indent=2, ensure_ascii=False)), as_json=as_json)

        if args.cmd == "reconcile":
            cp_dir = Path(args.checkpoint) if args.checkpoint else (_find_latest_live_run() if args.latest else None)
            if cp_dir is None:
                return _emit({"ok": False, "error": "Укажите --checkpoint <dir> или --latest"}, lambda d: print(d["error"], file=sys.stderr), as_json=as_json)
            out = cmd_reconcile(cp_dir)
            return _emit(out, lambda d: print(json.dumps(d, indent=2, ensure_ascii=False)), as_json=as_json)

        if args.cmd == "runs":
            out = cmd_runs_summary(limit=args.limit, include_sim=bool(args.include_sim))
            return _emit(out, _format_runs, as_json=as_json)

        if args.cmd == "inspect-run":
            target_dir = Path(args.run) if args.run else _find_latest_live_run()
            if target_dir is None:
                return _emit({"ok": False, "error": "no_live_run_found"}, lambda d: print("Запуски не найдены.", file=sys.stderr), as_json=as_json)
            out = cmd_inspect_run(
                target_dir,
                tail=int(args.tail),
                keys_tail=int(args.keys_tail),
                events_tail=int(args.events_tail),
                extract_frames=int(args.extract_frames),
                frames_out=Path(args.frames_out) if args.frames_out else None,
                include_live_game=not bool(args.no_live_game),
            )
            return _emit(out, _format_inspect_run, as_json=as_json)

        if args.cmd == "exit-game":
            return _emit(cmd_exit_game() if args.confirm_live else {"ok": False, "error": "exit-game requires --yes"}, print, as_json=as_json)
        if args.cmd == "cancel-jump":
            if not args.confirm_live:
                out = {"ok": False, "error": "cancel-jump requires --yes"}
            else:
                from trade_loop_live_adapter import cancel_fsd_charge
                out = cancel_fsd_charge(stop_owner=lambda: cmd_stop_active(wait_s=3.0, reason="cli_cancel_jump"))
            return _emit(out, print, as_json=as_json)

        if args.cmd == "stop":
            out = cmd_stop_active(wait_s=float(args.wait))
            return _emit(out, _format_stop, as_json=as_json)

        if args.cmd == "test":
            out = cmd_run_tests(
                fast=bool(args.fast),
                pattern=args.pattern,
                route_path=route_path,
                skip_validate=bool(args.skip_validate),
            )
            return _emit(out, _format_tests, as_json=as_json)

        if args.cmd == "videos":
            out = cmd_videos_summary()
            return _emit(out, _format_videos, as_json=as_json)

        if args.cmd == "config":
            cfg_cmd = getattr(args, "cfg_cmd", None) or "show"
            if cfg_cmd == "show":
                out = cmd_config_show(route_path)
                return _emit(out, _format_config, as_json=as_json)
            if cfg_cmd == "set":
                out = cmd_config_set(
                    route_path,
                    cycles=args.cycles,
                    credit_reserve=args.credit_reserve,
                    autonomous=args.autonomous,
                    search_radius_ly=args.search_radius,
                    dynamic_trade=args.dynamic_trade,
                    max_commodities=args.max_commodities,
                    min_cycle_profit=args.min_cycle_profit,
                    fuel_scoop=args.fuel_scoop,
                    scoop_below_pct=args.scoop_below,
                    scoop_target_pct=args.scoop_target,
                    record_video=args.record_video,
                )
                return _emit(
                    out,
                    lambda d: print("Сохранено: " + (", ".join(d["changes"]) if d["changes"] else "без изменений")),
                    as_json=as_json,
                )
            if cfg_cmd == "set-station-current":
                out = cmd_config_set_station_current(route_path, args.slot)
                return _emit(
                    out,
                    lambda d: print("Сохранено: " + ", ".join(d["changes"])),
                    as_json=as_json,
                )
            return 2

        if args.cmd == "run":
            resume_dir = Path(args.resume) if args.resume else (_find_latest_live_run() if args.resume_latest else None)
            if args.resume_latest and resume_dir is None:
                return _emit({"ok": False, "error": "no_previous_live_run_to_resume"}, lambda d: print("Не найден предыдущий live-запуск.", file=sys.stderr), as_json=as_json)

            if args.record_video is None:
                rec_video = bool(_load_ui_prefs().get("record_video", False))
            else:
                rec_video = bool(args.record_video)

            ndjson = bool(getattr(args, "ndjson", False))
            if not args.confirm_live:
                if as_json or ndjson or not _is_interactive_stdin():
                    return _emit(
                        {"ok": False, "error": "live_run_requires_--yes_or_--confirm-live_in_non_interactive_mode"},
                        lambda d: print("Для неинтерактивного живого запуска укажите --yes (или --confirm-live).", file=sys.stderr),
                        as_json=(as_json or ndjson),
                    )
                info = cmd_validate(route_path)
                cyc_show = args.cycles if args.cycles is not None else info["cycles"]
                print(
                    f"Живой запуск: {info['outbound']} | циклов: {cyc_show} | "
                    f"видео: {'ВКЛ' if rec_video else 'ВЫКЛ'}",
                    file=sys.stderr,
                )
                ans = (_prompt("Подтвердить живой запуск? [y/N]: ") or "").lower()
                if ans not in ("y", "yes", "д", "да"):
                    return _emit({"ok": False, "error": "cancelled_by_user"}, lambda _d: print("Отменено."), as_json=as_json)

            ndjson_lock = threading.Lock()

            def _emit_ndjson(obj: dict) -> None:
                with ndjson_lock:
                    print(json.dumps(obj, ensure_ascii=False), flush=True)

            active_log = (
                (lambda m: _emit_ndjson({"type": "log", "ts": datetime.now().isoformat(timespec="milliseconds"), "msg": m}))
                if ndjson
                else log_cb
            )
            on_run_dir = (
                (lambda d: _emit_ndjson({"type": "start", "ts": datetime.now().isoformat(timespec="seconds"), "run_id": d.name, "run_dir": str(d)}))
                if ndjson
                else None
            )

            out = _run_live_with_ctrl_c(
                route_path,
                cycles=args.cycles,
                resume_dir=resume_dir,
                record_video=rec_video,
                wait_focus_s=float(args.wait_focus),
                log_cb=active_log,
                on_run_dir=on_run_dir,
            )
            if ndjson:
                _emit_ndjson({"type": "result", "ts": datetime.now().isoformat(timespec="seconds"), **out})
                return 0 if out.get("ok") else 1
            return _emit(out, lambda d: _format_run_result(d, title="Живой запуск"), as_json=as_json)

        return 2
    except Exception as exc:
        err = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return _emit(err, lambda d: print(f"ОШИБКА: {d['error']}", file=sys.stderr), as_json=as_json)


if __name__ == "__main__":
    raise SystemExit(main())
