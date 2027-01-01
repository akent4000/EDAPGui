"""Standalone GUI & CLI entry point for EDAPGui Two-System Autonomous Trade Loop.

Provides:
- Route JSON validation & template creation
- Read-only current-station inspector (helps fill System A / System B IDs cleanly)
- Read-only preflight check (verifies ship, ADC/SCA, HUD profile, credits, cargo, station)
- Read-only universal HUD calibration (any ship, from PNG archive or live game frame)
- Deterministic offline route simulator (tests full multi-cycle profit & safety guards)
- Supervised / autonomous live loop execution with emergency stop hotkey ('End')
- Read-only journal reconciliation for any uncertain checkpoint
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
DEFAULT_ROUTE_PATH = ROOT / "configs" / "trade_loop_route.json"
EXAMPLE_ROUTE_PATH = ROOT / "configs" / "trade_loop_route.example.json"
DEFAULT_UI_PREFS_PATH = ROOT / "configs" / "trade_loop_ui.json"
RUNS_DIR = ROOT / "runs" / "trade-loop"
ACTIVE_RUN_FILE = RUNS_DIR / ".active_run.json"
STOP_SIGNAL_FILENAME = ".stop_requested"


def _load_ui_prefs(path: Path | None = None) -> dict:
    p = path or DEFAULT_UI_PREFS_PATH
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}


def _save_ui_prefs(updates: dict, path: Path | None = None) -> None:
    p = path or DEFAULT_UI_PREFS_PATH
    try:
        data = _load_ui_prefs(p)
        data.update(updates)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def launch_gui_process(route_path: Path | None = None) -> subprocess.Popen:
    """Launch this standalone GUI window in a separate process (used by EDAPGui button and Restart)."""
    py = ROOT / "venv" / "Scripts" / "python.exe"
    exe = str(py) if py.is_file() else sys.executable
    cmd = [exe, "-B", str(Path(__file__).resolve())]
    if route_path is not None:
        cmd.extend(["--gui-route", str(route_path)])
    return subprocess.Popen(cmd, cwd=str(ROOT))


def _ensure_route_file(path: Path) -> Path:
    if not path.is_file() and EXAMPLE_ROUTE_PATH.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(EXAMPLE_ROUTE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    return path


def _make_run_dir(prefix: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    d = RUNS_DIR / f"{prefix}-{stamp}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cmd_validate(route_path: Path) -> dict:
    from trade_loop_config import load_route_file
    route = load_route_file(route_path)
    return {
        "ok": True,
        "route_name": route.route_name,
        "digest": route.digest,
        "ship": asdict(route.ship),
        "outbound": f"{route.outbound.origin.system}/{route.outbound.origin.station} -> {route.outbound.destination.system}/{route.outbound.destination.station} ({route.outbound.order.commodity})",
        "return_leg": f"{route.return_leg.origin.system}/{route.return_leg.origin.station} -> {route.return_leg.destination.system}/{route.return_leg.destination.station} ({route.return_leg.order.commodity})",
        "cycles": route.limits.cycles,
    }


def cmd_simulate(route_path: Path, *, cycles: int | None = None, hops: int = 2, ship: str | None = None, log_cb=None) -> dict:
    from trade_loop_config import load_route_file
    from trade_loop_engine import TradeLoopEngine
    from trade_loop_live_adapter import VirtualTradeLoopPorts
    from trade_loop_store import CheckpointStore

    route = load_route_file(route_path)
    if cycles is not None:
        route = replace(route, limits=replace(route.limits, cycles=cycles))
    run_dir = _make_run_dir("sim")
    store = CheckpointStore(run_dir, route_digest=route.digest)
    ports = VirtualTradeLoopPorts(route, ship_type=ship, hops_per_leg=hops, log_cb=log_cb)
    engine = TradeLoopEngine(route, store, ports)
    res = engine.run()
    return {
        "ok": res.status == "COMPLETED",
        "result": asdict(res),
        "sim_ship": ports.ship_type,
        "sim_capacity": ports.cargo_capacity,
        "final_balance": ports.balance,
        "final_fuel": round(ports.fuel_main, 2),
        "final_cargo": sum(ports.cargo_items.values()),
    }


def cmd_inspect_current(journal_dir: Path | None = None) -> dict:
    from trade_loop_live_adapter import DEFAULT_JOURNAL_DIR, read_live_game_snapshot
    snap = read_live_game_snapshot(journal_dir or DEFAULT_JOURNAL_DIR, require_fresh_status=False)
    return {
        "ok": True,
        "ship_type": snap.ship_type,
        "ship_id": snap.ship_id,
        "ship_ident": snap.ship_ident,
        "cargo_capacity": snap.cargo_capacity,
        "has_adc": snap.has_adc,
        "has_sca": snap.has_sca,
        "has_fuel_scoop": snap.has_fuel_scoop,
        "max_jump_range_ly": round(snap.max_jump_range_ly, 2),
        "hud_profile": snap.hud_profile_name,
        "hud_profile_verified": snap.hud_profile_verified,
        "docked": snap.docked,
        "foreground": snap.foreground,
        "balance": snap.balance,
        "fuel": f"{snap.fuel_main:.2f}/{snap.fuel_capacity:.2f}",
        "cargo_count": snap.cargo_count,
        "endpoint_snippet": {
            "system": snap.system,
            "system_address": snap.system_address,
            "station": snap.station,
            "market_id": snap.market_id,
            "body_id": None,
        },
    }


def _wait_for_game_foreground(
    timeout_s: float = 15.0,
    *,
    stop_event: threading.Event | None = None,
    log_cb=None,
) -> bool:
    """Wait for the user to click/Alt-Tab into Elite Dangerous (never steals focus)."""
    from trade_loop_live_adapter import _find_game_window
    hwnd, fg = _find_game_window()
    if fg:
        return True
    if not hwnd:
        if log_cb:
            log_cb("Окно 'Elite - Dangerous (CLIENT)' не найдено. Запустите игру.")
        return False
    if log_cb:
        log_cb(f"Переключитесь на окно Elite Dangerous (ожидание фокуса до {int(timeout_s)} с)...")
    deadline = time.monotonic() + timeout_s
    last_rem = -1
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        _, fg = _find_game_window()
        if fg:
            time.sleep(0.35)
            _, fg2 = _find_game_window()
            if fg2:
                if log_cb:
                    log_cb("Фокус окна Elite Dangerous подтверждён — начинаю.")
                return True
        rem = int(deadline - time.monotonic())
        if log_cb and rem != last_rem and rem in (10, 5, 3, 2, 1):
            log_cb(f"Ожидание фокуса игры... осталось {rem} с")
            last_rem = rem
        time.sleep(0.15)
    return False


def cmd_preflight(route_path: Path, journal_dir: Path | None = None, *, require_foreground: bool = False) -> dict:
    from trade_loop_config import load_route_file
    from trade_loop_engine import evaluate_preflight
    from trade_loop_live_adapter import DEFAULT_JOURNAL_DIR, read_live_game_snapshot

    route = load_route_file(route_path)
    snap = read_live_game_snapshot(
        journal_dir or DEFAULT_JOURNAL_DIR,
        require_fresh_status=True,
        max_status_age_s=route.limits.max_status_age_s,
    )
    return evaluate_preflight(route, snap, require_foreground=require_foreground)


def cmd_calibrate_hud(
    ship_type: str | None = None,
    *,
    image_path: Path | None = None,
    expected_station: str | None = None,
    save: bool = True,
    wait_focus_s: float = 0.0,
    log_cb=None,
) -> dict:
    import cv2
    from paddleocr import TextRecognition
    import ship_hud_runtime as shr

    if image_path is not None:
        img = cv2.imread(str(image_path))
        if img is None:
            return {"ok": False, "reason": f"failed_to_read_image: {image_path}"}
        resolved_ship = (ship_type or "universal").casefold()
        station = expected_station
    else:
        if wait_focus_s > 0 and not _wait_for_game_foreground(wait_focus_s, log_cb=log_cb):
            return {"ok": False, "reason": "game_window_not_focused_within_wait"}
        from game_hud_diagnostic import live_frame, validate_window, windows_reader
        from trade_loop_live_adapter import DEFAULT_JOURNAL_DIR, read_live_game_snapshot
        snap = read_live_game_snapshot(DEFAULT_JOURNAL_DIR, require_fresh_status=False)
        resolved_ship = (ship_type or snap.ship_type or "universal").casefold()
        station = expected_station or snap.station
        w = windows_reader()
        validate_window(w)
        raw, _, w2 = live_frame()
        if w != w2:
            return {"ok": False, "reason": "window_changed_during_capture"}
        img = cv2.cvtColor(raw, cv2.COLOR_BGRA2BGR) if raw.shape[2] == 4 else raw

    model_dir = Path.home() / ".paddlex/official_models/cyrillic_PP-OCRv5_mobile_rec"
    if not model_dir.is_dir():
        return {"ok": False, "reason": f"local_ocr_model_missing: {model_dir}"}
    model = TextRecognition(model_name="cyrillic_PP-OCRv5_mobile_rec", model_dir=str(model_dir), enable_mkldnn=True)

    def ocr_batch(crops):
        return [shr.TextObs(str(r["rec_text"]), float(r["rec_score"])) for r in model.predict(crops)]

    res = shr.calibrate_quick_menu_from_frame(img, ocr_batch, resolved_ship, expected_station=station)
    if res.get("ok") and save:
        saved = shr.save_hud_profile(resolved_ship, res["profile"])
        res["saved_to"] = str(saved)
    return res


def cmd_discover_routes(
    route_path: Path,
    *,
    radius_ly: float | None = None,
    journal_dir: Path | None = None,
) -> dict:
    from autonomous_route_discovery import (
        evaluate_route_switch,
        fetch_spansh_stations,
        load_route_blacklist,
    )
    from trade_loop_config import load_route_file
    from trade_loop_engine import evaluate_cycle_profitability
    from trade_loop_live_adapter import DEFAULT_JOURNAL_DIR, LiveTradeLoopPorts, read_live_game_snapshot

    route = load_route_file(route_path)
    jdir = journal_dir or DEFAULT_JOURNAL_DIR
    snap = read_live_game_snapshot(jdir, require_fresh_status=False)
    ports = LiveTradeLoopPorts(route, journal_dir=jdir)
    dyn = route.dynamic_trade
    auto = route.autonomous
    eff_radius = float(radius_ly) if radius_ly is not None else float(auto.search_radius_ly)

    # Estimate current loop profitability from cached/live markets
    cur_profit = 0
    mkt_a = ports.get_cached_station_market(route.outbound.origin)
    mkt_b = ports.get_cached_station_market(route.outbound.destination)
    spendable = max(0, snap.balance - route.limits.credit_reserve)
    if mkt_a and mkt_b:
        ev_cur = evaluate_cycle_profitability(
            mkt_a,
            mkt_b,
            cargo_capacity=snap.cargo_capacity,
            spendable_credits=spendable,
            min_leg_profit_per_ton=dyn.min_leg_profit_per_ton,
            max_commodities=dyn.max_commodities_per_leg,
        )
        cur_profit = int(ev_cur["cycle_profit"])

    stations = fetch_spansh_stations(
        snap.system,
        search_radius_ly=eff_radius,
        max_arrival_ls=auto.max_arrival_ls,
        require_large_pad=True,
        allow_planetary=auto.allow_planetary,
        allow_carriers=auto.allow_carriers,
        max_market_age_hours=auto.max_market_age_hours,
        require_refuel_service=True,
        max_stations=180,
    )
    blacklist = load_route_blacklist(ports.blacklist_path)
    dec = evaluate_route_switch(
        stations,
        current_market_id=snap.market_id,
        current_pair_market_ids=(route.outbound.origin.market_id, route.outbound.destination.market_id),
        cargo_capacity=snap.cargo_capacity,
        spendable_credits=spendable,
        laden_jump_range_ly=snap.laden_jump_range_ly,
        unladen_jump_range_ly=snap.max_jump_range_ly or None,
        fuel_capacity=snap.fuel_capacity,
        max_fuel_per_jump=snap.max_fuel_per_jump,
        min_fuel_tons=route.ship.min_fuel_tons,
        has_fuel_scoop=snap.has_fuel_scoop,
        current_cycle_profit=cur_profit,
        current_cycle_seconds=960.0,
        min_cycle_profit=dyn.min_cycle_profit,
        min_leg_profit_per_ton=dyn.min_leg_profit_per_ton,
        max_commodities_per_leg=dyn.max_commodities_per_leg,
        max_loop_leg_ly=auto.max_loop_leg_ly,
        max_relocation_hops=auto.max_relocation_hops,
        horizon_cycles=auto.horizon_cycles,
        min_switch_net_gain=auto.min_switch_net_gain,
        min_switch_ratio=auto.min_switch_ratio,
        blacklist=blacklist,
    )
    return {
        "ok": True,
        "reference_system": snap.system,
        "ship": snap.ship_type,
        "cargo_capacity": snap.cargo_capacity,
        "has_fuel_scoop": snap.has_fuel_scoop,
        "max_jump_range_ly": round(snap.max_jump_range_ly, 2),
        "stations_scanned": len(stations),
        "current_cycle_profit": dec.current_cycle_profit,
        "current_credits_per_hour": dec.current_credits_per_hour,
        "should_switch": dec.should_switch,
        "reason": dec.reason,
        "top_candidates": [
            {
                "route": f"{c.station_a.system}/{c.station_a.station} <-> {c.station_b.system}/{c.station_b.station}",
                "leg_ly": c.leg_distance_ly,
                "arrival_ls": [round(c.station_a.distance_to_arrival_ls), round(c.station_b.distance_to_arrival_ls)],
                "cycle_profit": c.cycle_profit,
                "credits_per_hour": round(c.credits_per_hour),
                "sustainable_cycles": c.sustainable_cycles,
                "reloc_ly": c.relocation_distance_ly,
                "reloc_hops": c.relocation_hops,
                "reloc_cost_cr": c.relocation_opportunity_cost_cr,
                "net_gain_cr": c.expected_net_gain_cr,
                "outbound_items": [f"{p.quantity}t {p.display_name} (+{p.unit_profit}/t)" for p in c.outbound_plan],
                "return_items": [f"{p.quantity}t {p.display_name} (+{p.unit_profit}/t)" for p in c.return_plan],
                "station_a": {
                    "system": c.station_a.system,
                    "system_address": c.station_a.system_address,
                    "station": c.station_a.station,
                    "market_id": c.station_a.market_id,
                    "body_id": None,
                },
                "station_b": {
                    "system": c.station_b.system,
                    "system_address": c.station_b.system_address,
                    "station": c.station_b.station,
                    "market_id": c.station_b.market_id,
                    "body_id": None,
                },
            }
            for c in dec.top_candidates
        ],
    }


def cmd_reconcile(checkpoint_dir: Path, journal_dir: Path | None = None) -> dict:
    from trade_loop_live_adapter import DEFAULT_JOURNAL_DIR, reconcile_checkpoint_with_journal
    from trade_loop_store import CheckpointStore

    store = CheckpointStore(checkpoint_dir)
    return reconcile_checkpoint_with_journal(store, journal_dir or DEFAULT_JOURNAL_DIR)


def cmd_run_live(
    route_path: Path,
    *,
    cycles: int | None = None,
    resume_dir: Path | None = None,
    stop_event: threading.Event | None = None,
    wait_focus_s: float = 15.0,
    record_video: bool = False,
    log_cb=None,
    on_run_dir=None,
) -> dict:
    from trade_loop_config import load_route_file
    from trade_loop_engine import TradeLoopEngine
    from trade_loop_live_adapter import LiveTradeLoopPorts
    from trade_loop_store import CheckpointStore

    effective_stop = stop_event if stop_event is not None else threading.Event()

    if wait_focus_s > 0 and not _wait_for_game_foreground(wait_focus_s, stop_event=effective_stop, log_cb=log_cb):
        return {"ok": False, "error": "game_window_not_focused_within_wait"}

    route = load_route_file(route_path)
    if cycles is not None:
        route = replace(route, limits=replace(route.limits, cycles=cycles))
    run_dir = resume_dir or _make_run_dir("live")
    stop_signal_path = run_dir / STOP_SIGNAL_FILENAME
    try:
        stop_signal_path.unlink()
    except FileNotFoundError:
        pass
    if on_run_dir is not None:
        try:
            on_run_dir(run_dir)
        except Exception:
            pass
    store = CheckpointStore(run_dir, route_digest=route.digest)

    run_log_path = run_dir / "run.log"
    run_log_lock = threading.Lock()

    def _write_run_log(msg: str) -> None:
        try:
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            with run_log_lock:
                with run_log_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{stamp}] {msg}\n")
        except Exception:
            pass

    def _base_log_cb(msg: str) -> None:
        _write_run_log(msg)
        if log_cb:
            log_cb(msg)

    # Register active run so external CLI (`edap_cli.py stop` / `inspect-run`) can monitor & stop it safely
    active_payload = {
        "pid": os.getpid(),
        "run_id": run_dir.name,
        "run_dir": str(run_dir),
        "route_path": str(route_path),
        "stop_file": str(stop_signal_path),
        "started_at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        ACTIVE_RUN_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_act = ACTIVE_RUN_FILE.with_suffix(".json.tmp")
        tmp_act.write_text(json.dumps(active_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp_act, ACTIVE_RUN_FILE)
    except Exception:
        pass

    watcher_done = threading.Event()

    def _watch_stop_file() -> None:
        while not watcher_done.is_set() and not effective_stop.is_set():
            if stop_signal_path.is_file():
                _base_log_cb("!!! Внешний CLI-стоп (.stop_requested): безопасная остановка цикла...")
                effective_stop.set()
                break
            watcher_done.wait(0.25)

    watcher_thread = threading.Thread(target=_watch_stop_file, name="EDAPStopFileWatcher", daemon=True)
    watcher_thread.start()

    recorder = None
    active_log_cb = _base_log_cb
    key_event_cb = None
    if record_video:
        from trade_loop_recorder import GameSessionRecorder
        recorder = GameSessionRecorder(
            run_dir / "session.mp4",
            fps=4.0,
            max_width=1280,
            storage_root=RUNS_DIR,
            log_cb=_base_log_cb,
            key_log_path=run_dir / "keys.log",
        )
        recorder.start()
        key_event_cb = recorder.record_key_event

        def _rec_log_cb(msg: str) -> None:
            recorder.set_note(msg)
            _base_log_cb(msg)

        active_log_cb = _rec_log_cb

    ports = LiveTradeLoopPorts(
        route,
        stop_event=effective_stop,
        log_cb=active_log_cb,
        run_dir=run_dir,
        key_event_cb=key_event_cb,
    )
    video_info = None
    had_autopilot_error = False
    autopilot_error_reason = ""
    try:
        engine = TradeLoopEngine(route, store, ports)
        res = engine.run()
        out = {"ok": res.status == "COMPLETED", "result": asdict(res)}
        if res.status not in ("COMPLETED", "STOPPED"):
            had_autopilot_error = True
            autopilot_error_reason = f"{res.status}: {res.reason}"
    except Exception as exc:
        had_autopilot_error = True
        autopilot_error_reason = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        watcher_done.set()
        watcher_thread.join(timeout=1.0)
        ports.close()
        if recorder is not None:
            video_info = recorder.stop(
                preserve_on_error=had_autopilot_error,
                error_reason=autopilot_error_reason,
            )
        try:
            if ACTIVE_RUN_FILE.is_file():
                cur_act = json.loads(ACTIVE_RUN_FILE.read_text(encoding="utf-8"))
                if cur_act.get("pid") == os.getpid():
                    ACTIVE_RUN_FILE.unlink()
        except Exception:
            pass
        try:
            stop_signal_path.unlink()
        except FileNotFoundError:
            pass
    if video_info is not None:
        out["video"] = video_info
    return out


# ---------------------------------------------------------------------------
# Standalone Tkinter UI
# ---------------------------------------------------------------------------


def _init_dpi_awareness_before_tk() -> None:
    """Set Per-Monitor DPI awareness BEFORE Tk creates any window.

    Prevents Windows from hiding or shifting the launcher window off a secondary
    monitor when game_hud_diagnostic / pyautogui later initialize DPI APIs.
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def build_gui(root, initial_route: Path | None = None, *, prefs_path: Path | None = None):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root.title("EDAPGui — Two-System Autonomous Trade Loop")

    ui_prefs_path = prefs_path or DEFAULT_UI_PREFS_PATH
    ui_prefs = _load_ui_prefs(ui_prefs_path)

    route_var = tk.StringVar(value=str(initial_route or _ensure_route_file(DEFAULT_ROUTE_PATH)))
    status_var = tk.StringVar(value="IDLE (Read-Only)")
    metrics_var = tk.StringVar(value="Cycles: 0 | Legs: 0 | Trades: 0 | Jumps: 0 | Profit: 0 Cr | Tons: 0")
    record_video_var = tk.BooleanVar(value=bool(ui_prefs.get("record_video", False)))

    def save_record_video_pref():
        _save_ui_prefs({"record_video": bool(record_video_var.get())}, ui_prefs_path)

    stop_event = threading.Event()
    worker_lock = threading.Lock()
    state = {"busy": False, "last_run_dir": None, "last_video_path": None}

    top = ttk.Frame(root, padding=10)
    top.pack(fill=tk.X)
    ttk.Label(top, text="Route Config (JSON):").pack(side=tk.LEFT)
    ttk.Entry(top, textvariable=route_var, width=44).pack(side=tk.LEFT, padx=6, fill=tk.X, expand=True)

    def browse_route():
        p = filedialog.askopenfilename(
            title="Select Trade Loop Route JSON",
            initialdir=str(ROOT / "configs"),
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if p:
            route_var.set(p)

    def open_visual_editor():
        from trade_loop_editor import open_editor_modal
        p = Path(route_var.get())
        _ensure_route_file(p)

        def on_saved(new_path: Path):
            route_var.set(str(new_path))
            append_log(f"Scenario selected from editor: {new_path}")

        open_editor_modal(root, initial_path=p, on_saved=on_saved)

    def open_route_editor():
        p = Path(route_var.get())
        _ensure_route_file(p)
        try:
            os.startfile(str(p))
        except Exception as exc:
            messagebox.showerror("Open Error", str(exc))

    ttk.Button(top, text="Редактор сценариев", command=open_visual_editor).pack(side=tk.LEFT, padx=3)
    ttk.Button(top, text="Browse...", command=browse_route).pack(side=tk.LEFT, padx=2)
    ttk.Button(top, text="Raw JSON", command=open_route_editor).pack(side=tk.LEFT, padx=2)

    bar = ttk.Frame(root, padding=(10, 4))
    bar.pack(fill=tk.X)
    ttk.Label(bar, text="Status:").pack(side=tk.LEFT)
    ttk.Label(bar, textvariable=status_var, font=("Segoe UI", 10, "bold")).pack(side=tk.LEFT, padx=(4, 16))
    ttk.Label(bar, textvariable=metrics_var).pack(side=tk.LEFT)

    topmost_var = tk.BooleanVar(value=False)

    def toggle_topmost():
        try:
            root.attributes("-topmost", bool(topmost_var.get()))
        except Exception:
            pass

    def on_restart():
        if state["busy"]:
            messagebox.showwarning(
                "Busy",
                "Сначала остановите текущую операцию (STOP / End), затем нажмите «Перезапустить».",
            )
            return
        save_record_video_pref()
        try:
            rp = Path(route_var.get()) if route_var.get().strip() else None
            launch_gui_process(route_path=rp)
        except Exception as exc:
            messagebox.showerror("Restart Error", str(exc))
            return
        root.destroy()

    restart_btn = ttk.Button(bar, text="Перезапустить", command=on_restart)
    restart_btn.pack(side=tk.RIGHT, padx=(8, 0))
    ttk.Checkbutton(bar, text="Поверх окон", variable=topmost_var, command=toggle_topmost).pack(side=tk.RIGHT)

    btns1 = ttk.LabelFrame(root, text="1. Preparation & Verification (Read-Only / Offline)", padding=8)
    btns1.pack(fill=tk.X, padx=10, pady=4)

    btns2 = ttk.LabelFrame(root, text="2. Live Autonomous Execution (Emergency Stop: End)", padding=8)
    btns2.pack(fill=tk.X, padx=10, pady=4)

    log_frame = ttk.LabelFrame(root, text="Execution & Audit Log", padding=6)
    log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(4, 10))
    log_text = tk.Text(log_frame, wrap=tk.WORD, state=tk.DISABLED, font=("Consolas", 9), height=16)
    scroll = ttk.Scrollbar(log_frame, command=log_text.yview)
    log_text.configure(yscrollcommand=scroll.set)
    log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    scroll.pack(side=tk.RIGHT, fill=tk.Y)

    def append_log(msg: str) -> None:
        def _do():
            ts = datetime.now().strftime("%H:%M:%S")
            log_text.configure(state=tk.NORMAL)
            log_text.insert(tk.END, f"[{ts}] {msg}\n")
            log_text.see(tk.END)
            log_text.configure(state=tk.DISABLED)
        root.after(0, _do)

    def update_status(s: str, res: dict | None = None) -> None:
        def _do():
            status_var.set(s)
            if res:
                r = res.get("result", res)
                if "cycles_completed" in r:
                    metrics_var.set(
                        f"Cycles: {r['cycles_completed']} | Legs: {r['legs_completed']} | "
                        f"Trades: {r['trades_committed']} | Jumps: {r['jumps_completed']} | "
                        f"Profit: {r['gross_trade_profit']:,} Cr | Tons: {r['tons_delivered']}"
                    )
        root.after(0, _do)

    def bring_to_front() -> None:
        """Pop the launcher window cleanly above Elite Dangerous on error/stop without pinning -topmost."""
        def _do():
            try:
                if root.state() == "withdrawn":
                    return
                if root.state() == "iconic":
                    root.deiconify()
                root.lift()
                root.attributes("-topmost", True)
                try:
                    root.focus_force()
                except Exception:
                    pass
                if not bool(topmost_var.get()):
                    root.after(250, lambda: root.attributes("-topmost", False))
            except Exception:
                pass
        root.after(0, _do)

    def run_bg(label: str, fn):
        if not worker_lock.acquire(blocking=False):
            messagebox.showwarning("Busy", "Another operation is currently running.")
            return
        state["busy"] = True
        stop_event.clear()
        update_status(f"RUNNING: {label}")
        append_log(f"--- {label} ---")

        def _worker():
            try:
                out = fn()
                append_log(json.dumps(out, indent=2, ensure_ascii=False))
                if isinstance(out, dict):
                    res = out.get("result")
                    if isinstance(res, dict) and res.get("checkpoint_path"):
                        state["last_run_dir"] = str(Path(res["checkpoint_path"]).parent)
                    vid = out.get("video")
                    if isinstance(vid, dict) and vid.get("path"):
                        state["last_video_path"] = str(vid["path"])
                    st_label = res.get("status") if isinstance(res, dict) else ("OK" if out.get("ok") else "FAILED")
                    update_status(f"{label}: {st_label}", out)
                    if st_label in ("STOPPED", "BLOCKED", "UNCERTAIN_NEEDS_REVIEW", "FAILED", "ERROR") or not out.get("ok"):
                        bring_to_front()
            except Exception as exc:
                append_log(f"ERROR: {type(exc).__name__}: {exc}")
                update_status(f"{label}: ERROR")
                bring_to_front()
            finally:
                state["busy"] = False
                worker_lock.release()

        threading.Thread(target=_worker, daemon=True).start()

    def on_preflight():
        run_bg("Preflight (Read-Only)", lambda: cmd_preflight(Path(route_var.get())))

    def on_inspect_station():
        run_bg("Current Ship & Station (Read-Only)", lambda: cmd_inspect_current())

    def on_calibrate_live():
        run_bg("Calibrate Ship HUD (Read-Only)", lambda: cmd_calibrate_hud(save=True, wait_focus_s=15.0, log_cb=append_log))

    def on_calibrate_png():
        png = filedialog.askopenfilename(title="Select Docked Quick-Menu PNG", filetypes=[("PNG", "*.png")])
        if png:
            run_bg("Calibrate HUD from PNG", lambda: cmd_calibrate_hud(image_path=Path(png), save=True))

    def on_simulate():
        run_bg("Offline Route Simulation", lambda: cmd_simulate(Path(route_var.get()), log_cb=append_log))

    def on_discover_routes():
        run_bg("Spansh Route Discovery", lambda: cmd_discover_routes(Path(route_var.get())))

    def on_reconcile():
        d = state.get("last_run_dir")
        if not d:
            d = filedialog.askdirectory(title="Select Run Checkpoint Folder", initialdir=str(RUNS_DIR))
        if d:
            run_bg("Reconcile Checkpoint", lambda: cmd_reconcile(Path(d)))

    def on_start_live(override_cycles: int | None):
        p = Path(route_var.get())
        try:
            info = cmd_validate(p)
        except Exception as exc:
            messagebox.showerror("Invalid Route Config", str(exc))
            return
        cyc = override_cycles if override_cycles is not None else info["cycles"]
        rec_enabled = bool(record_video_var.get())
        save_record_video_pref()
        ok = messagebox.askyesno(
            "Confirm Live Autonomous Run",
            f"Start LIVE two-system trade loop?\n\n"
            f"Route: {info['route_name']}\n"
            f"Outbound: {info['outbound']}\n"
            f"Return: {info['return_leg']}\n"
            f"Cycles: {cyc}\n"
            f"Ship mode: {info['ship']['ship_type']} (cargo: {info['ship']['cargo_capacity']})\n"
            f"Video recording: {'ON (MP4, 4 FPS, 15m segments, 20 GB cap)' if rec_enabled else 'OFF'}\n\n"
            f"Make sure Elite Dangerous is foreground.\n"
            f"Press 'End' or click STOP at any time for emergency halt.",
        )
        if not ok:
            return
        run_bg(
            f"LIVE Trade Loop ({cyc} cycle)",
            lambda: cmd_run_live(
                p,
                cycles=cyc,
                stop_event=stop_event,
                wait_focus_s=15.0,
                record_video=rec_enabled,
                log_cb=append_log,
            ),
        )

    def on_stop():
        stop_event.set()
        append_log("!!! STOP REQUESTED BY USER !!!")
        update_status("STOPPING...")

    def on_open_last_video():
        vp = state.get("last_video_path")
        if vp and Path(vp).is_file():
            os.startfile(vp)
            return
        d = state.get("last_run_dir")
        if d and Path(d).is_dir():
            os.startfile(d)
            return
        if RUNS_DIR.is_dir():
            os.startfile(str(RUNS_DIR))

    ttk.Button(btns1, text="Inspect Current Ship/Station", command=on_inspect_station).pack(side=tk.LEFT, padx=3)
    ttk.Button(btns1, text="Preflight Check", command=on_preflight).pack(side=tk.LEFT, padx=3)
    ttk.Button(btns1, text="Calibrate HUD (Live)", command=on_calibrate_live).pack(side=tk.LEFT, padx=3)
    ttk.Button(btns1, text="Calibrate HUD (PNG)", command=on_calibrate_png).pack(side=tk.LEFT, padx=3)
    ttk.Button(btns1, text="Simulate Route (Offline)", command=on_simulate).pack(side=tk.LEFT, padx=3)
    ttk.Button(btns1, text="Найти маршруты (Spansh)", command=on_discover_routes).pack(side=tk.LEFT, padx=3)

    btns2_row1 = ttk.Frame(btns2)
    btns2_row1.pack(fill=tk.X)
    ttk.Button(btns2_row1, text="Run 1 Cycle (Supervised)", command=lambda: on_start_live(1)).pack(side=tk.LEFT, padx=4)
    ttk.Button(btns2_row1, text="Run Configured Cycles (Live)", command=lambda: on_start_live(None)).pack(side=tk.LEFT, padx=4)
    ttk.Button(btns2_row1, text="STOP (End)", command=on_stop).pack(side=tk.LEFT, padx=10)
    ttk.Button(btns2_row1, text="Reconcile Checkpoint", command=on_reconcile).pack(side=tk.RIGHT, padx=4)
    ttk.Button(btns2_row1, text="Открыть видео / папку", command=on_open_last_video).pack(side=tk.RIGHT, padx=4)

    btns2_row2 = ttk.Frame(btns2)
    btns2_row2.pack(fill=tk.X, pady=(6, 0))
    ttk.Checkbutton(
        btns2_row2,
        text="Записывать видео игры (MP4, 4 FPS, фрагменты по 15 мин, лимит 20 ГБ, стоп < 10 ГБ)",
        variable=record_video_var,
        command=save_record_video_pref,
    ).pack(side=tk.LEFT, padx=4)

    append_log("Ready. Recommended order: Inspect Current Ship/Station -> Edit JSON -> Simulate Route -> Calibrate HUD -> Preflight Check -> Run 1 Cycle.")

    # Auto-size window so every button, status label, checkbox, and log pane fits cleanly at any Windows DPI
    # (include extra horizontal margin for long live status/profit strings).
    root.update_idletasks()
    sw = max(800, int(root.winfo_screenwidth() or 1920))
    sh = max(600, int(root.winfo_screenheight() or 1080))
    req_w = int(root.winfo_reqwidth()) + 96
    req_h = int(root.winfo_reqheight()) + 32
    win_w = min(int(sw * 0.92), max(req_w, 1180))
    win_h = min(int(sh * 0.88), max(req_h, 760))
    root.geometry(f"{win_w}x{win_h}")
    root.minsize(min(win_w, max(int(root.winfo_reqwidth()) + 36, 980)), min(win_h, max(req_h, 620)))

    return {
        "route_var": route_var,
        "status_var": status_var,
        "metrics_var": metrics_var,
        "record_video_var": record_video_var,
        "save_record_video_pref": save_record_video_pref,
        "restart_btn": restart_btn,
        "on_restart": on_restart,
        "bring_to_front": bring_to_front,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EDAPGui Two-System Autonomous Trade Loop")
    parser.add_argument("--gui-route", default=None, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="cmd")

    p_val = sub.add_parser("validate", help="Validate route JSON strictly")
    p_val.add_argument("--route", default=str(DEFAULT_ROUTE_PATH))

    p_ed = sub.add_parser("editor", help="Open the visual Scenario Editor window")
    p_ed.add_argument("--route", default=str(DEFAULT_ROUTE_PATH))

    p_sim = sub.add_parser("simulate", help="Run offline multi-cycle simulation on route JSON")
    p_sim.add_argument("--route", default=str(DEFAULT_ROUTE_PATH))
    p_sim.add_argument("--cycles", type=int, default=None)
    p_sim.add_argument("--hops", type=int, default=2)
    p_sim.add_argument("--ship", default=None)

    sub.add_parser("inspect-current", help="Read-only inspection of current docked ship/station in live journal")

    p_pre = sub.add_parser("preflight", help="Read-only live preflight check against route JSON")
    p_pre.add_argument("--route", default=str(DEFAULT_ROUTE_PATH))

    p_disc = sub.add_parser("discover-routes", help="Read-only Spansh autonomous trade loop discovery")
    p_disc.add_argument("--route", default=str(DEFAULT_ROUTE_PATH))
    p_disc.add_argument("--radius", type=float, default=None)

    p_cal = sub.add_parser("calibrate-hud", help="Read-only universal ship HUD calibrator")
    p_cal.add_argument("--ship", default=None)
    p_cal.add_argument("--image", default=None)
    p_cal.add_argument("--station", default=None)
    p_cal.add_argument("--no-save", action="store_true")

    p_rec = sub.add_parser("reconcile", help="Read-only journal reconciliation of a checkpoint directory")
    p_rec.add_argument("--checkpoint", required=True)

    p_cli = sub.add_parser("cli", help="Open standalone interactive CLI menu (zero GUI)")
    p_cli.add_argument("--route", default=str(DEFAULT_ROUTE_PATH))

    p_run = sub.add_parser("run", help="Run live autonomous two-system trade loop")
    p_run.add_argument("--route", default=str(DEFAULT_ROUTE_PATH))
    p_run.add_argument("--cycles", type=int, default=None)
    p_run.add_argument("--resume", default=None)
    p_run.add_argument("--record-video", action="store_true", help="Record game window in 15-min MP4 segments (20 GB cap, stop < 10 GB free)")
    p_run.add_argument("--confirm-live", action="store_true", required=True, help="Explicitly authorize live game input")

    args = parser.parse_args(argv)
    if args.cmd is None:
        _init_dpi_awareness_before_tk()
        import tkinter as tk
        root = tk.Tk()
        init_route = Path(args.gui_route) if args.gui_route else None
        build_gui(root, initial_route=init_route)
        root.mainloop()
        return 0

    if args.cmd == "editor":
        from trade_loop_editor import main as editor_main
        return editor_main(["--route", str(_ensure_route_file(Path(args.route)))])

    if args.cmd == "cli":
        from edap_cli import main as cli_main
        return cli_main(["--route", str(_ensure_route_file(Path(args.route))), "menu"])

    try:
        if args.cmd == "validate":
            out = cmd_validate(Path(args.route))
        elif args.cmd == "simulate":
            out = cmd_simulate(Path(args.route), cycles=args.cycles, hops=args.hops, ship=args.ship, log_cb=lambda m: print(m, file=sys.stderr))
        elif args.cmd == "inspect-current":
            out = cmd_inspect_current()
        elif args.cmd == "preflight":
            out = cmd_preflight(Path(args.route))
        elif args.cmd == "discover-routes":
            out = cmd_discover_routes(Path(args.route), radius_ly=args.radius)
        elif args.cmd == "calibrate-hud":
            out = cmd_calibrate_hud(
                args.ship,
                image_path=Path(args.image) if args.image else None,
                expected_station=args.station,
                save=not args.no_save,
            )
        elif args.cmd == "reconcile":
            out = cmd_reconcile(Path(args.checkpoint))
        elif args.cmd == "run":
            out = cmd_run_live(
                Path(args.route),
                cycles=args.cycles,
                resume_dir=Path(args.resume) if args.resume else None,
                record_video=bool(args.record_video),
                log_cb=lambda m: print(m, file=sys.stderr),
            )
        else:
            return 2
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if out.get("ok") else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
