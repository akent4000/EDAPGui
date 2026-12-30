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
RUNS_DIR = ROOT / "runs" / "trade-loop"


def launch_gui_process() -> subprocess.Popen:
    """Launch this standalone GUI window in a separate process (used by EDAPGui button)."""
    py = ROOT / "venv" / "Scripts" / "python.exe"
    exe = str(py) if py.is_file() else sys.executable
    return subprocess.Popen([exe, "-B", str(Path(__file__).resolve())], cwd=str(ROOT))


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
    log_cb=None,
) -> dict:
    from trade_loop_config import load_route_file
    from trade_loop_engine import TradeLoopEngine
    from trade_loop_live_adapter import LiveTradeLoopPorts
    from trade_loop_store import CheckpointStore

    if wait_focus_s > 0 and not _wait_for_game_foreground(wait_focus_s, stop_event=stop_event, log_cb=log_cb):
        return {"ok": False, "error": "game_window_not_focused_within_wait"}

    route = load_route_file(route_path)
    if cycles is not None:
        route = replace(route, limits=replace(route.limits, cycles=cycles))
    run_dir = resume_dir or _make_run_dir("live")
    store = CheckpointStore(run_dir, route_digest=route.digest)
    ports = LiveTradeLoopPorts(route, stop_event=stop_event, log_cb=log_cb, run_dir=run_dir)
    try:
        engine = TradeLoopEngine(route, store, ports)
        res = engine.run()
        return {"ok": res.status == "COMPLETED", "result": asdict(res)}
    finally:
        ports.close()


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


