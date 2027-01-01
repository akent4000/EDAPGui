"""Visual Scenario Editor for EDAPGui Two-System Autonomous Trade Loop.

Provides a user-friendly Russian Tkinter editor for configs/scenarios/*.json
(and any trade_loop_route JSON) with:
- Scenario library list (New / Duplicate / Delete / Save / Save As)
- Automatic A <-> B mirroring and one-click Swap A <-> B
- Read-only auto-fill from current live game station, recent journal Docked
  history, and current Market.json commodities/prices (ZERO game input)
- Built-in popular commodity Russian <-> canonical journal dictionary
- Universal ship selector ('auto' or specific ship) with live RPY/HUD preview
- Real-time profit & capital calculator + strict schema validation
- Built-in offline route simulation check directly from the editor
"""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import re
import threading
import time
from typing import Callable

from EDAP_data import ship_rpy_sc_50
import ship_hud_runtime as shr
from trade_loop_config import (
    ConfigError,
    SCHEMA_VERSION,
    example_route_dict,
    load_route_file,
    parse_route_json,
    route_to_dict,
)
from trade_loop_live_adapter import DEFAULT_JOURNAL_DIR, _read_stable_json, read_live_game_snapshot

ROOT = Path(__file__).resolve().parent
SCENARIOS_DIR = ROOT / "configs" / "scenarios"
DEFAULT_ROUTE_PATH = ROOT / "configs" / "trade_loop_route.json"

# Canonical Elite Dangerous commodity symbol -> Russian UI display name
COMMODITY_CATALOG: tuple[tuple[str, str], ...] = (
    ("cobalt", "Кобальт"),
    ("agronomictreatment", "Средство очистки почвы"),
    ("gold", "Золото"),
    ("silver", "Серебро"),
    ("palladium", "Палладий"),
    ("platinum", "Платина"),
    ("beryllium", "Бериллий"),
    ("titanium", "Титан"),
    ("aluminium", "Алюминий"),
    ("steel", "Сталь"),
    ("bertrandite", "Бертрандит"),
    ("indite", "Индит"),
    ("gallite", "Галлит"),
    ("polymers", "Полимеры"),
    ("semiconductors", "Полупроводники"),
    ("superconductors", "Сверхпроводники"),
    ("basicmedicines", "Базовые медикаменты"),
    ("performanceenhancers", "Стимуляторы"),
    ("progenitorcells", "Клетки-прародители"),
    ("combatstabilisers", "Боевые стабилизаторы"),
    ("imperialslaves", "Имперские рабы"),
    ("water", "Вода"),
    ("waterpurifiers", "Очистители воды"),
    ("biowaste", "Биоотходы"),
    ("rutile", "Рутил"),
    ("bauxite", "Бокситы"),
    ("coltan", "Колтан"),
    ("gallium", "Галлий"),
    ("indium", "Индий"),
    ("lithium", "Литий"),
    ("tantalum", "Тантал"),
    ("uranium", "Уран"),
    ("cmmcomposite", "КММ-композит"),
    ("insulatingmembrane", "Изолирующая мембрана"),
    ("liquidoxygen", "Жидкий кислород"),
    ("ceramiccomposites", "Керамические композиты"),
    ("powergenerators", "Генераторы энергии"),
)

CANON_TO_RU = dict(COMMODITY_CATALOG)
RU_TO_CANON = {ru.casefold(): canon for canon, ru in COMMODITY_CATALOG}


def sanitize_filename(name: str) -> str:
    slug = re.sub(r"[^\w\-]+", "_", (name or "scenario").strip(), flags=re.UNICODE).strip("_")
    return (slug[:64] or "scenario") + ".json"


def list_scenario_files(scenarios_dir: Path = SCENARIOS_DIR, default_route: Path = DEFAULT_ROUTE_PATH) -> list[Path]:
    files: list[Path] = []
    if default_route.is_file():
        files.append(default_route)
    if scenarios_dir.is_dir():
        for p in sorted(scenarios_dir.glob("*.json")):
            if p.resolve() not in {f.resolve() for f in files}:
                files.append(p)
    return files


