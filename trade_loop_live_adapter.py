"""Adapters for TradeLoopEngine: offline simulator, read-only preflight, and live runtime.

Three clean TradeLoopPorts implementations:
1. VirtualTradeLoopPorts   - Deterministic offline multi-cycle simulator & fault injector
                             (zero game/OS access; validates any route JSON).
2. ReadOnlyPreflightPorts  - Reads live local Elite Dangerous journal/Status/Cargo/Loadout
                             and HUD profile status with ZERO keyboard/mouse input.
3. LiveTradeLoopPorts      - Production Windows/EDAPGui adapter binding EDAutopilot,
                             OCR, StationApproachGuard, RangeGate, and Emergency Stop.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import math
from pathlib import Path
import threading
import time
from typing import Callable

from EDAP_data import (
    Flags2GlideMode,
    Flags2InMulticrew,
    Flags2InTaxi,
    Flags2OnFoot,
    Flags2SupercruiseAssistActive,
    FlagsBeingInterdicted,
    FlagsDocked,
    FlagsFlightAssistOff,
    FlagsFsdCharging,
    FlagsFsdCooldown,
    FlagsFsdJump,
    FlagsFsdMassLocked,
    FlagsHasLatLong,
    FlagsInMainShip,
    FlagsIsInDanger,
    FlagsLanded,
    FlagsOverHeating,
    FlagsSupercruise,
)
from night_docking_guard import DockingStop, RangeGate, RangeSample, wait_request_receipt
from docking_validation_lab import Station, normalized
from sc_approach_guard import ApproachStop, StationApproachGuard, exact_station_exit, identity, read_status
import ship_hud_runtime as shr
from trade_loop_config import CommodityOrder, StationEndpoint, TradeLoopRoute
from trade_loop_engine import (
    DockReceipt,
    JumpReceipt,
    LiveSnapshot,
    LoopHalt,
    MarketQuote,
    NormalRangeReading,
    RoutePlotReceipt,
    ServiceQuote,
    ServiceReceipt,
    StationExitReceipt,
    TradeReceipt,
    UndockReceipt,
)
from trade_loop_store import CheckpointStore
from trade_snapshot_adapter import Cursor, Rejected, initial_cursor, read_events, read_json, timestamp


DEFAULT_JOURNAL_DIR = Path.home() / "Saved Games" / "Frontier Developments" / "Elite Dangerous"
DEFAULT_GRAPHICS_DIR = Path.home() / "AppData" / "Local" / "Frontier Developments" / "Elite Dangerous" / "Options" / "Graphics"


def _cursor_dict(c: Cursor) -> dict:
    return {"file": c.file, "offset": c.offset, "sequence": c.sequence, "anchor": c.anchor}


def _find_game_window() -> tuple[int, bool]:
    try:
        import win32gui
        hwnd = win32gui.FindWindow(None, "Elite - Dangerous (CLIENT)")
        fg = win32gui.GetForegroundWindow()
        return int(hwnd or 0), bool(hwnd and fg == hwnd)
    except Exception:
        return 0, False


def _read_stable_json(path: Path, retries: int = 4) -> dict:
    last_err = None
    for _ in range(retries):
        try:
            a = path.stat()
            raw = path.read_bytes()
            b = path.stat()
            if (a.st_size, a.st_mtime_ns) == (b.st_size, b.st_mtime_ns) and len(raw) == a.st_size:
                return json.loads(raw.decode("utf-8"))
        except Exception as exc:
            last_err = exc
        time.sleep(0.03)
    raise LoopHalt(f"failed_stable_json_read({path.name}): {last_err}")


def read_live_game_snapshot(
    journal_dir: Path = DEFAULT_JOURNAL_DIR,
    *,
    profiles_path: Path | None = None,
    require_fresh_status: bool = True,
    max_status_age_s: float = 5.0,
) -> LiveSnapshot:
    """Read-only snapshot of live Elite Dangerous session (ZERO input)."""
    journal_dir = Path(journal_dir)
    if not journal_dir.is_dir():
        raise LoopHalt(f"journal_directory_not_found: {journal_dir}")

    status_path = journal_dir / "Status.json"
    cargo_path = journal_dir / "Cargo.json"
    status = _read_stable_json(status_path)
    cargo = _read_stable_json(cargo_path) if cargo_path.is_file() else {"Count": 0, "Inventory": []}

    flags = int(status.get("Flags", 0))
    flags2 = int(status.get("Flags2", 0))
    docked = bool(flags & FlagsDocked)
    hwnd, fg_ok = _find_game_window()

    now = time.time()
    status_ts = timestamp(status.get("timestamp"))
    age_s = now - status_ts
    if require_fresh_status:
        # Elite Dangerous only rewrites Status.json when a flag/resource/UI
        # field actually changes; during quiet auto-launch, docking queue,
        # normal space drift, or docked idle it can stay unchanged for 10-300s.
        # When the live game window is present (hwnd > 0) and no Shutdown event
        # occurred in the journal, treat the stable snapshot as current.
        if hwnd > 0:
            if age_s < -5.0:
                raise LoopHalt(f"future_status_json(age={age_s:.1f}s)")
        elif not (-5.0 <= age_s <= max_status_age_s):
            raise LoopHalt(f"stale_status_json(age={age_s:.1f}s)")

    batch = read_events(journal_dir, initial_cursor(journal_dir), max_records=50_000)
    if batch.capped or batch.pending_line:
        raise LoopHalt("journal_unsettled_or_too_large")

    records = batch.records
    if records and records[-1].data.get("event") == "Shutdown":
        raise LoopHalt("game_session_shutdown_in_journal")
    load_game = next((r.data for r in reversed(records) if r.data.get("event") == "LoadGame"), None)
    loadout = next((r.data for r in reversed(records) if r.data.get("event") == "Loadout"), None)
    if not load_game or not loadout:
        raise LoopHalt("missing_loadgame_or_loadout_in_journal")

    loc_events = [r.data for r in records if r.data.get("event") in ("Location", "FSDJump", "Docked", "Undocked")]
    if not loc_events:
        raise LoopHalt("missing_location_event_in_journal")
    last_loc = loc_events[-1]
    system = str(last_loc.get("StarSystem") or "")
    system_addr = int(last_loc.get("SystemAddress") or 0)
    if not system or not system_addr:
        # Walk back for last event carrying StarSystem/SystemAddress
        for ev in reversed(loc_events):
            if ev.get("StarSystem") and ev.get("SystemAddress"):
                system = str(ev["StarSystem"])
                system_addr = int(ev["SystemAddress"])
                break

    station = None
    market_id = None
    if docked:
        last_dock = next((r.data for r in reversed(records) if r.data.get("event") in ("Docked", "Location")), None)
        if last_dock and last_dock.get("StationName"):
            station = str(last_dock["StationName"])
            market_id = int(last_dock.get("MarketID") or 0) or None

    modules = loadout.get("Modules") or []
    module_items = [str(m.get("Item", "")).casefold() for m in modules if isinstance(m, dict)]
    has_adc = any("dockingcomputer_advanced" in item for item in module_items)
    has_sca = any("supercruiseassist" in item for item in module_items)
    fsd_mod = next((m for m in modules if isinstance(m, dict) and m.get("Slot") == "FrameShiftDrive"), {})
    max_fuel_per_jump = float(fsd_mod.get("MaxFuelPerJump") or 8.0)

    ship_type = str(loadout.get("Ship") or load_game.get("Ship") or "").casefold()
    ship_id = int(loadout.get("ShipID", load_game.get("ShipID", -1)))
    ship_ident = str(loadout.get("ShipIdent") or load_game.get("ShipIdent") or "")
    cargo_capacity = int(loadout.get("CargoCapacity") or 0)
    fuel_cap = float((loadout.get("FuelCapacity") or {}).get("Main") or 32.0)
    fuel_main = float((status.get("Fuel") or {}).get("FuelMain") or 0.0)
    hull_pct = float(loadout.get("HullHealth", 1.0)) * 100.0
    # Track post-Loadout RepairAll / HullDamage events since RepairAll does not emit a new Loadout
    loadout_idx = max(i for i, r in enumerate(records) if r.data.get("event") == "Loadout")
    for r in records[loadout_idx + 1:]:
        ev_name = r.data.get("event")
        if ev_name == "RepairAll":
            hull_pct = 100.0
        elif ev_name == "HullDamage" and isinstance(r.data.get("Health"), (int, float)):
            hull_pct = float(r.data["Health"]) * 100.0
    balance = int(status.get("Balance", load_game.get("Credits", 0)))

    inv_map: dict[str, int] = {}
    has_bad_cargo = False
    for entry in cargo.get("Inventory") or []:
        if not isinstance(entry, dict):
            continue
        cnt = int(entry.get("Count") or 0)
        if cnt <= 0:
            continue
        if entry.get("MissionID") is not None or int(entry.get("Stolen") or 0) > 0:
            has_bad_cargo = True
        name = str(entry.get("Name") or "").casefold()
        inv_map[name] = inv_map.get(name, 0) + cnt
    cargo_count = int(cargo.get("Count", sum(inv_map.values())))

    prof_name, prof_dict = shr.get_ship_hud_profile(ship_type, profiles_path)
    unsafe2 = Flags2OnFoot | Flags2InTaxi | Flags2InMulticrew

    return LiveSnapshot(
        captured_wall=now,
        foreground=fg_ok,
        in_main_ship=bool(flags & FlagsInMainShip) and not bool(flags2 & unsafe2),
        docked=docked,
        supercruise=bool(flags & FlagsSupercruise),
        mass_locked=bool(flags & FlagsFsdMassLocked),
        interdicted=bool(flags & FlagsBeingInterdicted),
        in_danger=bool(flags & FlagsIsInDanger),
        overheating=bool(flags & FlagsOverHeating),
        gui_focus=int(status.get("GuiFocus", 0)),
        ship_type=ship_type,
        ship_id=ship_id,
        ship_ident=ship_ident,
        cargo_capacity=cargo_capacity,
        fuel_capacity=fuel_cap,
        fuel_main=fuel_main,
        max_fuel_per_jump=max_fuel_per_jump,
        hull_pct=hull_pct,
        balance=balance,
        cargo_count=cargo_count,
        cargo_items=inv_map,
        has_mission_or_stolen_cargo=has_bad_cargo,
        has_adc=has_adc,
        has_sca=has_sca,
        hud_profile_verified=bool(prof_dict.get("verified", False)),
        hud_profile_name=prof_name,
        system=system,
        system_address=system_addr,
        station=station,
        market_id=market_id,
        cursor=_cursor_dict(batch.cursor),
    )


def reconcile_checkpoint_with_journal(store: CheckpointStore, journal_dir: Path = DEFAULT_JOURNAL_DIR) -> dict:
    """Read-only reconciliation when a checkpoint stopped in UNCERTAIN_NEEDS_REVIEW."""
    st = store.state
    if st is None:
        return {"ok": False, "reason": "no_checkpoint_state"}
    if not st.pending_action:
        return {"ok": True, "status": st.status, "pending_action": None, "summary": "No pending action to reconcile."}

    pending = st.pending_action
    base = pending.get("baseline_cursor") or {}
    if not base.get("file"):
        return {"ok": False, "reason": "missing_baseline_cursor", "pending_action": pending}

    cursor = Cursor(
        file=base["file"],
        offset=int(base.get("offset", 0)),
        sequence=int(base.get("sequence", 0)),
        anchor=base.get("anchor"),
    )
    batch = read_events(Path(journal_dir), cursor, max_records=2000)
    kind = pending.get("kind", "")
    interesting = {
        "market_buy": ("MarketBuy",),
        "market_sell": ("MarketSell",),
        "undock": ("Undocked",),
        "dock_request": ("DockingRequested", "DockingGranted", "DockingDenied", "Docked"),
        "hyperspace_jump": ("StartJump", "FSDJump"),
        "service_refuel": ("RefuelAll",),
        "service_repair": ("RepairAll",),
        "service_restock": ("BuyAmmo",),
    }.get(kind, ())
    matched = [
        {"identity": r.identity, "event": r.data.get("event"), "data": r.data}
        for r in batch.records
        if r.data.get("event") in interesting
    ]
    return {
        "ok": True,
        "status": st.status,
        "pending_action": pending,
        "journal_events_after_baseline": matched,
        "landed_in_journal": len(matched) > 0,
        "latest_cursor": _cursor_dict(batch.cursor),
    }


# ---------------------------------------------------------------------------
# 1. Deterministic Offline Virtual Simulator Ports (works on ANY route JSON!)
# ---------------------------------------------------------------------------


class VirtualTradeLoopPorts:
    """Offline deterministic two-system simulator with optional fault injection."""

    def __init__(
        self,
        route: TradeLoopRoute,
        *,
        ship_type: str | None = None,
        cargo_capacity: int | None = None,
        starting_balance: int = 200_000_000,
        fuel_capacity: float = 64.0,
        initial_distance_km: float = 8.9,
        hops_per_leg: int = 2,
        crew_wage_pct: float = 0.0,
        fault: str | None = None,
        fault_on_cycle: int = 1,
        fault_on_leg: int = 0,
        log_cb: Callable[[str], None] | None = None,
    ):
        self.route = route
        self._log_cb = log_cb
        self.logs: list[str] = []
        self.seq = 1
        self.ship_type = (ship_type or (route.ship.ship_type if route.ship.ship_type != "auto" else "panthermkii")).casefold()
        self.cargo_capacity = cargo_capacity or route.ship.cargo_capacity or 1200
        self.balance = starting_balance
        self.fuel_capacity = fuel_capacity
        self.fuel_main = fuel_capacity
        self.hull_pct = 100.0
        self.cargo_items: dict[str, int] = {}
        self.system = route.outbound.origin.system
        self.system_address = route.outbound.origin.system_address
        self.station: str | None = route.outbound.origin.station
        self.market_id: int | None = route.outbound.origin.market_id
        self.docked = True
        self.supercruise = False
        self.mass_locked = False
        self.distance_km = initial_distance_km
        self.speed_mps = 0.0
        self.hops_per_leg = max(1, min(2, hops_per_leg))
        self.crew_wage_pct = crew_wage_pct
        self.fault = fault
        self.fault_on_cycle = fault_on_cycle
        self.fault_on_leg = fault_on_leg
        self.current_cycle = 1
        self.current_leg = 0
        self.halted = False
        self.halt_reason = ""
        self._stop_flag = False
        self._stop_reason = ""

    def _next_event_id(self, name: str) -> str:
        self.seq += 1
        return f"sim.journal:{self.seq}:{name}"

    def _cursor(self) -> dict:
        return {"file": "sim.journal", "offset": self.seq * 128, "sequence": self.seq, "anchor": f"a{self.seq}"}

    def request_stop(self, reason: str = "user_stop") -> None:
        self._stop_flag = True
        self._stop_reason = reason

    def log(self, message: str) -> None:
        self.logs.append(message)
        if self._log_cb:
            self._log_cb(message)

    def should_stop(self) -> tuple[bool, str]:
        return self._stop_flag, self._stop_reason

    def emergency_halt(self, reason: str) -> None:
        self.halted = True
        self.halt_reason = reason
        self.speed_mps = 0.0

    def snapshot(self) -> LiveSnapshot:
        return LiveSnapshot(
            captured_wall=time.time(),
            foreground=True,
            in_main_ship=True,
            docked=self.docked,
            supercruise=self.supercruise,
            mass_locked=self.mass_locked,
            interdicted=(self.fault == "interdiction"),
            in_danger=False,
            overheating=(self.fault == "overheating"),
            gui_focus=0,
            ship_type=self.ship_type,
            ship_id=self.route.ship.ship_id if self.route.ship.ship_id is not None else 7,
            ship_ident=self.route.ship.ship_ident or "SIM-01",
            cargo_capacity=self.cargo_capacity,
            fuel_capacity=self.fuel_capacity,
            fuel_main=self.fuel_main,
            max_fuel_per_jump=6.5,
            hull_pct=self.hull_pct,
            balance=self.balance,
            cargo_count=sum(self.cargo_items.values()),
            cargo_items=dict(self.cargo_items),
            has_mission_or_stolen_cargo=False,
            has_adc=True,
            has_sca=True,
            hud_profile_verified=True,
            hud_profile_name=self.ship_type,
            system=self.system,
            system_address=self.system_address,
            station=self.station,
            market_id=self.market_id,
            cursor=self._cursor(),
        )

    def inspect_services(self, snap: LiveSnapshot) -> dict[str, ServiceQuote]:
        missing_fuel = max(0.0, self.fuel_capacity - self.fuel_main)
        refuel_cost = int(round(missing_fuel * 50)) if missing_fuel >= 0.2 else 0
        return {
            "refuel": ServiceQuote(needed=refuel_cost > 0, cost=refuel_cost, already_full=refuel_cost == 0),
            "repair": ServiceQuote(needed=False, cost=0, already_full=True),
            "restock": ServiceQuote(needed=False, cost=0, already_full=True),
        }

    def perform_service(self, kind: str, max_cost: int, snap: LiveSnapshot) -> ServiceReceipt:
        self.balance -= max_cost
        if kind == "refuel":
            self.fuel_main = self.fuel_capacity
        return ServiceReceipt(
            kind=kind,
            event_id=self._next_event_id(f"Service_{kind}"),
            cost=max_cost,
            balance_after=self.balance,
            fuel_after=self.fuel_main,
            hull_after=self.hull_pct,
            cursor=self._cursor(),
        )

    def open_and_read_market(self, endpoint: StationEndpoint, commodity: str) -> MarketQuote:
        # Pick order prices cleanly from outbound or return leg
        order = self.route.outbound.order if commodity == self.route.outbound.order.commodity else self.route.return_leg.order
        buy_p = order.max_buy_price - min(200, max(0, (order.min_sell_price - order.max_buy_price) // 4))
        sell_p = order.min_sell_price + 150
        if self.fault == "overpriced_buy" and endpoint.same_station(self.route.outbound.origin):
            buy_p = order.max_buy_price + 500
        if self.fault == "low_sell_price" and endpoint.same_station(self.route.outbound.destination):
            sell_p = max(1, order.min_sell_price - 500)
        return MarketQuote(
            market_id=endpoint.market_id,
            station=endpoint.station,
            commodity=commodity,
            buy_price=buy_p,
            sell_price=sell_p,
            stock=50_000,
            demand=50_000,
            cursor=self._cursor(),
        )

    def execute_market_trade(
        self,
        *,
        endpoint: StationEndpoint,
        side: str,
        order: CommodityOrder,
        quantity: int,
        expected_unit_price: int,
        expected_balance: int,
        expected_cargo: int,
        cargo_capacity: int,
        wait_timeout_s: float,
    ) -> TradeReceipt:
        if self.fault == "crash_mid_buy" and side == "buy":
            raise RuntimeError("simulated_crash_after_buy_issued")
        total = quantity * expected_unit_price
        wage = 0
        if side == "buy":
            self.balance -= total
            self.cargo_items[order.commodity] = self.cargo_items.get(order.commodity, 0) + quantity
            ev = "MarketBuy"
        else:
            wage = int(round(total * self.crew_wage_pct))
            self.balance += total - wage
            self.cargo_items.pop(order.commodity, None)
            ev = "MarketSell"
        bad_market = endpoint.market_id + 99 if (self.fault == "wrong_market_receipt" and side == "buy") else endpoint.market_id
        return TradeReceipt(
            side=side,
            event_id=self._next_event_id(ev),
            market_id=bad_market,
            commodity=order.commodity,
            quantity=quantity,
            unit_price=expected_unit_price,
            total=total,
            crew_wage=wage,
            balance_after=self.balance,
            cargo_after=sum(self.cargo_items.values()),
            cursor=self._cursor(),
        )

    def plot_system_route(self, destination: StationEndpoint, max_hops: int) -> RoutePlotReceipt:
        hops = min(self.hops_per_leg, max_hops)
        if hops == 1:
            systems = (self.system, destination.system)
        else:
            systems = (self.system, f"Midway Sector {self.seq}", destination.system)
        return RoutePlotReceipt(
            route_systems=systems,
            hops=hops,
            nav_route_event_id=self._next_event_id("NavRoute"),
            fsd_target_event_id=self._next_event_id("FSDTarget"),
            cursor=self._cursor(),
        )

    def _clear_mass_lock(self, ap, *, timeout_s: float = 45.0) -> LiveSnapshot:
        """Actively clear station mass-lock (periodic SetSpeed75 until !mass_locked -> SetSpeedZero)."""
        from EDAP_data import FlagsLandingGearDown
        started = time.monotonic()
        last_cmd = 0.0
        sent_any = False
        start_hull = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False).hull_pct
        try:
            while time.monotonic() - started < timeout_s:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_clearing_masslock: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt("game_foreground_lost_clearing_masslock", status="STOPPED")
                cur = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                # Ignore benign station-zone proximity/speeding FlagsIsInDanger; halt on real hazards only.
                if cur.interdicted or cur.overheating or cur.hull_pct < start_hull - 0.5:
                    raise LoopHalt("real_hazard_clearing_masslock", status="BLOCKED")
                if not cur.docked and not cur.mass_locked:
                    if sent_any:
                        ap.keys.send("SetSpeedZero", repeat=2)
                        ap.speed_demand = None
                    return cur
                st_raw = _read_stable_json(self.journal_dir / "Status.json")
                if bool(int(st_raw.get("Flags", 0)) & FlagsLandingGearDown):
                    raise LoopHalt("landing_gear_still_down_in_masslock")
                now = time.monotonic()
                if now - last_cmd >= 3.0:
                    if not sent_any:
                        self.log("Clearing station mass-lock: SetSpeed75 until mass-lock clears...")
                    ap.keys.send("SetSpeed75", hold=0.15)
                    sent_any = True
                    last_cmd = now
                time.sleep(0.25)
            raise LoopHalt("masslock_clear_boost_timeout", status="UNCERTAIN_NEEDS_REVIEW")
        finally:
            if sent_any:
                try:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    ap.speed_demand = None
                except Exception:
                    pass

    def request_undock_and_clear(self, origin: StationEndpoint, queue_timeout_s: int) -> UndockReceipt:
        self.docked = False
        self.station = None
        self.market_id = None
        self.mass_locked = False
        return UndockReceipt(
            event_id=self._next_event_id("Undocked"),
            station=origin.station,
            market_id=origin.market_id,
            cursor=self._cursor(),
        )

    def align_and_jump(self, next_system: str, jump_timeout_s: int) -> JumpReceipt:
        used = 3.2
        self.fuel_main = max(0.0, self.fuel_main - used)
        self.system = next_system
        if next_system.casefold() == self.route.outbound.destination.system.casefold():
            self.system_address = self.route.outbound.destination.system_address
        elif next_system.casefold() == self.route.outbound.origin.system.casefold():
            self.system_address = self.route.outbound.origin.system_address
        else:
            self.system_address = 999_000_000 + self.seq
        self.supercruise = True
        return JumpReceipt(
            event_id=self._next_event_id("FSDJump"),
            target_system=next_system,
            target_address=self.system_address,
            fuel_used=used,
            fuel_after=self.fuel_main,
            cursor=self._cursor(),
        )

    def clear_star_after_jump(self) -> None:
        self.fuel_main = max(0.0, self.fuel_main - 0.05)

    def select_and_approach_station(
        self,
        destination: StationEndpoint,
        *,
        use_sca: bool,
        timeout_s: int,
        allow_occlusion_bypass: bool,
    ) -> StationExitReceipt:
        if self.fault == "planet_occlusion":
            raise LoopHalt("sc_approach_stopped: dashed/occluded station marker")
        self.supercruise = False
        self.distance_km = 8.9  # realistic >7.5 km SC exit!
        self.speed_mps = 0.0
        return StationExitReceipt(
            drop_event_id=self._next_event_id("SupercruiseDestinationDrop"),
            exit_event_id=self._next_event_id("SupercruiseExit"),
            system=destination.system,
            system_address=destination.system_address,
            station=destination.station,
            market_id=destination.market_id,
            body_id=destination.body_id or 21,
            cursor=self._cursor(),
        )

    def read_normal_range(self, destination: StationEndpoint, *, require_settled_pair: bool) -> NormalRangeReading:
        return NormalRangeReading(
            distance_km=self.distance_km,
            speed_mps=self.speed_mps,
            verified=True,
            settled_pair=require_settled_pair and self.speed_mps <= 1.0,
        )

    def bounded_approach_step(self, destination: StationEndpoint, current_distance_km: float, target_km: float) -> NormalRangeReading:
        if self.fault == "approach_stalled":
            return NormalRangeReading(distance_km=current_distance_km, speed_mps=0.0, verified=True, settled_pair=False)
        self.distance_km = max(target_km, round(current_distance_km - 1.2, 2))
        self.speed_mps = 0.0
        return NormalRangeReading(distance_km=self.distance_km, speed_mps=0.0, verified=True, settled_pair=False)

    def request_docking_and_wait(self, destination: StationEndpoint, queue_timeout_s: int) -> DockReceipt:
        if self.fault == "dock_denied":
            raise LoopHalt("DockingDenied: Distance or NoSpace")
        self.docked = True
        self.station = destination.station
        self.market_id = destination.market_id
        return DockReceipt(
            request_event_id=self._next_event_id("DockingRequested"),
            grant_event_id=self._next_event_id("DockingGranted"),
            docked_event_id=self._next_event_id("Docked"),
            landing_pad=12,
            station=destination.station,
            market_id=destination.market_id,
            cursor=self._cursor(),
        )


# ---------------------------------------------------------------------------
# 2. Live Windows / EDAPGui Runtime Ports
# ---------------------------------------------------------------------------


class LiveTradeLoopPorts:
    """Production Windows/EDAPGui port adapter for TradeLoopEngine.

    Integrates:
    - Universal ship HUD/RPY profile (ship_hud_runtime)
    - Bounded stable Status/Journal reads (trade_snapshot_adapter)
    - Guarded SC approach & native SCA (sc_approach_guard)
    - Bounded controlled >7.5 km -> <=7.5 km approach + Contacts OCR + ADC (night_docking_guard)
    - Exact market OCR verification + journal reconciliation
    - Instant emergency stop hotkey & operator stop event
    """

    def __init__(
        self,
        route: TradeLoopRoute,
        *,
        journal_dir: Path = DEFAULT_JOURNAL_DIR,
        profiles_path: Path | None = None,
        stop_event: threading.Event | None = None,
        log_cb: Callable[[str], None] | None = None,
        run_dir: Path | None = None,
    ):
        self.route = route
        self.journal_dir = Path(journal_dir)
        self.profiles_path = profiles_path
        self.stop_event = stop_event or threading.Event()
        self._stop_reason = ""
        self._log_cb = log_cb
        self.run_dir = Path(run_dir) if run_dir is not None else None
        self._ap = None
        self._ocr_model = None
        self._rt_models = None
        self._hotkey_registered = False
        self._setup_emergency_hotkey()

    def _setup_emergency_hotkey(self) -> None:
        key = (self.route.safety.emergency_stop_hotkey or "end").strip()
        try:
            import keyboard
            keyboard.add_hotkey(key, lambda: self.trigger_stop(f"hotkey:{key}"))
            self._hotkey_registered = True
        except Exception:
            self._hotkey_registered = False

    def close(self) -> None:
        if self._hotkey_registered:
            try:
                import keyboard
                keyboard.remove_hotkey(self.route.safety.emergency_stop_hotkey or "end")
            except Exception:
                pass
            self._hotkey_registered = False
        if self._ap is not None:
            try:
                self._ap.keys.release_all_keys()
            except Exception:
                pass
            try:
                self._ap.quit()
            except Exception:
                pass
            self._ap = None

    def trigger_stop(self, reason: str = "gui_stop") -> None:
        self._stop_reason = reason
        self.stop_event.set()

    def log(self, message: str) -> None:
        if self._log_cb:
            self._log_cb(message)

    def should_stop(self) -> tuple[bool, str]:
        if self.stop_event.is_set():
            return True, self._stop_reason or "stop_requested"
        return False, ""

    def _ensure_ap(self):
        if self._ap is None:
            from ED_AP import EDAutopilot
            # do_thread=False: trade_loop_engine owns execution sequentially; never let
            # EDAutopilot's background engine_loop race on fsd_assist_enabled/sc_assist_enabled.
            self._ap = EDAutopilot(
                cb=lambda kind, msg=None: self.log(f"[EDAP] {msg}") if msg else None,
                do_thread=False,
            )
            # Never steal focus automatically; require foreground Elite Dangerous.
            self._ap.keys.activate_window = False
            # Enable smooth bounded realtime alignment for live jumps/approaches.
            self._ap.config["RealtimeAlignment"] = True
            self._ap.config["RealtimeSmooth"] = True
            self._ap.config["RealtimeAlignmentTestOnly"] = False
            self._ap.config["AutoTuneRPYRates"] = False
        return self._ap

    def _ensure_ocr(self):
        if self._ocr_model is None:
            from paddleocr import TextRecognition
            model_dir = Path.home() / ".paddlex/official_models/cyrillic_PP-OCRv5_mobile_rec"
            if not model_dir.is_dir():
                raise LoopHalt(f"local_ocr_model_missing: {model_dir}")
            self._ocr_model = TextRecognition(
                model_name="cyrillic_PP-OCRv5_mobile_rec",
                model_dir=str(model_dir),
                enable_mkldnn=True,
            )
        return self._ocr_model

    def _ocr_batch(self, crops):
        model = self._ensure_ocr()
        try:
            preds = list(model.predict(crops))
            return [shr.TextObs(str(p["rec_text"]), float(p["rec_score"])) for p in preds]
        except Exception:
            return None

    def _capture_bgr(self):
        import cv2
        from game_hud_diagnostic import live_frame, validate_window, windows_reader
        w = windows_reader()
        validate_window(w)
        img, captured_at, w2 = live_frame()
        if w != w2:
            raise LoopHalt("game_window_changed_during_capture", status="STOPPED")
        bgr = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR) if img.shape[2] == 4 else img
        return bgr, captured_at

    def emergency_halt(self, reason: str) -> None:
        self.log(f"[EMERGENCY HALT] {reason}")
        if self.run_dir is not None:
            try:
                import cv2
                bgr, _ = self._capture_bgr()
                out_png = self.run_dir / "halt_frame.png"
                cv2.imwrite(str(out_png), bgr)
                self.log(f"[DIAG] Saved halt screenshot: {out_png}")
            except Exception:
                pass
        if self._ap is not None:
            try:
                self._ap.keys.release_all_keys()
            except Exception:
                pass
            _, fg = _find_game_window()
            if fg:
                try:
                    snap = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                    if not snap.docked and snap.in_main_ship:
                        self._ap.keys.send("SetSpeedZero", repeat=2)
                except Exception:
                    pass

    def snapshot(self) -> LiveSnapshot:
        return read_live_game_snapshot(
            self.journal_dir,
            profiles_path=self.profiles_path,
            require_fresh_status=True,
            max_status_age_s=self.route.limits.max_status_age_s,
        )

    def _wait_journal_event(self, baseline_cursor: dict, event_names: tuple[str, ...], timeout_s: float):
        cursor = Cursor(
            file=baseline_cursor["file"],
            offset=int(baseline_cursor["offset"]),
            sequence=int(baseline_cursor["sequence"]),
            anchor=baseline_cursor.get("anchor"),
        )
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_while_waiting_journal: {why}", status="STOPPED")
            batch = read_events(self.journal_dir, cursor, max_records=500)
            if not batch.capped and not batch.pending_line and batch.cursor.file == cursor.file:
                for rec in batch.records:
                    if rec.data.get("event") in event_names:
                        return rec, batch.cursor
                cursor = batch.cursor
            time.sleep(0.2)
        raise LoopHalt(f"journal_timeout_waiting_for_{event_names}", status="UNCERTAIN_NEEDS_REVIEW")

    def _focus_service_tile(self, ap, snap: LiveSnapshot, tile_idx: int, kind: str) -> dict | None:
        """Deterministically navigate docked quick menu to quick-service tile (0=refuel, 1=repair, 2=restock).

        Handles both orange active tiles and bright white/blue-gray disabled (already-full) tiles.
        """
        for attempt in range(6):
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_during_service_check: {why}", status="STOPPED")
            bgr, _ = self._capture_bgr()
            qm = shr.inspect_quick_menu(
                bgr, self._ocr_batch, snap.ship_type, expected_station=snap.station, profiles_path=self.profiles_path
            )
            if not qm["verified"]:
                ap.keys.send("UI_Back")
                time.sleep(0.25)
                continue

            tip = qm.get("tooltip") or {}
            parsed = shr.parse_service_tooltip(kind, str(tip.get("text", "")), float(tip.get("confidence", 0.0)))
            if qm["selected_tile"] == tile_idx or (qm["selected_row"] is None and parsed["recognized"]):
                return qm

            if qm["selected_row"] is not None:
                # Currently on rows (Службы космопорта / Автозапуск / Высадиться): move up onto tiles row,
                # anchor left to tile 0, then step right to tile_idx.
                if qm["selected_row"] > 0:
                    ap.keys.send("UI_Up", repeat=qm["selected_row"])
                    time.sleep(0.2)
                ap.keys.send("UI_Up")
                time.sleep(0.22)
                ap.keys.send("UI_Left", repeat=3)
                time.sleep(0.22)
                if tile_idx > 0:
                    ap.keys.send("UI_Right", repeat=tile_idx)
                    time.sleep(0.22)
            elif qm["selected_tile"] is not None:
                delta = tile_idx - qm["selected_tile"]
                if delta > 0:
                    ap.keys.send("UI_Right", repeat=delta)
                elif delta < 0:
                    ap.keys.send("UI_Left", repeat=-delta)
                time.sleep(0.22)
            else:
                # Unknown focus on tiles row: re-anchor cleanly at tile 0 then step right to tile_idx
                ap.keys.send("UI_Left", repeat=3)
                time.sleep(0.22)
                if tile_idx > 0:
                    ap.keys.send("UI_Right", repeat=tile_idx)
                    time.sleep(0.22)
        return None

    def inspect_services(self, snap: LiveSnapshot) -> dict[str, ServiceQuote]:
        """Inspect all three quick-service tiles (refuel, repair, restock) via live tooltip OCR."""
        ap = self._ensure_ap()
        quotes: dict[str, ServiceQuote] = {}
        need_fuel_tel = snap.fuel_main < (snap.fuel_capacity - 0.15)
        need_repair_tel = snap.hull_pct < 99.9

        for kind, tile_idx in (("refuel", 0), ("repair", 1), ("restock", 2)):
            qm = self._focus_service_tile(ap, snap, tile_idx, kind)
            if qm is not None:
                tip = qm.get("tooltip") or {}
                parsed = shr.parse_service_tooltip(kind, str(tip.get("text", "")), float(tip.get("confidence", 0.0)))
                if parsed["recognized"]:
                    quotes[kind] = ServiceQuote(
                        needed=bool(parsed["needed"]),
                        cost=int(parsed["cost"] or 0),
                        already_full=bool(parsed["already_full"]),
                    )
                    continue
            # Fallback to telemetry when tooltip OCR wasn't decisive (never blind-click restock)
            if kind == "refuel" and need_fuel_tel:
                est = max(50, int(math.ceil((snap.fuel_capacity - snap.fuel_main) * 60)))
                quotes[kind] = ServiceQuote(needed=True, cost=est, already_full=False)
            elif kind == "repair" and need_repair_tel:
                quotes[kind] = ServiceQuote(
                    needed=True,
                    cost=min(50_000, self.route.limits.service_budget_per_dock),
                    already_full=False,
                )
            else:
                quotes[kind] = ServiceQuote(needed=False, cost=0, already_full=True)

        # Return cursor cleanly down to row 0 ('Службы космопорта')
        ap.keys.send("UI_Down")
        time.sleep(0.2)
        return quotes

    def perform_service(self, kind: str, max_cost: int, snap: LiveSnapshot) -> ServiceReceipt:
        ap = self._ensure_ap()
        tile_idx = {"refuel": 0, "repair": 1, "restock": 2}[kind]
        event_name = {"refuel": "RefuelAll", "repair": "RepairAll", "restock": "BuyAmmo"}[kind]

        qm = self._focus_service_tile(ap, snap, tile_idx, kind)
        if qm is None:
            raise LoopHalt(f"failed_to_focus_service_tile_{kind}")
        tip = qm.get("tooltip") or {}
        parsed = shr.parse_service_tooltip(kind, str(tip.get("text", "")), float(tip.get("confidence", 0.0)))
        if not parsed["recognized"] or not parsed["needed"]:
            raise LoopHalt(f"service_tile_{kind}_not_confirmed_needed(tip={tip})")
        if int(parsed["cost"]) > max_cost + 1:
            raise LoopHalt(f"service_tile_{kind}_cost_changed({parsed['cost']} > {max_cost})")

        # Single confirmed click
        ap.keys.send("UI_Select")
        rec, new_cursor = self._wait_journal_event(snap.cursor, (event_name,), timeout_s=12.0)
        cost = int(rec.data.get("Cost", 0))
        expected_bal = snap.balance - cost
        # Elite Dangerous updates Status.json Balance 1-2s after RefuelAll/RepairAll/BuyAmmo
        deadline = time.monotonic() + 4.5
        after = self.snapshot()
        while time.monotonic() < deadline:
            after = self.snapshot()
            if abs(after.balance - expected_bal) <= 1:
                break
            time.sleep(0.25)
        return ServiceReceipt(
            kind=kind,
            event_id=rec.identity,
            cost=cost,
            balance_after=after.balance,
            fuel_after=after.fuel_main,
            hull_after=after.hull_pct,
            cursor=_cursor_dict(new_cursor),
        )

    def open_and_read_market(self, endpoint: StationEndpoint, commodity: str) -> MarketQuote:
        ap = self._ensure_ap()
        snap = self.snapshot()
        if snap.gui_focus != 5:
            # Open Station Services -> Commodities Market using EDAP station menu helpers
            if not ap.stn_svcs_in_ship.goto_commodities_market():
                raise LoopHalt(f"failed_to_open_commodities_market_at_{endpoint.station}")
            time.sleep(1.0)
        market_path = self.journal_dir / "Market.json"
        market = _read_stable_json(market_path)
        if int(market.get("MarketID", 0)) != endpoint.market_id:
            raise LoopHalt(f"market_json_id_mismatch({market.get('MarketID')} != {endpoint.market_id})")
        items = market.get("Items") or []
        canon_key = f"${commodity}_name;"
        match = next(
            (
                it for it in items
                if str(it.get("Name", "")).casefold() in (commodity.casefold(), canon_key.casefold())
            ),
            None,
        )
        if not match:
            raise LoopHalt(f"commodity_not_listed_in_market: {commodity}")
        snap2 = self.snapshot()
        return MarketQuote(
            market_id=int(market["MarketID"]),
            station=str(market.get("StationName", endpoint.station)),
            commodity=commodity,
            buy_price=int(match.get("BuyPrice", 0)),
            sell_price=int(match.get("SellPrice", 0)),
            stock=int(match.get("Stock", 0)),
            demand=int(match.get("Demand", 0)),
            cursor=snap2.cursor,
        )

    def execute_market_trade(
        self,
        *,
        endpoint: StationEndpoint,
        side: str,
        order: CommodityOrder,
        quantity: int,
        expected_unit_price: int,
        expected_balance: int,
        expected_cargo: int,
        cargo_capacity: int,
        wait_timeout_s: float,
    ) -> TradeReceipt:
        ap = self._ensure_ap()
        snap = self.snapshot()
        mkt = ap.stn_svcs_in_ship.commodities_market

        # Select buy/sell tab and locate commodity row index from Market.json
        if side == "buy":
            mkt.select_buy(ap.keys)
            mkt.market_parser.get_market_data()
            items = mkt.market_parser.get_buyable_items() or []
        else:
            mkt.select_sell(ap.keys)
            mkt.market_parser.get_market_data()
            raw_items = (mkt.market_parser.current_data or {}).get("Items") or []
            items = [it for it in raw_items if it.get("Name", "").strip("$").replace("_name;", "").casefold() in snap.cargo_items]

        row_idx = -1
        for i, item in enumerate(items):
            canon = str(item.get("Name", "")).strip("$").replace("_name;", "").casefold()
            loc = str(item.get("Name_Localised", "")).casefold()
            if canon == order.commodity.casefold() or loc == order.display_name.casefold():
                row_idx = i
                break
        if row_idx < 0:
            raise LoopHalt(f"commodity_row_not_found_in_market_list({order.commodity}/{order.display_name})")

        # Scroll to top of list, move to exact row index, and open dialog (NO final confirm yet!)
        ap.keys.send("UI_Up", hold=4.0)
        time.sleep(0.5)
        if row_idx > 0:
            ap.keys.send("UI_Down", hold=0.05, repeat=row_idx)
            time.sleep(0.4)
        ap.keys.send("UI_Select")
        time.sleep(0.45)

        # Adjust quantity up to target_quantity with OCR verification on every step
        for _ in range(18):
            bgr, _ = self._capture_bgr()
            obs = shr.inspect_market_modal(
                bgr,
                self._ocr_batch,
                ship_type=snap.ship_type,
                side=side,
                expected_station=endpoint.station,
                expected_commodity_label=order.display_name,
                expected_unit_price=expected_unit_price,
                expected_balance=expected_balance,
                expected_cargo_count=expected_cargo,
                cargo_capacity=cargo_capacity,
                profiles_path=self.profiles_path,
            )
            if not obs["verified"]:
                ev_txt = {k: (v["text"], round(v["confidence"], 2)) for k, v in (obs.get("evidence") or {}).items()}
                raise LoopHalt(f"market_modal_verification_failed: {obs['reason']} | ocr={ev_txt}")
            if obs["quantity"] == quantity:
                if obs["focus"] == "quantity":
                    ap.keys.send("UI_Down")
                    time.sleep(0.25)
                    continue
                break
            if side == "buy" and obs["quantity"] < quantity and obs["focus"] == "quantity":
                remaining = quantity - obs["quantity"]
                if obs.get("quantity_max") == quantity and remaining > 100:
                    # Filling to hard game cap: continuous hold lets Elite's UI ramp straight to max without overshooting.
                    hold_s = 4.5
                else:
                    hold_s = 1.5 if remaining > 50 else (0.5 if remaining > 10 else 0.12)
                ap.keys.send("UI_Right", hold=hold_s)
                time.sleep(0.25)
            else:
                raise LoopHalt(f"unexpected_modal_quantity({obs['quantity']} vs {quantity})")
        else:
            raise LoopHalt("market_modal_quantity_steps_exceeded")

        # Final pre-submit verification immediately before single UI_Select
        bgr, _ = self._capture_bgr()
        final_obs = shr.inspect_market_modal(
            bgr,
            self._ocr_batch,
            ship_type=snap.ship_type,
            side=side,
            expected_station=endpoint.station,
            expected_commodity_label=order.display_name,
            expected_unit_price=expected_unit_price,
            expected_balance=expected_balance,
            expected_cargo_count=expected_cargo,
            cargo_capacity=cargo_capacity,
            profiles_path=self.profiles_path,
        )
        if not (final_obs["verified"] and final_obs["focus"] == "action" and final_obs["quantity"] == quantity):
            raise LoopHalt(f"final_modal_check_failed: {final_obs['reason']}")

        # SINGLE authoritative submit
        ap.keys.send("UI_Select")
        ev_name = "MarketBuy" if side == "buy" else "MarketSell"
        rec, new_cursor = self._wait_journal_event(snap.cursor, (ev_name,), timeout_s=wait_timeout_s)
        d = rec.data
        unit_p = int(d.get("BuyPrice" if side == "buy" else "SellPrice", 0))
        cnt = int(d.get("Count", 0))
        total = int(d.get("TotalCost" if side == "buy" else "TotalSale", cnt * unit_p))
        # Wait for BOTH Cargo.json and Status.json Balance to reflect post-trade state
        deadline = time.monotonic() + 5.5
        after = self.snapshot()
        expected_after_cargo = expected_cargo + cnt if side == "buy" else expected_cargo - cnt
        while time.monotonic() < deadline:
            after = self.snapshot()
            cargo_ready = after.cargo_count == expected_after_cargo
            if total == 0:
                bal_ready = True
            elif side == "buy":
                bal_ready = after.balance == (expected_balance - total)
            else:
                bal_ready = after.balance > expected_balance
            if cargo_ready and bal_ready:
                break
            time.sleep(0.25)

        crew_wage = max(0, (expected_balance + total) - after.balance) if side == "sell" else 0
        # Return cleanly to docked cockpit quick menu and confirm GuiFocus == 0
        ap.keys.send("UI_Back", repeat=3, repeat_delay=0.3)
        back_deadline = time.monotonic() + 3.5
        while time.monotonic() < back_deadline:
            st_b = _read_stable_json(self.journal_dir / "Status.json")
            if int(st_b.get("GuiFocus", 0)) == 0:
                break
            time.sleep(0.2)
        return TradeReceipt(
            side=side,
            event_id=rec.identity,
            market_id=int(d.get("MarketID", 0)),
            commodity=str(d.get("Type", "")).casefold(),
            quantity=cnt,
            unit_price=unit_p,
            total=total,
            crew_wage=crew_wage,
            balance_after=after.balance,
            cargo_after=after.cargo_count,
            cursor=_cursor_dict(new_cursor),
        )

    def _type_latin_in_game_window(self, ap, text: str) -> None:
        """Type ASCII/Latin system name via hardware scan codes after switching game HKL to EN-US.

        Always restores the game window's previous keyboard layout (e.g. Russian) in finally.
        """
        import ctypes
        from map_text_route_adapter import BACKSPACE, EN_US, SCANS

        clean = text.strip().casefold()
        if not clean or any(ch not in SCANS for ch in clean):
            raise LoopHalt(f"unsupported_system_name_characters: {text!r}")

        hwnd, fg = _find_game_window()
        if not hwnd or not fg:
            raise LoopHalt("game_foreground_lost_before_galaxy_search", status="STOPPED")

        user32 = ctypes.windll.user32
        user32.GetKeyboardLayout.restype = ctypes.c_void_p
        user32.LoadKeyboardLayoutW.restype = ctypes.c_void_p
        pid = ctypes.c_ulong(0)
        tid = int(user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid)))
        orig_hkl = int(user32.GetKeyboardLayout(tid) or 0)
        switched = False
        WM_INPUTLANGCHANGEREQUEST = 0x0050

        try:
            if (orig_hkl & 0xFFFF) != 0x0409:
                en_hkl = int(user32.LoadKeyboardLayoutW("00000409", 0) or EN_US)
                user32.PostMessageW(ctypes.c_void_p(hwnd), WM_INPUTLANGCHANGEREQUEST, 0, ctypes.c_void_p(en_hkl))
                switched = True
                until = time.monotonic() + 1.5
                while time.monotonic() < until:
                    cur = int(user32.GetKeyboardLayout(tid) or 0)
                    if (cur & 0xFFFF) == 0x0409:
                        break
                    time.sleep(0.05)
                else:
                    raise LoopHalt("failed_to_switch_game_layout_to_EN_US")

            # Clear any leftover text in the Galaxy Map search field
            ap.keys.send_key("Down", BACKSPACE)
            time.sleep(1.2)
            ap.keys.send_key("Up", BACKSPACE)
            time.sleep(0.1)

            for ch in clean:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_while_typing_system: {why}", status="STOPPED")
                scan = SCANS[ch]
                ap.keys.send_key("Down", scan)
                time.sleep(0.055)
                ap.keys.send_key("Up", scan)
                time.sleep(0.045)
        finally:
            if switched and orig_hkl:
                try:
                    cur = int(user32.GetKeyboardLayout(tid) or 0)
                    if (cur & 0xFFFF) == 0x0409:
                        user32.PostMessageW(ctypes.c_void_p(hwnd), WM_INPUTLANGCHANGEREQUEST, 0, ctypes.c_void_p(orig_hkl))
                except Exception:
                    pass

    def plot_system_route(self, destination: StationEndpoint, max_hops: int) -> RoutePlotReceipt:
        ap = self._ensure_ap()
        snap = self.snapshot()
        nav_route_path = self.journal_dir / "NavRoute.json"

        def _read_nav_systems() -> tuple[str, ...]:
            if not nav_route_path.is_file():
                return ()
            nr = _read_stable_json(nav_route_path)
            return tuple(str(r.get("StarSystem", "")) for r in nr.get("Route", []) if isinstance(r, dict))

        existing = _read_nav_systems()
        if (
            len(existing) >= 2
            and existing[0].casefold() == snap.system.casefold()
            and existing[-1].casefold() == destination.system.casefold()
            and len(existing) - 1 <= max_hops
        ):
            return RoutePlotReceipt(
                route_systems=existing,
                hops=len(existing) - 1,
                nav_route_event_id="existing_navroute",
                fsd_target_event_id="existing_target",
                cursor=snap.cursor,
            )

        if not ap.galaxy_map.goto_galaxy_map():
            raise LoopHalt(f"failed_to_open_galaxy_map_for_{destination.system}")

        # Focus search box and enter Latin destination name safely regardless of Russian Windows layout
        ap.keys.send("UI_Up")
        time.sleep(0.1)
        ap.keys.send("UI_Select")
        time.sleep(0.15)
        self._type_latin_in_game_window(ap, destination.system)
        time.sleep(0.1)

        # Exit search box -> select search match button (>|) -> focus map -> plot route
        ap.keys.send_key("Down", 28)  # Enter
        time.sleep(0.05)
        ap.keys.send_key("Up", 28)
        time.sleep(0.1)
        ap.keys.send("UI_Down")
        time.sleep(0.08)
        ap.keys.send("UI_Up")
        time.sleep(0.08)
        ap.keys.send("UI_Right")  # to >| search button
        time.sleep(0.1)

        plot_ok = False
        target_cf = destination.system.casefold()
        for attempt in range(3):
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_during_galaxy_plot: {why}", status="STOPPED")
            ap.keys.send("UI_Select")  # jump to matched system
            time.sleep(0.75)
            ap.keys.send("CamZoomIn")  # move focus onto map
            time.sleep(0.5)
            ap.keys.send("UI_Select", hold=0.9)  # hold to plot route
            # Bounded wait (10s per attempt) instead of EDGalaxyMap's infinite while loop
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_waiting_navroute: {why}", status="STOPPED")
                systems = _read_nav_systems()
                if systems and systems[-1].casefold() == target_cf:
                    plot_ok = True
                    break
                time.sleep(0.25)
            if plot_ok:
                break
            ap.keys.send("UI_Up")
            time.sleep(0.2)

        # Close Galaxy Map cleanly
        ap.keys.send("GalaxyMapOpen")
        time.sleep(0.8)
        if not plot_ok:
            raise LoopHalt(f"galaxy_map_route_plot_timeout_for_{destination.system}")

        systems = _read_nav_systems()
        try:
            rec, new_cursor = self._wait_journal_event(snap.cursor, ("NavRoute",), timeout_s=5.0)
            ev_id = rec.identity
            cur_out = _cursor_dict(new_cursor)
        except LoopHalt:
            ev_id = "navroute_file_verified"
            cur_out = self.snapshot().cursor

        if not systems or systems[-1].casefold() != target_cf:
            raise LoopHalt(f"plotted_navroute_mismatch: {systems}")
        return RoutePlotReceipt(
            route_systems=systems,
            hops=len(systems) - 1,
            nav_route_event_id=ev_id,
            fsd_target_event_id=ev_id,
            cursor=cur_out,
        )

    def _clear_mass_lock(self, ap, *, timeout_s: float = 45.0) -> LiveSnapshot:
        """Actively clear station mass-lock (periodic SetSpeed75 until !mass_locked -> SetSpeedZero)."""
        from EDAP_data import FlagsLandingGearDown
        started = time.monotonic()
        last_cmd = 0.0
        sent_any = False
        start_hull = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False).hull_pct
        try:
            while time.monotonic() - started < timeout_s:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_clearing_masslock: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt("game_foreground_lost_clearing_masslock", status="STOPPED")
                cur = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                # Ignore benign station-zone proximity/speeding FlagsIsInDanger; halt on real hazards only.
                if cur.interdicted or cur.overheating or cur.hull_pct < start_hull - 0.5:
                    raise LoopHalt("real_hazard_clearing_masslock", status="BLOCKED")
                if not cur.docked and not cur.mass_locked:
                    if sent_any:
                        ap.keys.send("SetSpeedZero", repeat=2)
                        ap.speed_demand = None
                    return cur
                st_raw = _read_stable_json(self.journal_dir / "Status.json")
                if bool(int(st_raw.get("Flags", 0)) & FlagsLandingGearDown):
                    raise LoopHalt("landing_gear_still_down_in_masslock")
                now = time.monotonic()
                if now - last_cmd >= 3.0:
                    if not sent_any:
                        self.log("Clearing station mass-lock: SetSpeed75 until mass-lock clears...")
                    ap.keys.send("SetSpeed75", hold=0.15)
                    sent_any = True
                    last_cmd = now
                time.sleep(0.25)
            raise LoopHalt("masslock_clear_boost_timeout", status="UNCERTAIN_NEEDS_REVIEW")
        finally:
            if sent_any:
                try:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    ap.speed_demand = None
                except Exception:
                    pass

    def request_undock_and_clear(self, origin: StationEndpoint, queue_timeout_s: int) -> UndockReceipt:
        ap = self._ensure_ap()
        snap = self.snapshot()
        # Focus row 1 ('Автозапуск') in docked quick menu with OCR verification
        last_reason = ""
        for _ in range(6):
            bgr, _ = self._capture_bgr()
            qm = shr.inspect_quick_menu(bgr, self._ocr_batch, snap.ship_type, expected_station=origin.station, profiles_path=self.profiles_path)
            if not qm["verified"]:
                last_reason = f"{qm['reason']} (station={qm.get('station_text')!r})"
                ap.keys.send("UI_Back")
                time.sleep(0.3)
                continue
            if qm["selected_row"] == 1:
                break
            ap.keys.send("UI_Down" if (qm["selected_row"] or 0) < 1 else "UI_Up")
            time.sleep(0.25)
        else:
            raise LoopHalt(f"failed_to_focus_autolaunch_row: {last_reason}")

        ap.keys.send("UI_Select")
        rec, new_cursor = self._wait_journal_event(snap.cursor, ("Undocked",), timeout_s=float(queue_timeout_s))
        # Wait for native ADC auto-launch to exit the station, then actively clear
        # any residual station mass-lock (e.g. Coriolis releases at ~3-4.8 km < 5.0 km).
        from EDAP_data import FlagsLandingGearDown
        deadline = time.monotonic() + float(queue_timeout_s)
        undock_mono = time.monotonic()
        saw_dc_music = False
        adc_done = False
        cur_cursor = new_cursor
        while time.monotonic() < deadline:
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_during_undock: {why}", status="STOPPED")

            tail = read_events(self.journal_dir, cur_cursor, max_records=200)
            if not tail.capped and not tail.pending_line and tail.cursor.file == cur_cursor.file:
                for ev in tail.records:
                    if ev.data.get("event") == "Music":
                        track = ev.data.get("MusicTrack")
                        if track == "DockingComputer":
                            saw_dc_music = True
                        elif saw_dc_music and track != "DockingComputer":
                            adc_done = True
                cur_cursor = tail.cursor

            cur = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
            if not cur.docked and not cur.mass_locked:
                ap.set_throttle_0()
                return UndockReceipt(
                    event_id=rec.identity,
                    station=str(rec.data.get("StationName", origin.station)),
                    market_id=int(rec.data.get("MarketID", origin.market_id)),
                    cursor=cur.cursor,
                )

            if not cur.docked and cur.mass_locked:
                st_raw = _read_stable_json(self.journal_dir / "Status.json")
                gear_down = bool(int(st_raw.get("Flags", 0)) & FlagsLandingGearDown)
                if not gear_down and (adc_done or (time.monotonic() - undock_mono >= 50.0)):
                    cleared = self._clear_mass_lock(ap, timeout_s=45.0)
                    return UndockReceipt(
                        event_id=rec.identity,
                        station=str(rec.data.get("StationName", origin.station)),
                        market_id=int(rec.data.get("MarketID", origin.market_id)),
                        cursor=cleared.cursor,
                    )
            time.sleep(0.5)
        raise LoopHalt("undock_masslock_clear_timeout", status="UNCERTAIN_NEEDS_REVIEW")

    def _hold_key_guarded(self, ap, key_name: str, duration_s: float) -> None:
        """Hold a flight control key for bounded duration, checking stop & foreground continuously."""
        end = time.monotonic() + max(0.1, float(duration_s))
        ap.keys.send(key_name, state=1)
        try:
            while time.monotonic() < end:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_{key_name}: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt(f"game_foreground_lost_during_{key_name}", status="STOPPED")
                time.sleep(0.08)
        finally:
            ap.keys.send(key_name, state=0)

    def _bypass_obscured_jump_target(
        self,
        ap,
        snap: LiveSnapshot,
        *,
        attempt: int,
        leg_seconds: float,
    ) -> LiveSnapshot:
        """Safely bypass a planet/body obscuring the hyperspace target via Supercruise."""
        from EDAP_data import FlagsFsdCharging, FlagsHasLatLong, FlagsSupercruise

        st_raw = _read_stable_json(self.journal_dir / "Status.json")
        in_sc = bool(int(st_raw.get("Flags", 0)) & FlagsSupercruise)
        rpy = shr.resolve_rpy_profile(snap.ship_type)
        pitch_rate = rpy.pitch_50

        ap.keys.send("SetSpeedZero", repeat=2)
        ap.speed_demand = None
        time.sleep(0.4)

        # Pitch UP ~75 deg away from the obscuring planet before accelerating / entering Supercruise.
        pitch_s = min(4.5, max(1.6, 75.0 / max(10.0, float(pitch_rate))))
        self.log(
            f"Occlusion bypass {attempt + 1}/4: pitching up {pitch_s:.1f}s away from planet"
            + (" (already in Supercruise)" if in_sc else " before entering Supercruise")
        )
        self._hold_key_guarded(ap, "PitchUpButton", pitch_s)
        time.sleep(0.35)

        if not in_sc:
            if not ap.keys.keys.get("Supercruise"):
                raise LoopHalt("supercruise_keybinding_missing_for_occlusion_bypass")
            cur = self.snapshot()
            if cur.mass_locked:
                cur = self._clear_mass_lock(ap, timeout_s=45.0)
            if cur.overheating or cur.interdicted or cur.docked:
                raise LoopHalt("unsafe_state_before_supercruise_bypass", status="BLOCKED")

            self.log("Engaging Supercruise to clear planet shadow...")
            ap.keys.send("Supercruise", hold=0.10)
            sc_charge_deadline = time.monotonic() + 5.0
            charging = False
            while time.monotonic() < sc_charge_deadline:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_entering_supercruise: {why}", status="STOPPED")
                st_c = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(st_c.get("Flags", 0))
                if cfl & FlagsSupercruise:
                    charging = True
                    break
                if cfl & FlagsFsdCharging:
                    charging = True
                    ap.keys.send("SetSpeed100", hold=0.10)
                    break
                time.sleep(0.2)
            if not charging:
                raise LoopHalt("supercruise_charge_not_confirmed_for_occlusion_bypass", status="UNCERTAIN_NEEDS_REVIEW")

            sc_enter_deadline = time.monotonic() + 28.0
            reasserted = False
            t0 = time.monotonic()
            while time.monotonic() < sc_enter_deadline:
                stopped, why = self.should_stop()
                if stopped:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    raise LoopHalt(f"stopped_waiting_supercruise_entry: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    raise LoopHalt("game_foreground_lost_entering_supercruise", status="STOPPED")
                st_c = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(st_c.get("Flags", 0))
                if cfl & FlagsSupercruise:
                    break
                if (cfl & FlagsFsdCharging) and not reasserted and (time.monotonic() - t0) >= 6.0:
                    ap.keys.send("SetSpeed100", hold=0.10)
                    reasserted = True
                time.sleep(0.25)
            else:
                ap.keys.send("SetSpeedZero", repeat=2)
                raise LoopHalt("supercruise_entry_timeout_for_occlusion_bypass", status="UNCERTAIN_NEEDS_REVIEW")

        # Bounded Supercruise escape leg away from planet limb
        self.log(f"Flying Supercruise bypass leg for {leg_seconds:.0f}s to clear planet occlusion...")
        ap.keys.send("SetSpeed100", hold=0.10)
        leg_end = time.monotonic() + leg_seconds
        pitched_extra = False
        try:
            while time.monotonic() < leg_end:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_sc_bypass: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt("game_foreground_lost_during_sc_bypass", status="STOPPED")
                cur = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                if cur.overheating or cur.interdicted or cur.docked:
                    raise LoopHalt("hazard_during_sc_occlusion_bypass", status="BLOCKED")
                st_c = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(st_c.get("Flags", 0))
                if not (cfl & FlagsSupercruise):
                    raise LoopHalt("dropped_from_supercruise_during_occlusion_bypass", status="BLOCKED")
                if (cfl & FlagsHasLatLong):
                    alt = st_c.get("Altitude")
                    if isinstance(alt, (int, float)) and alt < 150_000:
                        raise LoopHalt(f"planet_altitude_too_low_during_bypass({alt:.0f}m)", status="BLOCKED")
                    if not pitched_extra:
                        self.log("Entered orbital cruise zone during bypass — pitching up 45 deg away from planet")
                        self._hold_key_guarded(ap, "PitchUpButton", min(3.0, max(1.2, 45.0 / max(10.0, float(rpy.pitch_50)))))
                        pitched_extra = True
                time.sleep(0.25)
        finally:
            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None

        time.sleep(2.5)
        return self.snapshot()

    def align_and_jump(self, next_system: str, jump_timeout_s: int) -> JumpReceipt:
        from EDAP_data import (
            FlagsCargoScoopDeployed,
            FlagsFsdCharging,
            FlagsFsdCooldown,
            FlagsFsdJump,
            FlagsHardpointsDeployed,
            FlagsIsInDanger,
            FlagsLandingGearDown,
            FlagsSupercruise,
        )

        ap = self._ensure_ap()
        bypass_legs = (18.0, 25.0, 35.0, 40.0)
        max_attempts = len(bypass_legs) + 1
        target_cf = next_system.casefold()

        for attempt in range(max_attempts):
            snap = self.snapshot()
            if not snap.docked and snap.mass_locked:
                snap = self._clear_mass_lock(ap, timeout_s=45.0)

            # Wait briefly if hardpoints (normal space only)/cooldown/transient station-zone danger flag are settling.
            settle_deadline = time.monotonic() + 12.0
            logged_wait = False
            while time.monotonic() < settle_deadline:
                st_raw = _read_stable_json(self.journal_dir / "Status.json")
                fl = int(st_raw.get("Flags", 0))
                in_sc_now = bool(fl & FlagsSupercruise)
                hp_block = bool(fl & FlagsHardpointsDeployed) and not in_sc_now
                if not hp_block and not (fl & (FlagsFsdCooldown | FlagsIsInDanger)):
                    break
                if not logged_wait:
                    self.log("Waiting up to 12s for transient FSD cooldown / hardpoints / station danger flag to clear...")
                    logged_wait = True
                time.sleep(0.25)

            st_raw = _read_stable_json(self.journal_dir / "Status.json")
            fl = int(st_raw.get("Flags", 0))
            in_sc_now = bool(fl & FlagsSupercruise)
            if fl & FlagsLandingGearDown:
                raise LoopHalt("landing_gear_down_before_jump")
            if fl & FlagsCargoScoopDeployed:
                raise LoopHalt("cargo_scoop_deployed_before_jump")
            if (fl & FlagsHardpointsDeployed) and not in_sc_now:
                raise LoopHalt("hardpoints_deployed_before_jump")
            if fl & FlagsFsdCooldown:
                raise LoopHalt("fsd_cooldown_active_before_jump")
            if fl & FlagsIsInDanger:
                raise LoopHalt("in_danger_flag_active_before_jump", status="BLOCKED")

            # Ensure exact star-system destination is locked (Body == 0, Name == next_system).
            dest = st_raw.get("Destination") or {}
            if str(dest.get("Name", "")).casefold() != target_cf or int(dest.get("Body", -1)) != 0:
                ap.keys.send("TargetNextRouteSystem")
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    time.sleep(0.25)
                    st_raw = _read_stable_json(self.journal_dir / "Status.json")
                    dest = st_raw.get("Destination") or {}
                    if str(dest.get("Name", "")).casefold() == target_cf and int(dest.get("Body", -1)) == 0:
                        break
                else:
                    raise LoopHalt(f"failed_to_target_next_route_system({next_system}; got={dest})")

            # Apply safe universal RPY defaults for current ship before alignment
            rpy = shr.resolve_rpy_profile(snap.ship_type)
            ap.rollrate, ap.pitchrate, ap.yawrate = rpy.roll_50, rpy.pitch_50, rpy.yaw_50
            ap.sunpitchuptime = rpy.sun_pitch_up_time

            self.log(f"Aligning ship to hyperspace target: {next_system} (attempt {attempt + 1}/{max_attempts})...")
            ap.fsd_assist_enabled = True
            try:
                aligned_ok = bool(ap.realtime_align(ap.scrReg))
            finally:
                ap.fsd_assist_enabled = False

            if not aligned_ok:
                raise LoopHalt(f"hyperspace_alignment_failed_for_{next_system}")

            proof = getattr(ap, "_rt_last_alignment", None)
            if not proof or (time.monotonic() - proof[0]) > 2.0 or not proof[2] or not proof[3]:
                raise LoopHalt("hyperspace_alignment_proof_missing_or_expired")
            if proof[2].behind:
                raise LoopHalt(f"hyperspace_target_behind_after_align_{next_system}")

            # Direct visual occlusion detection (dashed circle) -> bypass without wasting an FSD press
            if proof[3].occluded:
                if attempt >= len(bypass_legs):
                    raise LoopHalt(f"hyperspace_target_still_obscured_after_bypass_{next_system}")
                self.log(f"Target {next_system} detected occluded (dashed reticle) — initiating Supercruise bypass")
                self._bypass_obscured_jump_target(ap, snap, attempt=attempt, leg_seconds=bypass_legs[attempt])
                continue

            # Re-verify foreground + safe state + exact destination right before engaging FSD
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_before_fsd_engage: {why}", status="STOPPED")
            _, fg = _find_game_window()
            if not fg:
                raise LoopHalt("game_foreground_lost_before_fsd_engage", status="STOPPED")
            pre = self.snapshot()
            if pre.docked or pre.mass_locked or pre.overheating or pre.interdicted or pre.gui_focus != 0:
                raise LoopHalt("unsafe_state_before_fsd_engage", status="BLOCKED")
            st_pre = _read_stable_json(self.journal_dir / "Status.json")
            dest_pre = st_pre.get("Destination") or {}
            if str(dest_pre.get("Name", "")).casefold() != target_cf or int(dest_pre.get("Body", -1)) != 0:
                raise LoopHalt(f"destination_changed_before_fsd_engage: {dest_pre}")

            # Press HyperSuperCombination FIRST at 0% throttle; only accelerate to 100% once
            # FlagsFsdCharging confirms the target is NOT obscured by a planet!
            self.log(f"Alignment verified — engaging FSD jump to {next_system}")
            ap.keys.send("HyperSuperCombination", hold=0.10)

            probe_deadline = time.monotonic() + 3.5
            saw_charging = False
            while time.monotonic() < probe_deadline:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_fsd_probe: {why}", status="STOPPED")
                cur_st = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(cur_st.get("Flags", 0))
                if cfl & (FlagsFsdCharging | FlagsFsdJump):
                    saw_charging = True
                    break
                tail = read_events(
                    self.journal_dir,
                    Cursor(
                        file=pre.cursor["file"],
                        offset=int(pre.cursor["offset"]),
                        sequence=int(pre.cursor["sequence"]),
                        anchor=pre.cursor.get("anchor"),
                    ),
                    max_records=100,
                )
                if any(r.data.get("event") in ("StartJump", "FSDJump") for r in tail.records):
                    saw_charging = True
                    break
                time.sleep(0.2)

            if not saw_charging:
                # Check top-right Info banner for '>FSD не включен: назначенная цель затемнена' / 'Target Obscured'
                bgr, _ = self._capture_bgr()
                obscured_banner, banner_txt = shr.detect_info_banner_obscured(bgr, self._ocr_batch)
                cur_st = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(cur_st.get("Flags", 0))
                hp_block = bool(cfl & FlagsHardpointsDeployed) and not bool(cfl & FlagsSupercruise)
                all_clear = (not hp_block) and not (cfl & (FlagsLandingGearDown | FlagsCargoScoopDeployed | FlagsFsdCooldown))
                if obscured_banner or (all_clear and not (cfl & (FlagsFsdCharging | FlagsFsdJump))):
                    if attempt >= len(bypass_legs):
                        raise LoopHalt(f"hyperspace_target_still_obscured_after_bypass_{next_system}")
                    self.log(
                        f"Jump target {next_system} obscured by planet"
                        + (f" ({banner_txt!r})" if banner_txt else " (FSD refused with clear flags)")
                        + " — executing Supercruise bypass"
                    )
                    self._bypass_obscured_jump_target(ap, pre, attempt=attempt, leg_seconds=bypass_legs[attempt])
                    continue
                ap.keys.send("SetSpeedZero", repeat=2)
                raise LoopHalt(f"fsd_charge_not_confirmed_for_{next_system}", status="UNCERTAIN_NEEDS_REVIEW")

            # FSD charging confirmed -> throttle 100% and monitor until jump begins
            ap.keys.send("SetSpeed100", hold=0.10)
            charge_deadline = time.monotonic() + 25.0
            reasserted_throttle = False
            charge_started = time.monotonic()
            while time.monotonic() < charge_deadline:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_fsd_charge: {why}", status="STOPPED")
                cur_st = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(cur_st.get("Flags", 0))
                if cfl & FlagsFsdJump:
                    break
                if (cfl & FlagsFsdCharging) and not reasserted_throttle and (time.monotonic() - charge_started) >= 6.0:
                    _, fg_now = _find_game_window()
                    if fg_now:
                        ap.keys.send("SetSpeed100", hold=0.10)
                    reasserted_throttle = True
                tail = read_events(
                    self.journal_dir,
                    Cursor(
                        file=pre.cursor["file"],
                        offset=int(pre.cursor["offset"]),
                        sequence=int(pre.cursor["sequence"]),
                        anchor=pre.cursor.get("anchor"),
                    ),
                    max_records=100,
                )
                if any(r.data.get("event") in ("StartJump", "FSDJump") for r in tail.records):
                    break
                time.sleep(0.25)

            rec, new_cursor = self._wait_journal_event(pre.cursor, ("FSDJump",), timeout_s=float(jump_timeout_s))
            # Immediately zero throttle on arrival!
            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None
            d = rec.data
            return JumpReceipt(
                event_id=rec.identity,
                target_system=str(d.get("StarSystem", "")),
                target_address=int(d.get("SystemAddress", 0)),
                fuel_used=float(d.get("FuelUsed", 0.0)),
                fuel_after=float(d.get("FuelLevel", 0.0)),
                cursor=_cursor_dict(new_cursor),
            )

        raise LoopHalt(f"hyperspace_jump_exhausted_attempts_{next_system}")

    def clear_star_after_jump(self) -> None:
        """Safe bounded star clearance (NO fuel scoop — station refueling only)."""
        ap = self._ensure_ap()
        ap.keys.send("SetSpeedZero", repeat=2)
        ap.speed_demand = None
        time.sleep(0.5)
        if ap.is_sun_dead_ahead(ap.scrReg):
            self.log("Star ahead after jump — executing bounded pitch-away clearance (no scooping)")
            ap.sun_avoid(ap.scrReg, scooping=False)
            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None
            # Wait briefly for heat to settle if elevated
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                snap = self.snapshot()
                if not snap.overheating:
                    break
                time.sleep(0.5)

    def _open_nav_panel_tab(self, ap, target_tab: int) -> dict:
        """Open Left External Panel (GuiFocus == 2) and switch deterministically to target_tab (0=Nav, 2=Contacts)."""
        st_raw = _read_stable_json(self.journal_dir / "Status.json")
        if int(st_raw.get("GuiFocus", 0)) != 2:
            ap.keys.send("HeadLookReset")
            time.sleep(0.15)
            ap.keys.send("UIFocus", state=1)
            time.sleep(0.08)
            ap.keys.send("UI_Left")
            time.sleep(0.12)
            ap.keys.send("UIFocus", state=0)
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                st_raw = _read_stable_json(self.journal_dir / "Status.json")
                if int(st_raw.get("GuiFocus", 0)) == 2:
                    break
                time.sleep(0.15)
            else:
                raise LoopHalt("failed_to_open_left_external_panel")
            time.sleep(0.45)

        for _ in range(6):
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_opening_nav_panel: {why}", status="STOPPED")
            bgr, _ = self._capture_bgr()
            nav = shr.inspect_nav_panel(bgr, self._ocr_batch)
            if nav["panel_open"] and nav["active_tab"] == target_tab:
                return nav
            if nav["panel_open"] and nav["active_tab"] is not None:
                steps = (target_tab - int(nav["active_tab"])) % 4
                if steps > 0:
                    ap.keys.send("CycleNextPanel", repeat=steps)
                    time.sleep(0.4)
                    continue
            # Dismiss any open sub-popup inside the Left Panel and retry
            ap.keys.send("UI_Back")
            time.sleep(0.35)
        raise LoopHalt(f"failed_to_focus_left_panel_tab_{target_tab}")

    def _close_nav_panel(self, ap) -> None:
        for _ in range(4):
            st_raw = _read_stable_json(self.journal_dir / "Status.json")
            if int(st_raw.get("GuiFocus", 0)) == 0:
                return
            ap.keys.send("UI_Back")
            time.sleep(0.35)

    def _select_station_in_nav_panel(self, ap, destination: StationEndpoint, *, engage_sca: bool) -> bool:
        """Select destination orbital station in Left Nav Panel via deskewed PaddleOCR and optionally engage SCA.

        Returns True if SCA button was engaged, False if plain Lock Destination was used.
        """
        target_cf = destination.station.casefold()

        def _dest_matches() -> bool:
            st = _read_stable_json(self.journal_dir / "Status.json")
            d = st.get("Destination") or {}
            return (
                int(d.get("System", 0)) == destination.system_address
                and int(d.get("Body", 0)) > 0
                and str(d.get("Name", "")).casefold() == target_cf
            )

        if not engage_sca and _dest_matches():
            self._close_nav_panel(ap)
            return False

        nav = self._open_nav_panel_tab(ap, target_tab=0)
        found = False
        scrolled_top = False
        last_sig: tuple[str, int | None] | None = None
        same_count = 0

        for page in range(16):
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_searching_nav_panel: {why}", status="STOPPED")

            # Check all visible rows in this frame
            match_row = next(
                (
                    r for r in nav.get("visible_rows", [])
                    if shr.match_nav_station_name(str(r.get("text", "")), float(r.get("confidence", 0.0)), destination.station)
                ),
                None,
            )
            if match_row is not None:
                off = int(match_row["offset"])
                if off > 0:
                    ap.keys.send("UI_Down", repeat=off)
                    time.sleep(0.35)
                elif off < 0:
                    ap.keys.send("UI_Up", repeat=-off)
                    time.sleep(0.35)
                bgr2, _ = self._capture_bgr()
                nav2 = shr.inspect_nav_panel(bgr2, self._ocr_batch)
                if shr.match_nav_station_name(nav2["selected_text"], nav2["selected_conf"], destination.station):
                    found = True
                    break
                # One micro-adjustment if step offset drifted by +/-1 row
                for nudge_key in ("UI_Down", "UI_Up", "UI_Up"):
                    ap.keys.send(nudge_key)
                    time.sleep(0.3)
                    bgr3, _ = self._capture_bgr()
                    nav3 = shr.inspect_nav_panel(bgr3, self._ocr_batch)
                    if shr.match_nav_station_name(nav3["selected_text"], nav3["selected_conf"], destination.station):
                        found = True
                        break
                if found:
                    break
                nav = nav2
                continue

            if not scrolled_top:
                ap.keys.send("UI_Up", hold=1.8)
                time.sleep(0.35)
                scrolled_top = True
            else:
                sig = (str(nav.get("selected_text", "")), nav.get("selected_y"))
                if sig == last_sig:
                    same_count += 1
                    if same_count >= 2:
                        break
                else:
                    same_count = 0
                last_sig = sig
                ap.keys.send("UI_Down", repeat=4)
                time.sleep(0.4)

            bgr, _ = self._capture_bgr()
            nav = shr.inspect_nav_panel(bgr, self._ocr_batch)

        if not found:
            self._close_nav_panel(ap)
            raise LoopHalt(f"failed_to_select_station_in_nav_panel: {destination.station}")

        # Open station action popup
        ap.keys.send("UI_Select")
        time.sleep(0.45)

        sca_used = False
        if engage_sca:
            # Popup button 0 = Lock Destination, button 1 (UI_Right) = Lock & Supercruise Assist
            ap.keys.send("UI_Right")
            time.sleep(0.25)
            ap.keys.send("UI_Select")
            time.sleep(0.55)
            if _dest_matches():
                sca_used = True
            else:
                # Fallback to button 0 (Lock Destination) if popup lacked SCA option
                ap.keys.send("UI_Left")
                time.sleep(0.2)
                ap.keys.send("UI_Select")
                time.sleep(0.5)
        else:
            ap.keys.send("UI_Select")
            time.sleep(0.5)

        self._close_nav_panel(ap)
        if not _dest_matches():
            st_chk = _read_stable_json(self.journal_dir / "Status.json")
            raise LoopHalt(f"selected_station_status_mismatch: {st_chk.get('Destination')}")
        self.log(
            f"Station locked in Nav Panel: {destination.station}"
            + (" (Supercruise Assist engaged)" if sca_used else " (target locked)")
        )
        return sca_used

    def _align_compass_in_supercruise(self, ap, *, tolerance_deg: float = 5.0, timeout_s: float = 45.0) -> bool:
        """Smooth bounded compass alignment in Supercruise for local stations (uses RapidMachLearn)."""
        if self._rt_models is None:
            from MachineLearning import RapidMachLearn
            self._rt_models = RapidMachLearn()

        snap = self.snapshot()
        rpy = shr.resolve_rpy_profile(snap.ship_type)
        pitch_rate = max(6.0, float(rpy.pitch_50))
        yaw_rate = max(4.0, float(rpy.yaw_50))

        deadline = time.monotonic() + timeout_s
        bad_frames = 0
        while time.monotonic() < deadline:
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_during_sc_station_align: {why}", status="STOPPED")
            _, fg = _find_game_window()
            if not fg:
                raise LoopHalt("game_foreground_lost_during_sc_station_align", status="STOPPED")

            bgr, _ = self._capture_bgr()
            nav = ap.get_nav_offset(ap.scrReg, provider=self._rt_models, frame=bgr)
            if nav is None:
                bad_frames += 1
                if bad_frames >= 12:
                    return False
                time.sleep(0.15)
                continue
            bad_frames = 0

            z = float(nav.get("z", 0.0))
            pit = float(nav.get("pit", 0.0))
            yaw = float(nav.get("yaw", 0.0))
            if z > 0.0 and abs(pit) <= tolerance_deg and abs(yaw) <= tolerance_deg:
                return True

            if z < 0.0:
                # Target behind ship -> pitch up briskly to bring target into forward hemisphere
                self._hold_key_guarded(ap, "PitchUpButton", min(2.2, max(0.6, 55.0 / pitch_rate)))
                time.sleep(0.15)
                continue

            # Forward hemisphere: bounded pitch and yaw pulses proportional to angular error
            if abs(pit) > tolerance_deg:
                key = "PitchUpButton" if pit > 0 else "PitchDownButton"
                dur = min(1.4, max(0.08, (abs(pit) * 0.75) / pitch_rate))
                self._hold_key_guarded(ap, key, dur)
            if abs(yaw) > tolerance_deg:
                key = "YawRightButton" if yaw > 0 else "YawLeftButton"
                dur = min(1.4, max(0.08, (abs(yaw) * 0.75) / yaw_rate))
                self._hold_key_guarded(ap, key, dur)
            time.sleep(0.12)
        return False

    def select_and_approach_station(
        self,
        destination: StationEndpoint,
        *,
        use_sca: bool,
        timeout_s: int,
        allow_occlusion_bypass: bool,
    ) -> StationExitReceipt:
        from EDAP_data import FlagsHasLatLong, FlagsSupercruise

        ap = self._ensure_ap()
        snap = self.snapshot()
        # Select target orbital station via deskewed PaddleOCR Left Nav Panel
        sca_engaged = self._select_station_in_nav_panel(ap, destination, engage_sca=use_sca)
        time.sleep(0.35)

        # Verify Status.json exact Destination matches target station
        st_raw = read_status(self.journal_dir / "Status.json")
        dest_id = identity(st_raw)
        if dest_id[0] != destination.system_address or dest_id[2].casefold() != destination.station.casefold():
            raise LoopHalt(f"selected_station_status_mismatch: {dest_id}")

        if sca_engaged or use_sca:
            # Native Supercruise Assist cruise: align to station -> SetSpeed75 -> passive guarded monitor
            if not (int(st_raw.get("Flags", 0)) & FlagsSupercruise):
                raise LoopHalt("expected_supercruise_for_station_approach")

            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None
            time.sleep(0.3)

            self.log(f"Aligning to {destination.station} for Supercruise Assist...")
            if not self._align_compass_in_supercruise(ap, tolerance_deg=5.0, timeout_s=50.0):
                raise LoopHalt(f"failed_to_align_station_in_supercruise: {destination.station}")

            # 75% throttle puts ship in the blue zone so native SCA takes over and auto-drops at station
            self.log(f"Aligned to {destination.station} — engaging 75% throttle for native SCA approach")
            ap.keys.send("SetSpeed75", hold=0.10)

            base_cursor = Cursor(
                file=snap.cursor["file"],
                offset=int(snap.cursor["offset"]),
                sequence=int(snap.cursor["sequence"]),
                anchor=snap.cursor.get("anchor"),
            )
            drop_rec = None
            exit_rec = None
            final_cursor = base_cursor
            deadline = time.monotonic() + float(timeout_s)
            last_align_check = time.monotonic()
            last_disengage_check = time.monotonic()
            disengage_seen_at: float | None = None
            disengage_sent = False

            try:
                while time.monotonic() < deadline:
                    stopped, why = self.should_stop()
                    if stopped:
                        raise LoopHalt(f"stopped_during_sc_approach: {why}", status="STOPPED")
                    _, fg = _find_game_window()
                    if not fg:
                        raise LoopHalt("game_foreground_lost_during_sc_approach", status="STOPPED")

                    cur_snap = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                    if cur_snap.overheating or cur_snap.interdicted or cur_snap.docked:
                        raise LoopHalt("hazard_during_sc_station_approach", status="BLOCKED")

                    batch = read_events(self.journal_dir, final_cursor, max_records=200)
                    if not batch.capped and not batch.pending_line and batch.cursor.file == final_cursor.file:
                        for rec in batch.records:
                            ev = rec.data.get("event")
                            if ev == "SupercruiseDestinationDrop":
                                drop_rec = rec
                            elif ev == "SupercruiseExit":
                                exit_rec = rec
                        final_cursor = batch.cursor

                    st_now = _read_stable_json(self.journal_dir / "Status.json")
                    fl_now = int(st_now.get("Flags", 0))
                    in_sc_now = bool(fl_now & FlagsSupercruise)

                    if exit_rec is not None and not in_sc_now:
                        break

                    if not in_sc_now and exit_rec is None:
                        # Dropped out of SC unexpectedly — wait up to 5s for journal event to land
                        time.sleep(0.3)
                        continue

                    # Guard against diving too close to a planet while approaching orbital station
                    if fl_now & FlagsHasLatLong:
                        alt = st_now.get("Altitude")
                        if isinstance(alt, (int, float)) and alt < 120_000:
                            raise LoopHalt(f"sc_altitude_too_low_near_planet({alt:.0f}m)", status="BLOCKED")

                    # Verify destination hasn't changed while still in SC
                    dest_now = st_now.get("Destination") or {}
                    if (
                        dest_now
                        and str(dest_now.get("Name", "")).casefold() != destination.station.casefold()
                    ):
                        raise LoopHalt(f"station_destination_changed_in_sc: {dest_now}")

                    now = time.monotonic()
                    # Gentle periodic re-alignment in case native SCA didn't lock immediately
                    if now - last_align_check >= 4.0:
                        last_align_check = now
                        bgr, _ = self._capture_bgr()
                        nav = ap.get_nav_offset(ap.scrReg, provider=self._rt_models, frame=bgr)
                        if nav is not None:
                            z = float(nav.get("z", 0.0))
                            pit = float(nav.get("pit", 0.0))
                            yaw = float(nav.get("yaw", 0.0))
                            if z < 0.0 or abs(pit) > 10.0 or abs(yaw) > 10.0:
                                self.log(f"Re-centering station in SC (z={z:.1f}, pit={pit:.1f}, yaw={yaw:.1f})")
                                self._align_compass_in_supercruise(ap, tolerance_deg=4.5, timeout_s=20.0)
                                ap.keys.send("SetSpeed75", hold=0.10)

                    # Fallback Russian/English Safe Disengage check if SCA didn't auto-drop
                    if not disengage_sent and (now - last_disengage_check >= 2.0):
                        last_disengage_check = now
                        bgr, _ = self._capture_bgr()
                        dis_ok, dis_txt = shr.detect_sc_disengage_banner(bgr, self._ocr_batch)
                        if dis_ok:
                            if disengage_seen_at is None:
                                disengage_seen_at = now
                                self.log(f"Safe disengage prompt detected ({dis_txt!r}); giving SCA 2.5s to auto-drop...")
                            elif now - disengage_seen_at >= 2.5:
                                self.log("Triggering manual safe disengage from Supercruise...")
                                ap.keys.send("HyperSuperCombination", hold=0.10)
                                disengage_sent = True
                        else:
                            disengage_seen_at = None

                    time.sleep(0.35)
                else:
                    raise LoopHalt(f"sc_station_approach_timeout_for_{destination.station}", status="UNCERTAIN_NEEDS_REVIEW")
            finally:
                try:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    ap.speed_demand = None
                except Exception:
                    pass

            if drop_rec is None:
                drop_rec, final_cursor = self._wait_journal_event(snap.cursor, ("SupercruiseDestinationDrop",), timeout_s=6.0)
            if exit_rec is None:
                exit_rec, final_cursor = self._wait_journal_event(snap.cursor, ("SupercruiseExit",), timeout_s=6.0)
        else:
            # Non-SCA fallback: delegate guarded SC approach with proper scope & teardown
            ap._sc_approach_scope = True
            ap._sc_approach_guard = None
            ap.sc_assist_enabled = True
            try:
                ap._sc_guard_quiesce_monitor()
                ap._sc_disengage_active = False
                ap._sc_assist_guarded(ap.scrReg, do_docking=False)
            finally:
                ap.stop_sco_monitoring()
                ap._sc_approach_guard = None
                ap._sc_approach_scope = False
                ap.sc_assist_enabled = False
            drop_rec, _ = self._wait_journal_event(snap.cursor, ("SupercruiseDestinationDrop",), timeout_s=10.0)
            exit_rec, final_cursor = self._wait_journal_event(snap.cursor, ("SupercruiseExit",), timeout_s=10.0)

        if exit_rec.data.get("BodyType") != "Station":
            raise LoopHalt(f"sc_exit_not_a_station: {exit_rec.data.get('BodyType')}", status="UNCERTAIN_NEEDS_REVIEW")
        ap.keys.send("SetSpeedZero", repeat=2)
        ap.speed_demand = None
        return StationExitReceipt(
            drop_event_id=drop_rec.identity,
            exit_event_id=exit_rec.identity,
            system=str(exit_rec.data.get("StarSystem", "")),
            system_address=int(exit_rec.data.get("SystemAddress", 0)),
            station=str(exit_rec.data.get("Body", "")),
            market_id=int(drop_rec.data.get("MarketID", 0)),
            body_id=int(exit_rec.data.get("BodyID", 0)),
            cursor=_cursor_dict(final_cursor),
        )

    def read_normal_range(self, destination: StationEndpoint, *, require_settled_pair: bool) -> NormalRangeReading:
        snap = self.snapshot()
        station = Station(destination.system, destination.station, destination.market_id)
        gate = RangeGate(station)
        seq = 0
        deadline = time.monotonic() + (20.0 if require_settled_pair else 6.0)
        last_dist, last_spd = math.nan, math.nan
        while time.monotonic() < deadline:
            bgr, at = self._capture_bgr()
            res = shr.inspect_cockpit_range(bgr, self._ocr_batch, snap.ship_type, destination.station, profiles_path=self.profiles_path)
            if res["verified"]:
                last_dist, last_spd = float(res["distance_km"]), float(res["speed_mps"])
                if not require_settled_pair:
                    return NormalRangeReading(last_dist, last_spd, True, False)
                seq += 1
                sample = RangeSample(station, at, seq, last_dist, last_spd, True, True)
                if gate.consume(sample, time.monotonic()):
                    return NormalRangeReading(last_dist, last_spd, True, True)
            time.sleep(0.15)
        return NormalRangeReading(last_dist, last_spd, False, False)

    def bounded_approach_step(self, destination: StationEndpoint, current_distance_km: float, target_km: float) -> NormalRangeReading:
        """Short bounded forward pulse -> 0% throttle -> settle speed <= 1 m/s -> re-read OCR distance."""
        ap = self._ensure_ap()
        gap_km = max(0.2, current_distance_km - target_km)
        # Conservative pulse: ~150 m/s average at 50% throttle -> cap at 5.5s per step
        pulse_s = min(5.5, max(1.5, (gap_km * 1000.0) / 220.0))
        ap.keys.send("SetSpeed50", hold=0.10)
        end = time.monotonic() + pulse_s
        try:
            while time.monotonic() < end:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_approach_step: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt("game_foreground_lost_during_approach_step", status="STOPPED")
                time.sleep(0.1)
        finally:
            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None
        # Wait for ship to settle to <= 1 m/s
        settle_deadline = time.monotonic() + 18.0
        while time.monotonic() < settle_deadline:
            reading = self.read_normal_range(destination, require_settled_pair=False)
            if reading.verified and reading.speed_mps <= 1.0:
                return reading
            time.sleep(0.4)
        raise LoopHalt("ship_failed_to_settle_after_approach_step")

    def request_docking_and_wait(self, destination: StationEndpoint, queue_timeout_s: int) -> DockReceipt:
        ap = self._ensure_ap()
        snap = self.snapshot()
        station = Station(destination.system, destination.station, destination.market_id)

        # Open Left Panel -> Contacts tab (tab 2) via deskewed PaddleOCR
        self._open_nav_panel_tab(ap, target_tab=2)
        for key, kw in (("UI_Down", {}), ("UI_Up", {"hold": 2.0}), ("UI_Right", {})):
            ap.keys.send(key, **kw)
            time.sleep(0.2)

        bgr, _ = self._capture_bgr()
        check = shr.inspect_contacts_request(bgr, self._ocr_batch, snap.ship_type, destination.station, profiles_path=self.profiles_path)
        if not check["verified"]:
            fb = shr.inspect_contacts_dock_fallback(bgr, self._ocr_batch, destination.station)
            if not fb["verified"]:
                self._close_nav_panel(ap)
                raise LoopHalt(f"contacts_dock_request_unverified: primary={check['reason']}; fallback={fb['reason']}")

        # SINGLE docking request
        ap.keys.send("UI_Select")
        time.sleep(0.25)
        self._close_nav_panel(ap)
        cursor = Cursor(
            file=snap.cursor["file"],
            offset=int(snap.cursor["offset"]),
            sequence=int(snap.cursor["sequence"]),
            anchor=snap.cursor.get("anchor"),
        )
        grant_ev = wait_request_receipt(
            lambda c: read_events(self.journal_dir, c, max_records=500),
            cursor,
            station,
            time.monotonic,
            time.sleep,
            self.log,
            timeout=12.0,
        )
        pad = int(grant_ev.get("LandingPad", 0))
        # Passive bounded wait for native ADC to land
        dock_rec, new_cursor = self._wait_journal_event(snap.cursor, ("Docked",), timeout_s=float(queue_timeout_s))
        # Confirm Status.json FlagsDocked
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cur = self.snapshot()
            if cur.docked and cur.market_id == destination.market_id:
                return DockReceipt(
                    request_event_id=f"{dock_rec.file}:req:{pad}",
                    grant_event_id=f"{dock_rec.file}:grant:{pad}",
                    docked_event_id=dock_rec.identity,
                    landing_pad=pad,
                    station=str(dock_rec.data.get("StationName", destination.station)),
                    market_id=int(dock_rec.data.get("MarketID", destination.market_id)),
                    cursor=_cursor_dict(new_cursor),
                )
            time.sleep(0.3)
        raise LoopHalt("docked_status_flag_confirmation_timeout", status="UNCERTAIN_NEEDS_REVIEW")