def build_gui(root, initial_route: Path | None = None):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root.title("EDAPGui — Two-System Autonomous Trade Loop")
    root.geometry("860x660")
    root.minsize(780, 580)

    route_var = tk.StringVar(value=str(initial_route or _ensure_route_file(DEFAULT_ROUTE_PATH)))
    status_var = tk.StringVar(value="IDLE (Read-Only)")
    metrics_var = tk.StringVar(value="Cycles: 0 | Legs: 0 | Trades: 0 | Jumps: 0 | Profit: 0 Cr | Tons: 0")

    stop_event = threading.Event()
    worker_lock = threading.Lock()
    state = {"busy": False, "last_run_dir": None}

    top = ttk.Frame(root, padding=10)
    top.pack(fill=tk.X)
    ttk.Label(top, text="Route Config (JSON):").pack(side=tk.LEFT)
    ttk.Entry(top, textvariable=route_var, width=68).pack(side=tk.LEFT, padx=6, fill=tk.X, expand=True)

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

    ttk.Checkbutton(bar, text="Поверх окон", variable=topmost_var, command=toggle_topmost).pack(side=tk.RIGHT)

    btns1 = ttk.LabelFrame(root, text="1. Preparation & Verification (Read-Only / Offline)", padding=8)
    btns1.pack(fill=tk.X, padx=10, pady=4)

    btns2 = ttk.LabelFrame(root, text="2. Live Autonomous Execution (Emergency Stop: End)", padding=8)
    btns2.pack(fill=tk.X, padx=10, pady=4)

    log_frame = ttk.LabelFrame(root, text="Execution & Audit Log", padding=6)
    log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(4, 10))
    log_text = tk.Text(log_frame, wrap=tk.WORD, state=tk.DISABLED, font=("Consolas", 9))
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
                    st_label = res.get("status") if isinstance(res, dict) else ("OK" if out.get("ok") else "FAILED")
                    update_status(f"{label}: {st_label}", out)
            except Exception as exc:
                append_log(f"ERROR: {type(exc).__name__}: {exc}")
                update_status(f"{label}: ERROR")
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
        ok = messagebox.askyesno(
            "Confirm Live Autonomous Run",
            f"Start LIVE two-system trade loop?\n\n"
            f"Route: {info['route_name']}\n"
            f"Outbound: {info['outbound']}\n"
            f"Return: {info['return_leg']}\n"
            f"Cycles: {cyc}\n"
            f"Ship mode: {info['ship']['ship_type']} (cargo: {info['ship']['cargo_capacity']})\n\n"
            f"Make sure Elite Dangerous is docked at Origin Station and foreground.\n"
            f"Press 'End' or click STOP at any time for emergency halt.",
        )
        if not ok:
            return
        run_bg(
            f"LIVE Trade Loop ({cyc} cycle)",
            lambda: cmd_run_live(p, cycles=cyc, stop_event=stop_event, wait_focus_s=15.0, log_cb=append_log),
        )

    def on_stop():
        stop_event.set()
        append_log("!!! STOP REQUESTED BY USER !!!")
        update_status("STOPPING...")

    ttk.Button(btns1, text="Inspect Current Ship/Station", command=on_inspect_station).pack(side=tk.LEFT, padx=3)
    ttk.Button(btns1, text="Preflight Check", command=on_preflight).pack(side=tk.LEFT, padx=3)
    ttk.Button(btns1, text="Calibrate HUD (Live)", command=on_calibrate_live).pack(side=tk.LEFT, padx=3)
    ttk.Button(btns1, text="Calibrate HUD (PNG)", command=on_calibrate_png).pack(side=tk.LEFT, padx=3)
    ttk.Button(btns1, text="Simulate Route (Offline)", command=on_simulate).pack(side=tk.LEFT, padx=3)

    ttk.Button(btns2, text="Run 1 Cycle (Supervised)", command=lambda: on_start_live(1)).pack(side=tk.LEFT, padx=4)
    ttk.Button(btns2, text="Run Configured Cycles (Live)", command=lambda: on_start_live(None)).pack(side=tk.LEFT, padx=4)
    ttk.Button(btns2, text="STOP (End)", command=on_stop).pack(side=tk.LEFT, padx=10)
    ttk.Button(btns2, text="Reconcile Checkpoint", command=on_reconcile).pack(side=tk.RIGHT, padx=4)

    append_log("Ready. Recommended order: Inspect Current Ship/Station -> Edit JSON -> Simulate Route -> Calibrate HUD -> Preflight Check -> Run 1 Cycle.")
    return {"route_var": route_var, "status_var": status_var, "metrics_var": metrics_var}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EDAPGui Two-System Autonomous Trade Loop")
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

    p_cal = sub.add_parser("calibrate-hud", help="Read-only universal ship HUD calibrator")
    p_cal.add_argument("--ship", default=None)
    p_cal.add_argument("--image", default=None)
    p_cal.add_argument("--station", default=None)
    p_cal.add_argument("--no-save", action="store_true")

    p_rec = sub.add_parser("reconcile", help="Read-only journal reconciliation of a checkpoint directory")
    p_rec.add_argument("--checkpoint", required=True)

    p_run = sub.add_parser("run", help="Run live autonomous two-system trade loop")
    p_run.add_argument("--route", default=str(DEFAULT_ROUTE_PATH))
    p_run.add_argument("--cycles", type=int, default=None)
    p_run.add_argument("--resume", default=None)
    p_run.add_argument("--confirm-live", action="store_true", required=True, help="Explicitly authorize live game input")

    args = parser.parse_args(argv)
    if args.cmd is None:
        _init_dpi_awareness_before_tk()
        import tkinter as tk
        root = tk.Tk()
        build_gui(root)
        root.mainloop()
        return 0

    if args.cmd == "editor":
        from trade_loop_editor import main as editor_main
        return editor_main(["--route", str(_ensure_route_file(Path(args.route)))])

    try:
        if args.cmd == "validate":
            out = cmd_validate(Path(args.route))
        elif args.cmd == "simulate":
            out = cmd_simulate(Path(args.route), cycles=args.cycles, hops=args.hops, ship=args.ship, log_cb=lambda m: print(m, file=sys.stderr))
        elif args.cmd == "inspect-current":
            out = cmd_inspect_current()
        elif args.cmd == "preflight":
            out = cmd_preflight(Path(args.route))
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