def scan_recent_journal_stations(journal_dir: Path = DEFAULT_JOURNAL_DIR, *, max_files: int = 8, max_stations: int = 30) -> list[dict]:
    """Read-only scan of recent Elite Dangerous journal files for Docked stations."""
    jdir = Path(journal_dir)
    if not jdir.is_dir():
        return []
    logs = sorted(jdir.glob("Journal.*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:max_files]
    seen: dict[int, dict] = {}
    ordered: list[dict] = []
    for log_path in logs:
        try:
            lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for raw in reversed(lines):
            if '"Docked"' not in raw and '"Location"' not in raw:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if ev.get("event") not in ("Docked", "Location"):
                continue
            if ev.get("event") == "Location" and not ev.get("Docked"):
                continue
            mid = ev.get("MarketID")
            stn = ev.get("StationName")
            sys_name = ev.get("StarSystem")
            sys_addr = ev.get("SystemAddress")
            if not (isinstance(mid, int) and mid > 0 and stn and sys_name and isinstance(sys_addr, int) and sys_addr > 0):
                continue
            if mid in seen:
                continue
            entry = {
                "system": str(sys_name),
                "system_address": int(sys_addr),
                "station": str(stn),
                "market_id": int(mid),
                "body_id": None,
                "station_type": str(ev.get("StationType", "")),
                "timestamp": str(ev.get("timestamp", "")),
            }
            seen[mid] = entry
            ordered.append(entry)
            if len(ordered) >= max_stations:
                return ordered
    return ordered


def read_current_market_commodities(journal_dir: Path = DEFAULT_JOURNAL_DIR) -> dict:
    """Read-only loader of current station Market.json commodities and live prices."""
    mpath = Path(journal_dir) / "Market.json"
    if not mpath.is_file():
        return {"ok": False, "reason": f"Файл Market.json не найден: {mpath}", "items": []}
    try:
        data = _read_stable_json(mpath)
    except Exception as exc:
        return {"ok": False, "reason": str(exc), "items": []}
    items = []
    for it in data.get("Items") or []:
        if not isinstance(it, dict):
            continue
        raw_name = str(it.get("Name", "")).strip("$").replace("_name;", "").casefold()
        if not raw_name:
            continue
        loc = str(it.get("Name_Localised") or CANON_TO_RU.get(raw_name, raw_name))
        items.append({
            "commodity": raw_name,
            "display_name": loc,
            "buy_price": int(it.get("BuyPrice", 0)),
            "sell_price": int(it.get("SellPrice", 0)),
            "stock": int(it.get("Stock", 0)),
            "demand": int(it.get("Demand", 0)),
        })
    items.sort(key=lambda x: x["display_name"].casefold())
    return {
        "ok": True,
        "station": str(data.get("StationName", "")),
        "system": str(data.get("StarSystem", "")),
        "market_id": int(data.get("MarketID", 0)),
        "items": items,
    }


def compute_profit_preview(cfg: dict, *, fallback_capacity: int = 1200) -> dict:
    """Pure profit & capital projection for the editor status bar."""
    try:
        route = parse_route_json(json.dumps(cfg, ensure_ascii=False))
    except ConfigError as exc:
        return {"valid": False, "error": str(exc)}

    cap = route.ship.cargo_capacity or fallback_capacity
    out_qty = cap if route.outbound.order.amount is None else min(route.outbound.order.amount, cap)
    ret_qty = cap if route.return_leg.order.amount is None else min(route.return_leg.order.amount, cap)
    out_margin = route.outbound.order.min_sell_price - route.outbound.order.max_buy_price
    ret_margin = route.return_leg.order.min_sell_price - route.return_leg.order.max_buy_price
    per_cycle = out_qty * out_margin + ret_qty * ret_margin
    total_profit = per_cycle * route.limits.cycles
    max_buy_capital = max(
        out_qty * route.outbound.order.max_buy_price,
        ret_qty * route.return_leg.order.max_buy_price,
    )
    min_required_balance = max_buy_capital + route.limits.credit_reserve
    return {
        "valid": True,
        "digest": route.digest,
        "capacity_used": cap,
        "capacity_is_auto": route.ship.cargo_capacity is None,
        "out_margin_per_t": out_margin,
        "ret_margin_per_t": ret_margin,
        "per_cycle_profit": per_cycle,
        "total_profit": total_profit,
        "cycles": route.limits.cycles,
        "max_buy_capital": max_buy_capital,
        "min_required_balance": min_required_balance,
    }


def _parse_int_or_none(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s or s.casefold() in ("none", "null", "auto"):
        return None
    return int(s.replace(" ", "").replace("_", ""))


def _parse_int_req(raw: str, field_label: str) -> int:
    s = (raw or "").strip().replace(" ", "").replace("_", "")
    if not s:
        raise ConfigError(f"Поле «{field_label}» не может быть пустым")
    try:
        return int(s)
    except ValueError as exc:
        raise ConfigError(f"Поле «{field_label}» должно быть целым числом") from exc


def _parse_float_req(raw: str, field_label: str) -> float:
    s = (raw or "").strip().replace(",", ".")
    if not s:
        raise ConfigError(f"Поле «{field_label}» не может быть пустым")
    try:
        return float(s)
    except ValueError as exc:
        raise ConfigError(f"Поле «{field_label}» должно быть числом") from exc


class ScenarioEditorApp:
    """Full-featured Tkinter Scenario Editor window (standalone or child Toplevel)."""

    def __init__(
        self,
        master,
        *,
        initial_path: Path | None = None,
        scenarios_dir: Path = SCENARIOS_DIR,
        journal_dir: Path = DEFAULT_JOURNAL_DIR,
        on_saved: Callable[[Path], None] | None = None,
    ):
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk

        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.master = master
        self.scenarios_dir = Path(scenarios_dir)
        self.scenarios_dir.mkdir(parents=True, exist_ok=True)
        self.journal_dir = Path(journal_dir)
        self.on_saved = on_saved
        self.current_path: Path = Path(initial_path) if initial_path else DEFAULT_ROUTE_PATH
        self._scenario_files: list[Path] = []
        self._market_items_cache: list[dict] = []

        master.title("Редактор сценариев — EDAPGui (Две системы)")

        self._init_vars()
        self._build_ui()
        self._refresh_scenario_list()

        if self.current_path.is_file():
            self._load_from_path(self.current_path)
        else:
            self._load_dict(example_route_dict())
            self._update_validation()

        master.update_idletasks()
        sw = max(960, int(master.winfo_screenwidth() or 1920))
        sh = max(680, int(master.winfo_screenheight() or 1080))
        req_w = int(master.winfo_reqwidth()) + 32
        req_h = int(master.winfo_reqheight()) + 24
        win_w = min(int(sw * 0.94), max(req_w, 1180))
        win_h = min(int(sh * 0.90), max(req_h, 780))
        master.geometry(f"{win_w}x{win_h}")
        master.minsize(min(win_w, max(req_w, 980)), min(win_h, max(req_h, 660)))

    def _init_vars(self):
        tk = self.tk
        self.v_route_name = tk.StringVar()
        self.v_file_label = tk.StringVar(value=str(self.current_path))

        # Station A & Station B (mirrored automatically into outbound & return_leg)
        self.v_a_sys = tk.StringVar()
        self.v_a_addr = tk.StringVar()
        self.v_a_stn = tk.StringVar()
        self.v_a_mid = tk.StringVar()
        self.v_a_body = tk.StringVar()

        self.v_b_sys = tk.StringVar()
        self.v_b_addr = tk.StringVar()
        self.v_b_stn = tk.StringVar()
        self.v_b_mid = tk.StringVar()
        self.v_b_body = tk.StringVar()

        self.v_out_hops = tk.StringVar(value="2")
        self.v_ret_hops = tk.StringVar(value="2")

        # Outbound & Return commodities
        self.v_out_ru = tk.StringVar()
        self.v_out_canon = tk.StringVar()
        self.v_out_full = tk.BooleanVar(value=True)
        self.v_out_amt = tk.StringVar(value="1200")
        self.v_out_buy = tk.StringVar()
        self.v_out_sell = tk.StringVar()
        self.v_out_minp = tk.StringVar(value="500")

        self.v_ret_ru = tk.StringVar()
        self.v_ret_canon = tk.StringVar()
        self.v_ret_full = tk.BooleanVar(value=True)
        self.v_ret_amt = tk.StringVar(value="1200")
        self.v_ret_buy = tk.StringVar()
        self.v_ret_sell = tk.StringVar()
        self.v_ret_minp = tk.StringVar(value="300")

        # Dynamic multi-commodity trade
        self.v_dyn_enabled = tk.BooleanVar(value=False)
        self.v_dyn_min_cycle = tk.StringVar(value="2000000")
        self.v_dyn_max_items = tk.StringVar(value="6")
        self.v_dyn_cache_ttl = tk.StringVar(value="3600")
        self.v_dyn_allow_empty = tk.BooleanVar(value=True)

        # Autonomous Spansh route discovery & relocation
        self.v_auto_enabled = tk.BooleanVar(value=False)
        self.v_auto_radius = tk.StringVar(value="80.0")
        self.v_auto_max_ls = tk.StringVar(value="2500")
        self.v_auto_leg_ly = tk.StringVar(value="35.0")
        self.v_auto_horizon = tk.StringVar(value="3")
        self.v_auto_net_gain = tk.StringVar(value="10000000")
        self.v_auto_ratio = tk.StringVar(value="1.25")
        self.v_auto_max_hops = tk.StringVar(value="12")

        # Star Fuel Scoop
        self.v_scoop_enabled = tk.BooleanVar(value=True)
        self.v_scoop_below = tk.StringVar(value="75.0")
        self.v_scoop_target = tk.StringVar(value="98.0")
        self.v_scoop_max_s = tk.StringVar(value="75.0")

        # Ship
        self.v_ship_type = tk.StringVar(value="auto")
        self.v_cap_auto = tk.BooleanVar(value=True)
        self.v_cap_val = tk.StringVar(value="1200")
        self.v_min_fuel = tk.StringVar(value="8.0")
        self.v_req_adc = tk.BooleanVar(value=True)
        self.v_req_sca = tk.BooleanVar(value=True)
        self.v_ship_id = tk.StringVar()
        self.v_ship_ident = tk.StringVar()
        self.v_hud_prof = tk.StringVar()
        self.v_ship_info = tk.StringVar(value="RPY/HUD: —")

        # Limits
        self.v_cycles = tk.StringVar(value="1")
        self.v_max_runtime = tk.StringVar(value="14400")
        self.v_credit_reserve = tk.StringVar(value="20000000")
        self.v_service_budget = tk.StringVar(value="100000")
        self.v_dock_to = tk.StringVar(value="240")
        self.v_undock_to = tk.StringVar(value="240")
        self.v_jump_to = tk.StringVar(value="240")
        self.v_sc_to = tk.StringVar(value="1800")
        self.v_approach_steps = tk.StringVar(value="6")
        self.v_receipt_wait = tk.StringVar(value="20.0")
        self.v_status_age = tk.StringVar(value="3.0")

        # Safety
        self.v_hotkey = tk.StringVar(value="end")
        self.v_stop_takeover = tk.BooleanVar(value=True)
        self.v_stop_interdict = tk.BooleanVar(value=True)
        self.v_stop_hull = tk.BooleanVar(value=True)
        self.v_stop_heat = tk.BooleanVar(value=True)
        self.v_allow_occ = tk.BooleanVar(value=False)
        self.v_allow_planet_escape = tk.BooleanVar(value=False)
        self.v_req_hud = tk.BooleanVar(value=True)
        self.v_dry_run = tk.BooleanVar(value=False)

        # Status & summary
        self.v_valid_msg = tk.StringVar(value="Проверка…")
        self.v_profit_msg = tk.StringVar(value="Прибыль: —")

    def _build_ui(self):
        tk, ttk = self.tk, self.ttk

        main = ttk.Panedwindow(self.master, orient=tk.HORIZONTAL)
        main.pack(fill=tk.BOTH, expand=True, padx=8, pady=(8, 4))

        # --- Left sidebar: Scenario Library ---
        left = ttk.LabelFrame(main, text="Сценарии", padding=6)
        main.add(left, weight=1)

        self.lb_scenarios = tk.Listbox(left, width=28, exportselection=False)
        self.lb_scenarios.pack(fill=tk.BOTH, expand=True)
        self.lb_scenarios.bind("<<ListboxSelect>>", self._on_select_scenario)

        sb_btns = ttk.Frame(left, padding=(0, 6, 0, 0))
        sb_btns.pack(fill=tk.X)
        ttk.Button(sb_btns, text="Новый", command=self._new_scenario).grid(row=0, column=0, sticky="ew", padx=2, pady=2)
        ttk.Button(sb_btns, text="Дублировать", command=self._duplicate_scenario).grid(row=0, column=1, sticky="ew", padx=2, pady=2)
        ttk.Button(sb_btns, text="Открыть…", command=self._open_file_dialog).grid(row=1, column=0, sticky="ew", padx=2, pady=2)
        ttk.Button(sb_btns, text="Удалить", command=self._delete_scenario).grid(row=1, column=1, sticky="ew", padx=2, pady=2)
        sb_btns.columnconfigure(0, weight=1)
        sb_btns.columnconfigure(1, weight=1)

        # --- Right panel: Tabbed Editor ---
        right = ttk.Frame(main)
        main.add(right, weight=4)

        hdr = ttk.Frame(right)
        hdr.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(hdr, text="Название сценария:").pack(side=tk.LEFT)
        ttk.Entry(hdr, textvariable=self.v_route_name, width=44).pack(side=tk.LEFT, padx=6, fill=tk.X, expand=True)
        ttk.Label(hdr, textvariable=self.v_file_label, foreground="#666").pack(side=tk.RIGHT)

        nb = ttk.Notebook(right)
        nb.pack(fill=tk.BOTH, expand=True)
        self.notebook = nb

        tab_route = ttk.Frame(nb, padding=10)
        tab_trade = ttk.Frame(nb, padding=10)
        tab_ship = ttk.Frame(nb, padding=10)
        tab_safety = ttk.Frame(nb, padding=10)
        nb.add(tab_route, text="1. Маршрут (A ↔ B)")
        nb.add(tab_trade, text="2. Товары и цены")
        nb.add(tab_ship, text="3. Корабль (универс.)")
        nb.add(tab_safety, text="4. Лимиты и защита")

        self._build_tab_route(tab_route)
        self._build_tab_trade(tab_trade)
        self._build_tab_ship(tab_ship)
        self._build_tab_safety(tab_safety)

        # --- Bottom validation + action bar ---
        bottom = ttk.Frame(self.master, padding=(10, 4, 10, 10))
        bottom.pack(fill=tk.X)

        info_box = ttk.Frame(bottom)
        info_box.pack(fill=tk.X, pady=(0, 6))
        self.lbl_valid = ttk.Label(info_box, textvariable=self.v_valid_msg, font=("Segoe UI", 9, "bold"))
        self.lbl_valid.pack(side=tk.LEFT)
        ttk.Label(info_box, textvariable=self.v_profit_msg, font=("Segoe UI", 9)).pack(side=tk.RIGHT)

        act = ttk.Frame(bottom)
        act.pack(fill=tk.X)
        ttk.Button(act, text="Проверить сейчас", command=self._update_validation).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="Симулировать (офлайн)", command=self._run_simulation_popup).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="Сохранить как…", command=self._save_as).pack(side=tk.RIGHT, padx=3)
        ttk.Button(act, text="Сохранить", command=self._save_current).pack(side=tk.RIGHT, padx=3)
        ttk.Button(act, text="Сохранить и применить", command=self._save_and_apply).pack(side=tk.RIGHT, padx=6)

        # Revalidate whenever key numeric/text fields lose focus or toggle
        for var in (
            self.v_route_name, self.v_a_sys, self.v_a_addr, self.v_a_stn, self.v_a_mid,
            self.v_b_sys, self.v_b_addr, self.v_b_stn, self.v_b_mid,
            self.v_out_canon, self.v_out_ru, self.v_out_amt, self.v_out_buy, self.v_out_sell, self.v_out_minp,
            self.v_ret_canon, self.v_ret_ru, self.v_ret_amt, self.v_ret_buy, self.v_ret_sell, self.v_ret_minp,
            self.v_ship_type, self.v_cap_val, self.v_cycles, self.v_credit_reserve,
            self.v_out_full, self.v_ret_full, self.v_cap_auto,
        ):
            var.trace_add("write", lambda *_: self._schedule_validate())

    def _schedule_validate(self):
        if getattr(self, "_val_after", None):
            try:
                self.master.after_cancel(self._val_after)
            except Exception:
                pass
        self._val_after = self.master.after(200, self._update_validation)

    def _build_station_card(self, parent, title: str, which: str, v_sys, v_addr, v_stn, v_mid, v_body):
        tk, ttk = self.tk, self.ttk
        box = ttk.LabelFrame(parent, text=title, padding=8)
        rows = [
            ("Звёздная система:", v_sys),
            ("SystemAddress:", v_addr),
            ("Орбитальная станция:", v_stn),
            ("MarketID:", v_mid),
            ("BodyID (необязательно):", v_body),
        ]
        for i, (lbl, var) in enumerate(rows):
            ttk.Label(box, text=lbl).grid(row=i, column=0, sticky="w", pady=2, padx=(0, 6))
            ttk.Entry(box, textvariable=var, width=32).grid(row=i, column=1, sticky="ew", pady=2)
        bar = ttk.Frame(box, padding=(0, 6, 0, 0))
        bar.grid(row=len(rows), column=0, columnspan=2, sticky="ew")
        ttk.Button(bar, text="Из текущей игры", command=lambda w=which: self._fill_station_from_live(w)).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text="Из истории журнала…", command=lambda w=which: self._pick_station_from_history(w)).pack(side=tk.LEFT, padx=2)
        box.columnconfigure(1, weight=1)
        return box

    def _build_tab_route(self, parent):
        tk, ttk = self.tk, self.ttk
        grid = ttk.Frame(parent)
        grid.pack(fill=tk.BOTH, expand=True)

        card_a = self._build_station_card(
            grid, "Станция A (Старт и закрытие круга)", "A",
            self.v_a_sys, self.v_a_addr, self.v_a_stn, self.v_a_mid, self.v_a_body,
        )
        card_b = self._build_station_card(
            grid, "Станция B (Вторая система)", "B",
            self.v_b_sys, self.v_b_addr, self.v_b_stn, self.v_b_mid, self.v_b_body,
        )
        card_a.grid(row=0, column=0, sticky="nsew", padx=(0, 6), pady=4)
        card_b.grid(row=0, column=1, sticky="nsew", padx=(6, 0), pady=4)
        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)

        opts = ttk.LabelFrame(parent, text="Параметры перелёта между системами", padding=8)
        opts.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(opts, text="Макс. прыжков A → B (1–2):").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Spinbox(opts, from_=1, to=2, textvariable=self.v_out_hops, width=5).pack(side=tk.LEFT, padx=(0, 16))
        ttk.Label(opts, text="Макс. прыжков B → A (1–2):").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Spinbox(opts, from_=1, to=2, textvariable=self.v_ret_hops, width=5).pack(side=tk.LEFT, padx=(0, 16))
        ttk.Button(opts, text="Поменять A ↔ B местами", command=self._swap_stations).pack(side=tk.RIGHT)

        ttk.Label(
            parent,
            text="Подсказка: обратное плечо B → A формируется автоматически из Станции B и Станции A — несогласованность адресов исключена.",
            foreground="#555",
            padding=(0, 8, 0, 0),
        ).pack(anchor="w")

    def _build_commodity_card(self, parent, title: str, which: str, v_ru, v_canon, v_full, v_amt, v_buy, v_sell, v_minp):
        tk, ttk = self.tk, self.ttk
        box = ttk.LabelFrame(parent, text=title, padding=8)
        ru_names = [ru for _, ru in COMMODITY_CATALOG]

        ttk.Label(box, text="Товар (как в меню игры):").grid(row=0, column=0, sticky="w", pady=2)
        cb = ttk.Combobox(box, textvariable=v_ru, values=ru_names, width=30)
        cb.grid(row=0, column=1, sticky="ew", pady=2)

        def on_ru_change(*_):
            canon = RU_TO_CANON.get(v_ru.get().strip().casefold())
            if canon:
                v_canon.set(canon)

        cb.bind("<<ComboboxSelected>>", on_ru_change)

        ttk.Label(box, text="Канонический код (журнал):").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(box, textvariable=v_canon, width=30).grid(row=1, column=1, sticky="ew", pady=2)

        amt_row = ttk.Frame(box)
        amt_row.grid(row=2, column=0, columnspan=2, sticky="ew", pady=2)
        ttk.Checkbutton(amt_row, text="Полный трюм (full)", variable=v_full).pack(side=tk.LEFT)
        ttk.Label(amt_row, text="или фикс. тонн:").pack(side=tk.LEFT, padx=(10, 4))
        ttk.Entry(amt_row, textvariable=v_amt, width=8).pack(side=tk.LEFT)

        ttk.Label(box, text="Макс. цена покупки (Cr/т):").grid(row=3, column=0, sticky="w", pady=2)
        ttk.Entry(box, textvariable=v_buy, width=16).grid(row=3, column=1, sticky="w", pady=2)

        ttk.Label(box, text="Мин. цена продажи (Cr/т):").grid(row=4, column=0, sticky="w", pady=2)
        ttk.Entry(box, textvariable=v_sell, width=16).grid(row=4, column=1, sticky="w", pady=2)

        ttk.Label(box, text="Мин. прибыль с тонны (Cr):").grid(row=5, column=0, sticky="w", pady=2)
        ttk.Entry(box, textvariable=v_minp, width=16).grid(row=5, column=1, sticky="w", pady=2)

        ttk.Button(
            box,
            text="Выбрать товар и цену из Market.json…",
            command=lambda w=which: self._pick_commodity_from_market(w),
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(8, 0))

        box.columnconfigure(1, weight=1)
        return box

    def _build_tab_trade(self, parent):
        tk, ttk = self.tk, self.ttk
        grid = ttk.Frame(parent)
        grid.pack(fill=tk.BOTH, expand=True)

        c1 = self._build_commodity_card(
            grid, "Плечо A → B (Покупка на A, продажа на B)", "outbound",
            self.v_out_ru, self.v_out_canon, self.v_out_full, self.v_out_amt,
            self.v_out_buy, self.v_out_sell, self.v_out_minp,
        )
        c2 = self._build_commodity_card(
            grid, "Плечо B → A (Покупка на B, продажа на A)", "return",
            self.v_ret_ru, self.v_ret_canon, self.v_ret_full, self.v_ret_amt,
            self.v_ret_buy, self.v_ret_sell, self.v_ret_minp,
        )
        c1.grid(row=0, column=0, sticky="nsew", padx=(0, 6), pady=4)
        c2.grid(row=0, column=1, sticky="nsew", padx=(6, 0), pady=4)
        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)

        dyn = ttk.LabelFrame(
            parent,
            text="Автоподбор товаров (перенастройка по рынкам A ↔ B и добор 1-й, 2-й, 3-й товар)",
            padding=8,
        )
        dyn.pack(fill=tk.X, pady=(6, 2))
        ttk.Checkbutton(
            dyn,
            text="Автоматически подбирать самые выгодные товары (единственное ограничение — мин. прибыль за круг)",
            variable=self.v_dyn_enabled,
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=2)
        ttk.Label(dyn, text="Мин. прибыль за круг (Cr):").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(dyn, textvariable=self.v_dyn_min_cycle, width=16).grid(row=1, column=1, sticky="w", padx=(6, 16), pady=3)
        ttk.Label(dyn, text="Макс. товаров на плечо (добор):").grid(row=1, column=2, sticky="w", pady=3)
        ttk.Entry(dyn, textvariable=self.v_dyn_max_items, width=6).grid(row=1, column=3, sticky="w", padx=6, pady=3)
        ttk.Label(dyn, text="Свежесть кэша рынков (сек):").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Entry(dyn, textvariable=self.v_dyn_cache_ttl, width=10).grid(row=2, column=1, sticky="w", padx=6, pady=3)
        ttk.Checkbutton(
            dyn,
            text="Разрешить порожнее плечо, если полный круг >= мин. прибыли",
            variable=self.v_dyn_allow_empty,
        ).grid(row=2, column=2, columnspan=2, sticky="w", pady=2)

        auto_box = ttk.LabelFrame(
            parent,
            text="Автономный режим (поиск более выгодного маршрута через Spansh и автоперелёт)",
            padding=8,
        )
        auto_box.pack(fill=tk.X, pady=(6, 2))
        ttk.Checkbutton(
            auto_box,
            text="Перелетать на более выгодный орбитальный маршрут (если выгода > потери на перелёт или текущий маршрут иссяк)",
            variable=self.v_auto_enabled,
        ).grid(row=0, column=0, columnspan=6, sticky="w", pady=2)
        ttk.Label(auto_box, text="Радиус поиска (св.л.):").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(auto_box, textvariable=self.v_auto_radius, width=8).grid(row=1, column=1, sticky="w", padx=(4, 12), pady=3)
        ttk.Label(auto_box, text="Макс. до станции (св.с):").grid(row=1, column=2, sticky="w", pady=3)
        ttk.Entry(auto_box, textvariable=self.v_auto_max_ls, width=8).grid(row=1, column=3, sticky="w", padx=(4, 12), pady=3)
        ttk.Label(auto_box, text="Макс. плечо круга (св.л.):").grid(row=1, column=4, sticky="w", pady=3)
        ttk.Entry(auto_box, textvariable=self.v_auto_leg_ly, width=8).grid(row=1, column=5, sticky="w", padx=4, pady=3)
        ttk.Label(auto_box, text="Мин. чистая выгода перелёта (Cr):").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Entry(auto_box, textvariable=self.v_auto_net_gain, width=14).grid(row=2, column=1, sticky="w", padx=(4, 12), pady=3)
        ttk.Label(auto_box, text="Мин. кратность Cr/ч:").grid(row=2, column=2, sticky="w", pady=3)
        ttk.Entry(auto_box, textvariable=self.v_auto_ratio, width=8).grid(row=2, column=3, sticky="w", padx=(4, 12), pady=3)
        ttk.Label(auto_box, text="Горизонт (кругов) / Макс. прыжков:").grid(row=2, column=4, sticky="w", pady=3)
        hm_row = ttk.Frame(auto_box)
        hm_row.grid(row=2, column=5, sticky="w", padx=4)
        ttk.Entry(hm_row, textvariable=self.v_auto_horizon, width=4).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Entry(hm_row, textvariable=self.v_auto_max_hops, width=4).pack(side=tk.LEFT)

    def _build_tab_ship(self, parent):
        tk, ttk = self.tk, self.ttk
        box = ttk.LabelFrame(parent, text="Универсальный профиль корабля", padding=10)
        box.pack(fill=tk.X, pady=4)

        known_ships = ["auto", "panthermkii", "type9", "type8", "cutter", "anaconda", "type7", "python", "type6"]
        for k in sorted(ship_rpy_sc_50.keys()):
            if k not in known_ships:
                known_ships.append(k)

        ttk.Label(box, text="Тип корабля ('auto' = любой грузовой):").grid(row=0, column=0, sticky="w", pady=3)
        cb_ship = ttk.Combobox(box, textvariable=self.v_ship_type, values=known_ships, width=26)
        cb_ship.grid(row=0, column=1, sticky="w", pady=3)
        ttk.Button(box, text="Определить из игры", command=self._fill_ship_from_live).grid(row=0, column=2, padx=8)

        cap_row = ttk.Frame(box)
        cap_row.grid(row=1, column=0, columnspan=3, sticky="w", pady=3)
        ttk.Checkbutton(cap_row, text="Вместимость трюма автоматически из Loadout (auto)", variable=self.v_cap_auto).pack(side=tk.LEFT)
        ttk.Label(cap_row, text="или фикс. т:").pack(side=tk.LEFT, padx=(10, 4))
        ttk.Entry(cap_row, textvariable=self.v_cap_val, width=8).pack(side=tk.LEFT)

        ttk.Label(box, text="Мин. аварийный остаток топлива (т):").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Entry(box, textvariable=self.v_min_fuel, width=10).grid(row=2, column=1, sticky="w", pady=3)

        mods = ttk.Frame(box)
        mods.grid(row=3, column=0, columnspan=3, sticky="w", pady=4)
        ttk.Checkbutton(mods, text="Требовать ADC (автостыковка и автозапуск)", variable=self.v_req_adc).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(mods, text="Требовать SCA (суперкруиз-ассист)", variable=self.v_req_sca).pack(side=tk.LEFT)

        scoop_box = ttk.LabelFrame(parent, text="Дозаправка у звёзд (Fuel Scoop — включается автоматически при наличии модуля)", padding=8)
        scoop_box.pack(fill=tk.X, pady=(6, 0))
        ttk.Checkbutton(
            scoop_box,
            text="Включить авто-дозаправку у звёзд классов O/B/A/F/G/K/M (с защитой от перегрева)",
            variable=self.v_scoop_enabled,
        ).grid(row=0, column=0, columnspan=6, sticky="w", pady=2)
        ttk.Label(scoop_box, text="Заправляться если бак < (%):").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(scoop_box, textvariable=self.v_scoop_below, width=8).grid(row=1, column=1, sticky="w", padx=(4, 14), pady=3)
        ttk.Label(scoop_box, text="Заправлять до (%):").grid(row=1, column=2, sticky="w", pady=3)
        ttk.Entry(scoop_box, textvariable=self.v_scoop_target, width=8).grid(row=1, column=3, sticky="w", padx=(4, 14), pady=3)
        ttk.Label(scoop_box, text="Макс. время у звезды (сек):").grid(row=1, column=4, sticky="w", pady=3)
        ttk.Entry(scoop_box, textvariable=self.v_scoop_max_s, width=8).grid(row=1, column=5, sticky="w", padx=4, pady=3)

        adv = ttk.LabelFrame(parent, text="Опциональная строгая привязка экземпляра (оставьте пустым для универсальности)", padding=10)
        adv.pack(fill=tk.X, pady=8)
        ttk.Label(adv, text="ShipID (целое):").grid(row=0, column=0, sticky="w", pady=2)
        ttk.Entry(adv, textvariable=self.v_ship_id, width=12).grid(row=0, column=1, sticky="w", padx=(6, 16))
        ttk.Label(adv, text="Бортовой номер (ShipIdent):").grid(row=0, column=2, sticky="w", pady=2)
        ttk.Entry(adv, textvariable=self.v_ship_ident, width=16).grid(row=0, column=3, sticky="w", padx=6)
        ttk.Label(adv, text="HUD Profile SHA-256:").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(adv, textvariable=self.v_hud_prof, width=68).grid(row=1, column=1, columnspan=3, sticky="ew", padx=6)
        adv.columnconfigure(3, weight=1)

        ttk.Label(parent, textvariable=self.v_ship_info, foreground="#333", padding=(4, 8)).pack(anchor="w")

    def _build_tab_safety(self, parent):
        tk, ttk = self.tk, self.ttk
        grid = ttk.Frame(parent)
        grid.pack(fill=tk.BOTH, expand=True)

        lim = ttk.LabelFrame(grid, text="Лимиты и таймеры", padding=8)
        lim.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        fields = [
            ("Количество кругов (1–50):", self.v_cycles),
            ("Макс. время сессии (сек):", self.v_max_runtime),
            ("Неприкосновенный резерв Cr:", self.v_credit_reserve),
            ("Лимит сервиса на стыковку (Cr):", self.v_service_budget),
            ("Таймаут очереди стыковки (5–300 с):", self.v_dock_to),
            ("Таймаут очереди вылета (5–300 с):", self.v_undock_to),
            ("Таймаут гиперпрыжка (60–600 с):", self.v_jump_to),
            ("Таймаут подхода SC (120–2700 с):", self.v_sc_to),
            ("Макс. шагов подлёта с >7.5 км (1–12):", self.v_approach_steps),
            ("Ожидание чека рынка (5–45 с):", self.v_receipt_wait),
            ("Макс. возраст Status.json (0.5–10 с):", self.v_status_age),
        ]
        for i, (lbl, var) in enumerate(fields):
            ttk.Label(lim, text=lbl).grid(row=i, column=0, sticky="w", pady=2, padx=(0, 8))
            ttk.Entry(lim, textvariable=var, width=14).grid(row=i, column=1, sticky="w", pady=2)

        saf = ttk.LabelFrame(grid, text="Правила безопасности (Fail-Closed)", padding=8)
        saf.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        ttk.Label(saf, text="Клавиша экстренного стопа:").grid(row=0, column=0, sticky="w", pady=3)
        ttk.Entry(saf, textvariable=self.v_hotkey, width=12).grid(row=0, column=1, sticky="w", pady=3)

        checks = [
            ("Останавливаться при вмешательстве оператора", self.v_stop_takeover),
            ("Останавливаться при перехвате / опасности", self.v_stop_interdict),
            ("Останавливаться при падении целостности корпуса", self.v_stop_hull),
            ("Останавливаться при перегреве (HeatWarning)", self.v_stop_heat),
            ("Требовать откалиброванный HUD перед вылетом", self.v_req_hud),
            ("Разрешить обход перекрытия планетой (эксп.)", self.v_allow_occ),
            ("Разрешить выход с орбиты планеты в SC (высота >= 5 км)", self.v_allow_planet_escape),
            ("Режим Dry-Run (только предполётная проверка)", self.v_dry_run),
        ]
        for i, (lbl, var) in enumerate(checks, start=1):
            ttk.Checkbutton(saf, text=lbl, variable=var).grid(row=i, column=0, columnspan=2, sticky="w", pady=3)

        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)

    # ------------------------------------------------------------------
    # Serialization & Validation
    # ------------------------------------------------------------------

    def build_config_dict(self) -> dict:
        station_a = {
            "system": self.v_a_sys.get().strip(),
            "system_address": _parse_int_req(self.v_a_addr.get(), "SystemAddress (A)"),
            "station": self.v_a_stn.get().strip(),
            "market_id": _parse_int_req(self.v_a_mid.get(), "MarketID (A)"),
            "body_id": _parse_int_or_none(self.v_a_body.get()),
        }
        station_b = {
            "system": self.v_b_sys.get().strip(),
            "system_address": _parse_int_req(self.v_b_addr.get(), "SystemAddress (B)"),
            "station": self.v_b_stn.get().strip(),
            "market_id": _parse_int_req(self.v_b_mid.get(), "MarketID (B)"),
            "body_id": _parse_int_or_none(self.v_b_body.get()),
        }
        ship_id = _parse_int_or_none(self.v_ship_id.get())
        ship_ident = self.v_ship_ident.get().strip() or None
        hud_prof = self.v_hud_prof.get().strip() or None

        return {
            "schema_version": SCHEMA_VERSION,
            "route_name": self.v_route_name.get().strip(),
            "ship": {
                "ship_type": (self.v_ship_type.get().strip() or "auto").casefold(),
                "cargo_capacity": "auto" if self.v_cap_auto.get() else _parse_int_req(self.v_cap_val.get(), "Вместимость трюма"),
                "min_fuel_tons": _parse_float_req(self.v_min_fuel.get(), "Мин. топливо"),
                "require_adc": bool(self.v_req_adc.get()),
                "require_sca": bool(self.v_req_sca.get()),
                "ship_id": ship_id,
                "ship_ident": ship_ident,
                "hud_profile_id": hud_prof,
            },
            "outbound": {
                "origin": station_a,
                "destination": station_b,
                "order": {
                    "commodity": self.v_out_canon.get().strip().casefold(),
                    "display_name": self.v_out_ru.get().strip(),
                    "amount": "full" if self.v_out_full.get() else _parse_int_req(self.v_out_amt.get(), "Объём A→B"),
                    "max_buy_price": _parse_int_req(self.v_out_buy.get(), "Макс. покупка A→B"),
                    "min_sell_price": _parse_int_req(self.v_out_sell.get(), "Мин. продажа A→B"),
                    "min_profit_per_ton": _parse_int_req(self.v_out_minp.get(), "Мин. прибыль A→B"),
                },
                "max_hops": _parse_int_req(self.v_out_hops.get(), "Прыжки A→B"),
            },
            "return_leg": {
                "origin": dict(station_b),
                "destination": dict(station_a),
                "order": {
                    "commodity": self.v_ret_canon.get().strip().casefold(),
                    "display_name": self.v_ret_ru.get().strip(),
                    "amount": "full" if self.v_ret_full.get() else _parse_int_req(self.v_ret_amt.get(), "Объём B→A"),
                    "max_buy_price": _parse_int_req(self.v_ret_buy.get(), "Макс. покупка B→A"),
                    "min_sell_price": _parse_int_req(self.v_ret_sell.get(), "Мин. продажа B→A"),
                    "min_profit_per_ton": _parse_int_req(self.v_ret_minp.get(), "Мин. прибыль B→A"),
                },
                "max_hops": _parse_int_req(self.v_ret_hops.get(), "Прыжки B→A"),
            },
            "limits": {
                "cycles": _parse_int_req(self.v_cycles.get(), "Круги"),
                "max_runtime_seconds": _parse_int_req(self.v_max_runtime.get(), "Макс. время"),
                "credit_reserve": _parse_int_req(self.v_credit_reserve.get(), "Резерв Cr"),
                "service_budget_per_dock": _parse_int_req(self.v_service_budget.get(), "Бюджет сервиса"),
                "dock_queue_timeout_s": _parse_int_req(self.v_dock_to.get(), "Таймаут стыковки"),
                "undock_queue_timeout_s": _parse_int_req(self.v_undock_to.get(), "Таймаут вылета"),
                "jump_timeout_s": _parse_int_req(self.v_jump_to.get(), "Таймаут прыжка"),
                "sc_approach_timeout_s": _parse_int_req(self.v_sc_to.get(), "Таймаут SC"),
                "max_approach_steps": _parse_int_req(self.v_approach_steps.get(), "Шаги подлёта"),
                "max_trade_receipt_wait_s": _parse_float_req(self.v_receipt_wait.get(), "Ожидание чека"),
                "max_status_age_s": _parse_float_req(self.v_status_age.get(), "Возраст Status.json"),
            },
            "safety": {
                "emergency_stop_hotkey": self.v_hotkey.get().strip() or "end",
                "stop_on_takeover": bool(self.v_stop_takeover.get()),
                "stop_on_interdiction": bool(self.v_stop_interdict.get()),
                "stop_on_hull_drop": bool(self.v_stop_hull.get()),
                "stop_on_heat_warning": bool(self.v_stop_heat.get()),
                "allow_occlusion_bypass": bool(self.v_allow_occ.get()),
                "allow_planetary_escape": bool(self.v_allow_planet_escape.get()),
                "require_calibrated_hud": bool(self.v_req_hud.get()),
                "dry_run": bool(self.v_dry_run.get()),
            },
            **(
                {
                    "dynamic_trade": {
                        "enabled": True,
                        "min_cycle_profit": _parse_int_req(self.v_dyn_min_cycle.get(), "Мин. прибыль за круг"),
                        "min_leg_profit_per_ton": 1,
                        "max_commodities_per_leg": _parse_int_req(self.v_dyn_max_items.get(), "Макс. товаров на плечо"),
                        "allow_empty_leg_if_cycle_profitable": bool(self.v_dyn_allow_empty.get()),
                        "market_cache_max_age_s": _parse_int_req(self.v_dyn_cache_ttl.get(), "Свежесть кэша рынков"),
                    }
                }
                if self.v_dyn_enabled.get()
                else {}
            ),
            **(
                {
                    "autonomous": {
                        "enabled": True,
                        "search_radius_ly": _parse_float_req(self.v_auto_radius.get(), "Радиус поиска"),
                        "max_arrival_ls": _parse_int_req(self.v_auto_max_ls.get(), "Макс. до станции"),
                        "max_loop_leg_ly": _parse_float_req(self.v_auto_leg_ly.get(), "Макс. плечо круга"),
                        "max_market_age_hours": 12.0,
                        "allow_planetary": False,
                        "allow_carriers": False,
                        "horizon_cycles": _parse_int_req(self.v_auto_horizon.get(), "Горизонт кругов"),
                        "min_switch_net_gain": _parse_int_req(self.v_auto_net_gain.get(), "Мин. выгода перелёта"),
                        "min_switch_ratio": _parse_float_req(self.v_auto_ratio.get(), "Мин. кратность Cr/ч"),
                        "check_every_cycles": 1,
                        "blacklist_cooldown_s": 7200,
                        "max_relocation_hops": _parse_int_req(self.v_auto_max_hops.get(), "Макс. прыжков перелёта"),
                    }
                }
                if self.v_auto_enabled.get()
                else {}
            ),
            "fuel_scoop": {
                "enabled": bool(self.v_scoop_enabled.get()),
                "scoop_below_pct": _parse_float_req(self.v_scoop_below.get(), "Порог заправки %"),
                "scoop_target_pct": _parse_float_req(self.v_scoop_target.get(), "Цель заправки %"),
                "max_scoop_seconds": _parse_float_req(self.v_scoop_max_s.get(), "Макс. время заправки"),
            },
        }

    def _load_dict(self, d: dict):
        self.v_route_name.set(str(d.get("route_name", "")))
        out_leg = d.get("outbound", {})
        ret_leg = d.get("return_leg", {})
        sa = out_leg.get("origin", {})
        sb = out_leg.get("destination", {})

        self.v_a_sys.set(str(sa.get("system", "")))
        self.v_a_addr.set("" if sa.get("system_address") is None else str(sa["system_address"]))
        self.v_a_stn.set(str(sa.get("station", "")))
        self.v_a_mid.set("" if sa.get("market_id") is None else str(sa["market_id"]))
        self.v_a_body.set("" if sa.get("body_id") is None else str(sa["body_id"]))

        self.v_b_sys.set(str(sb.get("system", "")))
        self.v_b_addr.set("" if sb.get("system_address") is None else str(sb["system_address"]))
        self.v_b_stn.set(str(sb.get("station", "")))
        self.v_b_mid.set("" if sb.get("market_id") is None else str(sb["market_id"]))
        self.v_b_body.set("" if sb.get("body_id") is None else str(sb["body_id"]))

        self.v_out_hops.set(str(out_leg.get("max_hops", 2)))
        self.v_ret_hops.set(str(ret_leg.get("max_hops", 2)))

        oo = out_leg.get("order", {})
        self.v_out_canon.set(str(oo.get("commodity", "")))
        self.v_out_ru.set(str(oo.get("display_name", "")))
        self.v_out_full.set(oo.get("amount") in (None, "full"))
        if isinstance(oo.get("amount"), int):
            self.v_out_amt.set(str(oo["amount"]))
        self.v_out_buy.set(str(oo.get("max_buy_price", "")))
        self.v_out_sell.set(str(oo.get("min_sell_price", "")))
        self.v_out_minp.set(str(oo.get("min_profit_per_ton", 1)))

        ro = ret_leg.get("order", {})
        self.v_ret_canon.set(str(ro.get("commodity", "")))
        self.v_ret_ru.set(str(ro.get("display_name", "")))
        self.v_ret_full.set(ro.get("amount") in (None, "full"))
        if isinstance(ro.get("amount"), int):
            self.v_ret_amt.set(str(ro["amount"]))
        self.v_ret_buy.set(str(ro.get("max_buy_price", "")))
        self.v_ret_sell.set(str(ro.get("min_sell_price", "")))
        self.v_ret_minp.set(str(ro.get("min_profit_per_ton", 1)))

        sh = d.get("ship", {})
        self.v_ship_type.set(str(sh.get("ship_type", "auto")))
        cap = sh.get("cargo_capacity", "auto")
        self.v_cap_auto.set(cap in (None, "auto"))
        if isinstance(cap, int):
            self.v_cap_val.set(str(cap))
        self.v_min_fuel.set(str(sh.get("min_fuel_tons", 8.0)))
        self.v_req_adc.set(bool(sh.get("require_adc", True)))
        self.v_req_sca.set(bool(sh.get("require_sca", True)))
        self.v_ship_id.set("" if sh.get("ship_id") is None else str(sh["ship_id"]))
        self.v_ship_ident.set("" if sh.get("ship_ident") is None else str(sh["ship_ident"]))
        self.v_hud_prof.set("" if sh.get("hud_profile_id") is None else str(sh["hud_profile_id"]))

        lm = d.get("limits", {})
        self.v_cycles.set(str(lm.get("cycles", 1)))
        self.v_max_runtime.set(str(lm.get("max_runtime_seconds", 14400)))
        self.v_credit_reserve.set(str(lm.get("credit_reserve", 20000000)))
        self.v_service_budget.set(str(lm.get("service_budget_per_dock", 100000)))
        self.v_dock_to.set(str(lm.get("dock_queue_timeout_s", 240)))
        self.v_undock_to.set(str(lm.get("undock_queue_timeout_s", 240)))
        self.v_jump_to.set(str(lm.get("jump_timeout_s", 240)))
        self.v_sc_to.set(str(lm.get("sc_approach_timeout_s", 1800)))
        self.v_approach_steps.set(str(lm.get("max_approach_steps", 6)))
        self.v_receipt_wait.set(str(lm.get("max_trade_receipt_wait_s", 20.0)))
        self.v_status_age.set(str(lm.get("max_status_age_s", 3.0)))

        sf = d.get("safety", {})
        self.v_hotkey.set(str(sf.get("emergency_stop_hotkey", "end")))
        self.v_stop_takeover.set(bool(sf.get("stop_on_takeover", True)))
        self.v_stop_interdict.set(bool(sf.get("stop_on_interdiction", True)))
        self.v_stop_hull.set(bool(sf.get("stop_on_hull_drop", True)))
        self.v_stop_heat.set(bool(sf.get("stop_on_heat_warning", True)))
        self.v_allow_occ.set(bool(sf.get("allow_occlusion_bypass", False)))
        self.v_allow_planet_escape.set(bool(sf.get("allow_planetary_escape", False)))
        self.v_req_hud.set(bool(sf.get("require_calibrated_hud", True)))
        self.v_dry_run.set(bool(sf.get("dry_run", False)))

        dt = d.get("dynamic_trade") or {}
        self.v_dyn_enabled.set(bool(dt.get("enabled", False)))
        self.v_dyn_min_cycle.set(str(dt.get("min_cycle_profit", 2000000)))
        self.v_dyn_max_items.set(str(dt.get("max_commodities_per_leg", 6)))
        self.v_dyn_cache_ttl.set(str(dt.get("market_cache_max_age_s", 3600)))
        self.v_dyn_allow_empty.set(bool(dt.get("allow_empty_leg_if_cycle_profitable", True)))

        au = d.get("autonomous") or {}
        self.v_auto_enabled.set(bool(au.get("enabled", False)))
        self.v_auto_radius.set(str(au.get("search_radius_ly", 80.0)))
        self.v_auto_max_ls.set(str(au.get("max_arrival_ls", 2500)))
        self.v_auto_leg_ly.set(str(au.get("max_loop_leg_ly", 35.0)))
        self.v_auto_horizon.set(str(au.get("horizon_cycles", 3)))
        self.v_auto_net_gain.set(str(au.get("min_switch_net_gain", 10000000)))
        self.v_auto_ratio.set(str(au.get("min_switch_ratio", 1.25)))
        self.v_auto_max_hops.set(str(au.get("max_relocation_hops", 12)))

        fs = d.get("fuel_scoop") or {}
        self.v_scoop_enabled.set(bool(fs.get("enabled", True)))
        self.v_scoop_below.set(str(fs.get("scoop_below_pct", 75.0)))
        self.v_scoop_target.set(str(fs.get("scoop_target_pct", 98.0)))
        self.v_scoop_max_s.set(str(fs.get("max_scoop_seconds", 75.0)))

    def _update_validation(self) -> bool:
        ship_key = (self.v_ship_type.get().strip() or "auto").casefold()
        rpy = shr.resolve_rpy_profile("panthermkii" if ship_key == "auto" else ship_key)
        pname, pdict = shr.get_ship_hud_profile("universal" if ship_key == "auto" else ship_key)
        self.v_ship_info.set(
            f"RPY ({rpy.ship_type}, {rpy.source}): Roll {rpy.roll_50}/Pitch {rpy.pitch_50}/Yaw {rpy.yaw_50} °/с | "
            f"HUD-профиль: {pname} (verified={pdict.get('verified', False)})"
        )
        try:
            cfg = self.build_config_dict()
            prev = compute_profit_preview(cfg)
            if not prev["valid"]:
                raise ConfigError(prev["error"])
            self.v_valid_msg.set(f"✔ Сценарий корректен (SHA: {prev['digest'][:12]})")
            self.lbl_valid.configure(foreground="#137333")
            cap_note = f"{prev['capacity_used']} т (оценка)" if prev["capacity_is_auto"] else f"{prev['capacity_used']} т"
            self.v_profit_msg.set(
                f"Мин. прибыль: +{prev['per_cycle_profit']:,} Cr/круг | "
                f"За {prev['cycles']} кр.: +{prev['total_profit']:,} Cr ({cap_note}) | "
                f"Мин. баланс: {prev['min_required_balance']:,} Cr"
            )
            return True
        except ConfigError as exc:
            self.v_valid_msg.set(f"✖ Ошибка: {exc}")
            self.lbl_valid.configure(foreground="#c5221f")
            self.v_profit_msg.set("Прибыль: исправьте ошибки")
            return False

    # ------------------------------------------------------------------
    # Scenario Library Actions
    # ------------------------------------------------------------------

    def _refresh_scenario_list(self):
        self._scenario_files = list_scenario_files(self.scenarios_dir, DEFAULT_ROUTE_PATH)
        self.lb_scenarios.delete(0, self.tk.END)
        for p in self._scenario_files:
            tag = "[Основной] " if p.resolve() == DEFAULT_ROUTE_PATH.resolve() else ""
            self.lb_scenarios.insert(self.tk.END, f"{tag}{p.stem}")

    def _on_select_scenario(self, _event=None):
        sel = self.lb_scenarios.curselection()
        if not sel:
            return
        path = self._scenario_files[sel[0]]
        self._load_from_path(path)

    def _load_from_path(self, path: Path):
        try:
            route = load_route_file(path)
            self._load_dict(route_to_dict(route))
        except Exception:
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                self._load_dict(raw)
            except Exception as exc:
                self.messagebox.showerror("Ошибка чтения", f"Не удалось открыть {path}:\n{exc}")
                return
        self.current_path = path
        self.v_file_label.set(path.name)
        self._update_validation()

    def _new_scenario(self):
        d = example_route_dict()
        d["route_name"] = f"Новый сценарий {time.strftime('%H:%M')}"
        self.current_path = self.scenarios_dir / sanitize_filename(d["route_name"])
        self.v_file_label.set(self.current_path.name)
        self._load_dict(d)
        self._update_validation()

    def _duplicate_scenario(self):
        try:
            d = self.build_config_dict()
        except ConfigError:
            d = example_route_dict()
        d["route_name"] = (d.get("route_name") or "Сценарий") + " (копия)"
        self.current_path = self.scenarios_dir / sanitize_filename(d["route_name"])
        self.v_file_label.set(self.current_path.name)
        self._load_dict(d)
        self._update_validation()

    def _delete_scenario(self):
        sel = self.lb_scenarios.curselection()
        if not sel:
            return
        path = self._scenario_files[sel[0]]
        if path.resolve() == DEFAULT_ROUTE_PATH.resolve():
            self.messagebox.showwarning("Защита", "Основной файл trade_loop_route.json нельзя удалить из списка.")
            return
        if self.messagebox.askyesno("Удаление", f"Удалить сценарий {path.name}?"):
            try:
                path.unlink()
            except OSError as exc:
                self.messagebox.showerror("Ошибка", str(exc))
            self._refresh_scenario_list()

    def _open_file_dialog(self):
        p = self.filedialog.askopenfilename(
            title="Открыть сценарий JSON",
            initialdir=str(self.scenarios_dir),
            filetypes=[("JSON", "*.json"), ("All", "*.*")],
        )
        if p:
            self._load_from_path(Path(p))

    def _write_validated(self, target: Path) -> bool:
        try:
            cfg = self.build_config_dict()
            parse_route_json(json.dumps(cfg, ensure_ascii=False))
        except ConfigError as exc:
            self.messagebox.showerror("Некорректный сценарий", str(exc))
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        self.current_path = target
        self.v_file_label.set(target.name)
        self._refresh_scenario_list()
        self._update_validation()
        return True

    def _save_current(self) -> bool:
        if self._write_validated(self.current_path):
            self.messagebox.showinfo("Сохранено", f"Сценарий сохранён:\n{self.current_path}")
            return True
        return False

    def _save_as(self):
        suggested = sanitize_filename(self.v_route_name.get() or "scenario")
        p = self.filedialog.asksaveasfilename(
            title="Сохранить сценарий как…",
            initialdir=str(self.scenarios_dir),
            initialfile=suggested,
            defaultextension=".json",
            filetypes=[("JSON", "*.json")],
        )
        if p:
            self._write_validated(Path(p))

    def _save_and_apply(self):
        if self._write_validated(self.current_path):
            if self.on_saved:
                self.on_saved(self.current_path)
            self.messagebox.showinfo("Готово", f"Сценарий сохранён и выбран в лаунчере:\n{self.current_path}")

    # ------------------------------------------------------------------
    # Read-Only Auto-Fill Helpers (Live Game / Journal / Market.json)
    # ------------------------------------------------------------------

    def _apply_station(self, which: str, ep: dict):
        if which == "A":
            self.v_a_sys.set(str(ep["system"]))
            self.v_a_addr.set(str(ep["system_address"]))
            self.v_a_stn.set(str(ep["station"]))
            self.v_a_mid.set(str(ep["market_id"]))
            if ep.get("body_id") is not None:
                self.v_a_body.set(str(ep["body_id"]))
        else:
            self.v_b_sys.set(str(ep["system"]))
            self.v_b_addr.set(str(ep["system_address"]))
            self.v_b_stn.set(str(ep["station"]))
            self.v_b_mid.set(str(ep["market_id"]))
            if ep.get("body_id") is not None:
                self.v_b_body.set(str(ep["body_id"]))
        self._update_validation()

    def _swap_stations(self):
        a = (self.v_a_sys.get(), self.v_a_addr.get(), self.v_a_stn.get(), self.v_a_mid.get(), self.v_a_body.get())
        b = (self.v_b_sys.get(), self.v_b_addr.get(), self.v_b_stn.get(), self.v_b_mid.get(), self.v_b_body.get())
        for var, val in zip((self.v_a_sys, self.v_a_addr, self.v_a_stn, self.v_a_mid, self.v_a_body), b):
            var.set(val)
        for var, val in zip((self.v_b_sys, self.v_b_addr, self.v_b_stn, self.v_b_mid, self.v_b_body), a):
            var.set(val)
        self._update_validation()

    def _fill_station_from_live(self, which: str):
        try:
            snap = read_live_game_snapshot(self.journal_dir, require_fresh_status=False)
        except Exception as exc:
            self.messagebox.showwarning("Нет данных из игры", f"Не удалось прочитать журнал:\n{exc}")
            return
        if not snap.docked or not snap.station or not snap.market_id:
            self.messagebox.showwarning(
                "Корабль не пристыкован",
                f"Сейчас в журнале система {snap.system}, но корабль не пристыкован к станции (docked={snap.docked}).\n"
                "Воспользуйтесь кнопкой «Из истории журнала…», чтобы выбрать ранее посещённую станцию.",
            )
            return
        self._apply_station(which, {
            "system": snap.system,
            "system_address": snap.system_address,
            "station": snap.station,
            "market_id": snap.market_id,
        })

    def _fill_ship_from_live(self):
        try:
            snap = read_live_game_snapshot(self.journal_dir, require_fresh_status=False)
        except Exception as exc:
            self.messagebox.showwarning("Нет данных из игры", str(exc))
            return
        self.v_ship_type.set(snap.ship_type)
        self.v_cap_auto.set(False)
        self.v_cap_val.set(str(snap.cargo_capacity))
        self.v_req_adc.set(snap.has_adc)
        self.v_req_sca.set(snap.has_sca)
        self._update_validation()

    def _pick_station_from_history(self, which: str):
        stations = scan_recent_journal_stations(self.journal_dir)
        if not stations:
            self.messagebox.showinfo("История пуста", f"В журнале ({self.journal_dir}) не найдено записей Docked.")
            return
        win = self.tk.Toplevel(self.master)
        win.title(f"Выбор Станции {which} из истории журнала")
        win.geometry("680x360")
        lb = self.tk.Listbox(win, font=("Consolas", 9))
        lb.pack(fill=self.tk.BOTH, expand=True, padx=8, pady=8)
        for st in stations:
            lb.insert(self.tk.END, f"{st['system']}  |  {st['station']}  (MarketID={st['market_id']}, {st['station_type']})")

        def pick(_e=None):
            sel = lb.curselection()
            if not sel:
                return
            self._apply_station(which, stations[sel[0]])
            win.destroy()

        lb.bind("<Double-Button-1>", pick)
        self.ttk.Button(win, text="Выбрать", command=pick).pack(pady=(0, 8))

    def _pick_commodity_from_market(self, which: str):
        data = read_current_market_commodities(self.journal_dir)
        if not data["ok"] or not data["items"]:
            self.messagebox.showwarning("Market.json", data.get("reason") or "Нет товаров в Market.json")
            return
        win = self.tk.Toplevel(self.master)
        win.title(f"Товары станции {data['station']} ({data['system']})")
        win.geometry("760x440")

        search_var = self.tk.StringVar()
        top = self.ttk.Frame(win, padding=8)
        top.pack(fill=self.tk.X)
        self.ttk.Label(top, text="Фильтр:").pack(side=self.tk.LEFT)
        self.ttk.Entry(top, textvariable=search_var, width=32).pack(side=self.tk.LEFT, padx=6)

        lb = self.tk.Listbox(win, font=("Consolas", 9))
        lb.pack(fill=self.tk.BOTH, expand=True, padx=8, pady=(0, 8))
        filtered: list[dict] = []

        def refill(*_):
            q = search_var.get().strip().casefold()
            filtered.clear()
            lb.delete(0, self.tk.END)
            for it in data["items"]:
                if q and q not in it["display_name"].casefold() and q not in it["commodity"]:
                    continue
                filtered.append(it)
                lb.insert(
                    self.tk.END,
                    f"{it['display_name']:<30} [{it['commodity']:<20}] Покупка:{it['buy_price']:>7}  Продажа:{it['sell_price']:>7}  Запас:{it['stock']:>6}",
                )

        search_var.trace_add("write", refill)
        refill()

        def pick(_e=None):
            sel = lb.curselection()
            if not sel:
                return
            it = filtered[sel[0]]
            if which == "outbound":
                self.v_out_ru.set(it["display_name"])
                self.v_out_canon.set(it["commodity"])
                if it["buy_price"] > 0:
                    self.v_out_buy.set(str(int(round(it["buy_price"] * 1.05))))
            else:
                self.v_ret_ru.set(it["display_name"])
                self.v_ret_canon.set(it["commodity"])
                if it["buy_price"] > 0:
                    self.v_ret_buy.set(str(int(round(it["buy_price"] * 1.05))))
            self._update_validation()
            win.destroy()

        lb.bind("<Double-Button-1>", pick)
        self.ttk.Button(win, text="Подставить выбранный товар", command=pick).pack(pady=(0, 8))

    def _run_simulation_popup(self):
        try:
            cfg = self.build_config_dict()
            route = parse_route_json(json.dumps(cfg, ensure_ascii=False))
        except ConfigError as exc:
            self.messagebox.showerror("Ошибка сценария", str(exc))
            return

        from trade_loop_engine import TradeLoopEngine
        from trade_loop_live_adapter import VirtualTradeLoopPorts
        from trade_loop_store import CheckpointStore
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(td, route_digest=route.digest)
            ports = VirtualTradeLoopPorts(route, hops_per_leg=route.outbound.max_hops)
            res = TradeLoopEngine(route, store, ports).run()
            self.messagebox.showinfo(
                "Результат офлайн-симуляции",
                f"Статус: {res.status} ({res.reason})\n"
                f"Корабль (сим.): {ports.ship_type} ({ports.cargo_capacity} т)\n"
                f"Кругов: {res.cycles_completed} | Плеч: {res.legs_completed} | Сделок: {res.trades_committed} | Прыжков: {res.jumps_completed}\n"
                f"Перевезено: {res.tons_delivered:,} т\n"
                f"Расчётная прибыль: +{res.gross_trade_profit:,} Cr (сервис: -{res.service_spent:,} Cr)\n"
                f"Финальный трюм: {sum(ports.cargo_items.values())} т | Топливо: {ports.fuel_main:.1f} т",
            )


def open_editor_modal(parent, *, initial_path: Path | None = None, on_saved: Callable[[Path], None] | None = None):
    import tkinter as tk
    win = tk.Toplevel(parent)
    app = ScenarioEditorApp(win, initial_path=initial_path, on_saved=on_saved)
    win.transient(parent)
    return win, app


def main(argv: list[str] | None = None) -> int:
    import argparse
    import os
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            pass
    import tkinter as tk

    p = argparse.ArgumentParser(description="Visual Scenario Editor for EDAPGui Trade Loop")
    p.add_argument("--route", default=str(DEFAULT_ROUTE_PATH))
    args = p.parse_args(argv)
    root = tk.Tk()
    ScenarioEditorApp(root, initial_path=Path(args.route))
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
