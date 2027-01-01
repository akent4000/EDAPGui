"""Fail-closed two-system autonomous trade loop state machine.

Pure orchestration over injected TradeLoopPorts (virtual simulator, read-only
preflight, or live Windows/EDAPGui adapter). Every mutating action persists a
one-shot token in CheckpointStore BEFORE dispatch and requires exact journal
corroboration before advancing.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import time
from typing import Callable, Protocol

from trade_loop_config import CommodityOrder, StationEndpoint, TradeLeg, TradeLoopRoute
from trade_loop_store import CheckpointStore, PendingAction, StoreError


MIN_SAFE_PLANETARY_SC_ALTITUDE_M = 120_000.0
MIN_SAFE_PLANETARY_ESCAPE_ALTITUDE_M = 300.0
TARGET_PLANETARY_SURFACE_CLEAR_ALTITUDE_M = 2_800.0
TARGET_PLANETARY_ESCAPE_SC_ALTITUDE_M = 450_000.0
MAX_PLANETARY_ESCAPE_ALTITUDE_DROP_M = 2_000.0


class LoopHalt(RuntimeError):
    """Fail-closed stop with explicit terminal classification."""

    def __init__(self, reason: str, *, status: str = "BLOCKED"):
        super().__init__(reason)
        self.reason = reason
        self.status = status  # STOPPED | BLOCKED | UNCERTAIN_NEEDS_REVIEW


@dataclass(frozen=True)
class LiveSnapshot:
    captured_wall: float
    foreground: bool
    in_main_ship: bool
    docked: bool
    supercruise: bool
    mass_locked: bool
    interdicted: bool
    in_danger: bool
    overheating: bool
    gui_focus: int
    ship_type: str
    ship_id: int
    ship_ident: str
    cargo_capacity: int
    fuel_capacity: float
    fuel_main: float
    max_fuel_per_jump: float
    hull_pct: float
    balance: int
    cargo_count: int
    cargo_items: dict[str, int]        # canonical commodity -> count
    has_mission_or_stolen_cargo: bool
    has_adc: bool
    has_sca: bool
    hud_profile_verified: bool
    hud_profile_name: str
    system: str
    system_address: int
    station: str | None
    market_id: int | None
    cursor: dict                       # {"file": ..., "offset": ..., "sequence": ...}
    has_lat_long: bool = False
    altitude_m: float | None = None
    altitude_invalid: bool = False
    normal_space_station: str | None = None
    landed: bool = False
    landing_gear_down: bool = False
    last_undocked_market_id: int | None = None
    destination_system_address: int | None = None
    has_fuel_scoop: bool = False
    max_jump_range_ly: float = 0.0
    last_star_class: str = ""
    unladen_mass: float = 0.0
    verified_departure: StationEndpoint | None = None
    dropped_at_primary: bool = False
    scoop_limit_kg_s: float | None = None

    @property
    def laden_jump_range_ly(self) -> float:
        """Conservative estimate for discovery only. NavRoute remains authoritative."""
        if self.unladen_mass > 0 and math.isfinite(self.unladen_mass):
            full_mass = self.unladen_mass + self.fuel_capacity + self.cargo_capacity
            return self.max_jump_range_ly * self.unladen_mass / full_mass
        return self.max_jump_range_ly or 22.0


@dataclass(frozen=True)
class ServiceQuote:
    needed: bool
    cost: int
    already_full: bool = False


@dataclass(frozen=True)
class ServiceReceipt:
    kind: str                          # refuel | repair | restock
    event_id: str
    cost: int
    balance_after: int
    fuel_after: float
    hull_after: float
    cursor: dict


@dataclass(frozen=True)
class MarketQuote:
    market_id: int
    station: str
    commodity: str
    buy_price: int
    sell_price: int
    stock: int
    demand: int
    cursor: dict
    display_name: str = ""
    illegal_elsewhere: bool = False
    rare: bool = False


@dataclass(frozen=True)
class PlannedPurchase:
    commodity: str
    display_name: str
    quantity: int
    buy_price: int
    expected_sell_price: int
    unit_profit: int
    stock: int


def plan_leg_purchases(
    origin_market: dict[str, MarketQuote],
    dest_market: dict[str, MarketQuote],
    *,
    free_capacity: int,
    spendable_credits: int,
    min_profit_per_ton: int = 1,
    max_commodities: int = 3,
) -> tuple[list[PlannedPurchase], int]:
    """Greedy multi-commodity leg purchase planner sorted by descending profit/ton.

    Buys out the most profitable legal non-rare commodity first; if stock or capital
    leaves free cargo space, continues to the 2nd, 3rd, ... most profitable commodity
    up to max_commodities.
    """
    rem_cap = max(0, int(free_capacity))
    rem_credits = max(0, int(spendable_credits))
    max_items = max(1, int(max_commodities))
    if rem_cap <= 0 or rem_credits <= 0:
        return [], 0

    candidates: list[tuple[int, int, str, MarketQuote, MarketQuote]] = []
    for comm, oq in origin_market.items():
        if oq.rare or oq.illegal_elsewhere:
            continue
        if oq.buy_price <= 0 or oq.stock <= 0:
            continue
        dq = dest_market.get(comm)
        if dq is None or dq.sell_price <= 0 or dq.rare or dq.illegal_elsewhere:
            continue
        unit_profit = dq.sell_price - oq.buy_price
        if unit_profit < min_profit_per_ton:
            continue
        candidates.append((unit_profit, oq.stock, comm, oq, dq))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)

    plan: list[PlannedPurchase] = []
    total_profit = 0
    for unit_profit, stock, comm, oq, dq in candidates:
        if rem_cap <= 0 or len(plan) >= max_items:
            break
        affordable = rem_credits // oq.buy_price
        qty = min(rem_cap, stock, affordable)
        if qty <= 0:
            continue
        plan.append(
            PlannedPurchase(
                commodity=comm,
                display_name=oq.display_name or dq.display_name or comm,
                quantity=qty,
                buy_price=oq.buy_price,
                expected_sell_price=dq.sell_price,
                unit_profit=unit_profit,
                stock=stock,
            )
        )
        rem_cap -= qty
        rem_credits -= qty * oq.buy_price
        total_profit += qty * unit_profit
    return plan, total_profit


def evaluate_cycle_profitability(
    market_a: dict[str, MarketQuote],
    market_b: dict[str, MarketQuote],
    *,
    cargo_capacity: int,
    spendable_credits: int,
    min_leg_profit_per_ton: int = 1,
    max_commodities: int = 3,
) -> dict:
    """Project total round-trip profit across both A -> B and B -> A legs."""
    out_plan, out_profit = plan_leg_purchases(
        market_a,
        market_b,
        free_capacity=cargo_capacity,
        spendable_credits=spendable_credits,
        min_profit_per_ton=min_leg_profit_per_ton,
        max_commodities=max_commodities,
    )
    ret_plan, ret_profit = plan_leg_purchases(
        market_b,
        market_a,
        free_capacity=cargo_capacity,
        spendable_credits=spendable_credits + out_profit,
        min_profit_per_ton=min_leg_profit_per_ton,
        max_commodities=max_commodities,
    )
    return {
        "outbound_plan": out_plan,
        "outbound_profit": out_profit,
        "return_plan": ret_plan,
        "return_profit": ret_profit,
        "cycle_profit": out_profit + ret_profit,
    }


@dataclass(frozen=True)
class TradeReceipt:
    side: str                          # buy | sell
    event_id: str
    market_id: int
    commodity: str
    quantity: int
    unit_price: int
    total: int
    crew_wage: int
    balance_after: int
    cargo_after: int
    cursor: dict


@dataclass(frozen=True)
class RoutePlotReceipt:
    route_systems: tuple[str, ...]
    hops: int
    nav_route_event_id: str
    fsd_target_event_id: str
    cursor: dict


@dataclass(frozen=True)
class UndockReceipt:
    event_id: str
    station: str
    market_id: int
    cursor: dict


@dataclass(frozen=True)
class JumpReceipt:
    event_id: str
    target_system: str
    target_address: int
    fuel_used: float
    fuel_after: float
    cursor: dict
    star_class: str = ""


@dataclass(frozen=True)
class StationExitReceipt:
    drop_event_id: str
    exit_event_id: str
    system: str
    system_address: int
    station: str
    market_id: int
    body_id: int
    cursor: dict


@dataclass(frozen=True)
class NormalRangeReading:
    distance_km: float
    speed_mps: float
    verified: bool
    settled_pair: bool


@dataclass(frozen=True)
class DockReceipt:
    request_event_id: str
    grant_event_id: str
    docked_event_id: str
    landing_pad: int
    station: str
    market_id: int
    cursor: dict


@dataclass
class RunResult:
    status: str
    reason: str
    cycles_completed: int
    legs_completed: int
    trades_committed: int
    jumps_completed: int
    gross_trade_profit: int
    service_spent: int
    tons_delivered: int
    final_phase: str
    checkpoint_path: str
    preflight_report: dict = field(default_factory=dict)


class TradeLoopPorts(Protocol):
    def log(self, message: str) -> None: ...
    def should_stop(self) -> tuple[bool, str]: ...
    def emergency_halt(self, reason: str) -> None: ...
    def snapshot(self) -> LiveSnapshot: ...
    def restore_station_menu(self, baseline: LiveSnapshot, guard: Callable[[LiveSnapshot], None]) -> LiveSnapshot: ...
    def inspect_services(self, snap: LiveSnapshot) -> dict[str, ServiceQuote]: ...
    def perform_service(self, kind: str, max_cost: int, snap: LiveSnapshot) -> ServiceReceipt: ...
    def open_and_read_market(self, endpoint: StationEndpoint, commodity: str) -> MarketQuote: ...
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
    ) -> TradeReceipt: ...
    def plot_system_route(self, destination: StationEndpoint, max_hops: int) -> RoutePlotReceipt: ...
    def request_undock_and_clear(self, origin: StationEndpoint, queue_timeout_s: int) -> UndockReceipt: ...
    def align_and_jump(self, next_system: str, jump_timeout_s: int) -> JumpReceipt: ...
    def clear_star_after_jump(self) -> None: ...
    def select_and_approach_station(
        self,
        destination: StationEndpoint,
        *,
        use_sca: bool,
        timeout_s: int,
        allow_occlusion_bypass: bool,
    ) -> StationExitReceipt: ...
    def read_normal_range(self, destination: StationEndpoint, *, require_settled_pair: bool) -> NormalRangeReading: ...
    def bounded_approach_step(self, destination: StationEndpoint, current_distance_km: float, target_km: float) -> NormalRangeReading: ...
    def request_docking_and_wait(self, destination: StationEndpoint, queue_timeout_s: int) -> DockReceipt: ...


def _can_resume_in_space_return(route: TradeLoopRoute, snap: LiveSnapshot) -> bool:
    """Allow safe continuation from space in System B or System A when return-leg cargo is loaded."""
    if snap.docked or not snap.in_main_ship or snap.has_mission_or_stolen_cargo:
        return False
    orig = route.return_leg.origin
    dest = route.return_leg.destination
    in_orig = snap.system.casefold() == orig.system.casefold() and snap.system_address == orig.system_address
    in_dest = snap.system.casefold() == dest.system.casefold() and snap.system_address == dest.system_address
    if not (in_orig or in_dest):
        return False
    ret_item = route.return_leg.order.commodity
    loaded = snap.cargo_items.get(ret_item, 0)
    if loaded > 0 and len(snap.cargo_items) == 1 and loaded == snap.cargo_count:
        return True
    if route.dynamic_trade.enabled and snap.cargo_count > 0:
        if snap.last_undocked_market_id == orig.market_id:
            return True
        if snap.destination_system_address == dest.system_address:
            return True
        if in_dest and snap.normal_space_station and snap.normal_space_station.casefold() == dest.station.casefold():
            return True
        if in_dest and snap.last_undocked_market_id != route.outbound.origin.market_id:
            return True
    return False


def _can_resume_in_space_outbound(route: TradeLoopRoute, snap: LiveSnapshot, origin: StationEndpoint) -> bool:
    """Allow safe continuation from space in System A OR System B when outbound cargo is already loaded."""
    if snap.docked or not snap.in_main_ship or snap.has_mission_or_stolen_cargo:
        return False
    dest = route.outbound.destination
    in_origin = snap.system.casefold() == origin.system.casefold() and snap.system_address == origin.system_address
    in_dest = snap.system.casefold() == dest.system.casefold() and snap.system_address == dest.system_address
    if not (in_origin or in_dest):
        return False
    out_item = route.outbound.order.commodity
    loaded = snap.cargo_items.get(out_item, 0)
    if loaded > 0 and len(snap.cargo_items) == 1 and loaded == snap.cargo_count and not _can_resume_in_space_return(route, snap):
        return True
    if route.dynamic_trade.enabled and snap.cargo_count > 0 and not _can_resume_in_space_return(route, snap):
        return True
    return False


def _is_docked_at_destination(route: TradeLoopRoute, snap: LiveSnapshot) -> bool:
    """Allow safe mid-cycle continuation when already docked at Station B (return leg origin)."""
    if not snap.docked or snap.supercruise or not snap.in_main_ship:
        return False
    dest = route.outbound.destination
    return (
        snap.system.casefold() == dest.system.casefold()
        and snap.system_address == dest.system_address
        and (snap.station or "").casefold() == dest.station.casefold()
        and snap.market_id == dest.market_id
    )


def _can_recover_empty_departure(route: TradeLoopRoute, snap: LiveSnapshot) -> bool:
    source = snap.verified_departure
    return bool(
        route.autonomous.enabled and route.dynamic_trade.enabled and source
        and source.system_address == snap.system_address and source.system == snap.system
        and source.market_id == snap.last_undocked_market_id and snap.destination_system_address
        and snap.system_address != route.outbound.origin.system_address
        and snap.in_main_ship and snap.foreground and not snap.gui_focus
        and (not snap.supercruise or bool(snap.last_star_class))
        and not snap.docked and not snap.landed and not snap.mass_locked and not snap.landing_gear_down
        and not snap.has_lat_long and not snap.altitude_invalid and snap.altitude_m is None
        and not snap.in_danger and not snap.interdicted and not snap.overheating and snap.hull_pct >= 99.5
        and not snap.cargo_count and not snap.cargo_items and not snap.has_mission_or_stolen_cargo
        and snap.fuel_main >= route.ship.min_fuel_tons + max(0.5, snap.max_fuel_per_jump)
    )


def evaluate_preflight(
    route: TradeLoopRoute,
    snap: LiveSnapshot,
    *,
    expected_origin: StationEndpoint | None = None,
    require_foreground: bool = True,
) -> dict:
    """Pure read-only preflight audit for any ship and two-system route."""
    checks: list[dict] = []
    origin = expected_origin or route.outbound.origin
    in_space_out = _can_resume_in_space_outbound(route, snap, origin)
    in_space_ret = _can_resume_in_space_return(route, snap)
    recovering = _can_recover_empty_departure(route, snap)
    in_space_resume = in_space_out or in_space_ret or recovering
    cargo_desc = ", ".join(f"{q}t {c}" for c, q in sorted(snap.cargo_items.items())) or f"{snap.cargo_count}t"
    resume_leg_tag = "relocate" if recovering else ("return" if in_space_ret else "outbound")
    docked_at_dest = _is_docked_at_destination(route, snap)

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    if require_foreground:
        add("foreground_game", snap.foreground, "game window active" if snap.foreground else "Elite Dangerous not foreground")
    else:
        add(
            "foreground_game",
            True,
            "game window active" if snap.foreground else "launcher focused now (switch to Elite Dangerous when starting)",
        )
    add("in_main_ship", snap.in_main_ship, f"ship={snap.ship_type}")
    add(
        "docked_at_station",
        (snap.docked and not snap.supercruise) or in_space_resume,
        f"in_space_resume({cargo_desc}, leg={resume_leg_tag})" if in_space_resume else f"docked={snap.docked}, station={snap.station}",
    )
    add(
        "safe_flags",
        not (snap.interdicted or snap.overheating or (snap.in_danger and not in_space_resume)),
        f"interdicted={snap.interdicted}, in_danger={snap.in_danger}, overheating={snap.overheating}",
    )

    planetary_ctx = (not snap.docked) and (
        snap.has_lat_long or snap.altitude_invalid or snap.altitude_m is not None
    )
    if planetary_ctx:
        if not snap.supercruise:
            alt_desc = "undefined" if (snap.altitude_invalid or snap.altitude_m is None) else f"{snap.altitude_m:.0f}m"
            landed_takeoff_ok = (
                route.safety.allow_planetary_escape
                and snap.landed
                and not snap.docked
                and not snap.altitude_invalid
                and snap.altitude_m is not None
                and math.isfinite(snap.altitude_m)
                and snap.altitude_m >= 0.0
            )
            escape_ok = landed_takeoff_ok or (
                route.safety.allow_planetary_escape
                and not snap.altitude_invalid
                and snap.altitude_m is not None
                and math.isfinite(snap.altitude_m)
                and snap.altitude_m >= MIN_SAFE_PLANETARY_ESCAPE_ALTITUDE_M
            )
            if landed_takeoff_ok:
                add(
                    "planetary_altitude_safety",
                    True,
                    f"planetary_surface_takeoff_ready(alt={alt_desc}, landed=True)",
                )
            elif escape_ok:
                ml_tag = ", surface_mass_lock_climb=True" if snap.mass_locked else ""
                add(
                    "planetary_altitude_safety",
                    True,
                    f"normal_space_planetary_escape_ready(alt={alt_desc}{ml_tag})",
                )
            else:
                add(
                    "planetary_altitude_safety",
                    False,
                    f"normal_space_near_planet(alt={alt_desc})",
                )
        elif snap.altitude_invalid or snap.altitude_m is None or not math.isfinite(snap.altitude_m):
            add(
                "planetary_altitude_safety",
                False,
                "sc_planetary_altitude_undefined",
            )
        elif snap.altitude_m < MIN_SAFE_PLANETARY_SC_ALTITUDE_M:
            add(
                "planetary_altitude_safety",
                False,
                f"sc_altitude_too_low_near_planet(alt={snap.altitude_m:.0f}m < {MIN_SAFE_PLANETARY_SC_ALTITUDE_M:.0f}m)",
            )
        else:
            add(
                "planetary_altitude_safety",
                True,
                f"supercruise orbital altitude={snap.altitude_m:.0f}m",
            )

    ship_match = route.ship.ship_type == "auto" or snap.ship_type.casefold() == route.ship.ship_type.casefold()
    if route.ship.ship_id is not None and snap.ship_id != route.ship.ship_id:
        ship_match = False
    if route.ship.ship_ident and snap.ship_ident.casefold() != route.ship.ship_ident.casefold():
        ship_match = False
    add(
        "ship_profile",
        ship_match,
        f"detected={snap.ship_type} (id={snap.ship_id}, ident={snap.ship_ident}), expected={route.ship.ship_type}",
    )

    cap_ok = snap.cargo_capacity > 0 and (
        route.ship.cargo_capacity is None or snap.cargo_capacity == route.ship.cargo_capacity
    )
    add(
        "cargo_capacity",
        cap_ok,
        f"loadout={snap.cargo_capacity} t, config={'auto' if route.ship.cargo_capacity is None else route.ship.cargo_capacity}",
    )
    add("adc_module", (not route.ship.require_adc) or snap.has_adc, f"ADC fitted={snap.has_adc}")
    add("sca_module", (not route.ship.require_sca) or snap.has_sca, f"SCA fitted={snap.has_sca}")
    add(
        "hud_profile",
        (not route.safety.require_calibrated_hud) or snap.hud_profile_verified,
        f"profile={snap.hud_profile_name}, verified={snap.hud_profile_verified}",
    )

    autonomous_any_docked = bool(
        route.autonomous.enabled and snap.docked and not snap.supercruise and snap.market_id and snap.cargo_count == 0
    )
    loc_ok = (
        in_space_resume
        or docked_at_dest
        or autonomous_any_docked
        or (
            snap.system.casefold() == origin.system.casefold()
            and snap.system_address == origin.system_address
            and (snap.station or "").casefold() == origin.station.casefold()
            and snap.market_id == origin.market_id
        )
    )
    add(
        "origin_station",
        loc_ok,
        (
            f"autonomous_start_at={snap.system}/{snap.station} (market={snap.market_id})"
            if autonomous_any_docked and not docked_at_dest and snap.market_id != origin.market_id
            else f"at={snap.system}/{snap.station} (market={snap.market_id}), expected={origin.system}/{origin.station} (market={origin.market_id})"
        ),
    )
    add(
        "credit_reserve",
        snap.balance >= route.limits.credit_reserve,
        f"balance={snap.balance:,} Cr, reserve={route.limits.credit_reserve:,} Cr",
    )
    add(
        "cargo_clean",
        not snap.has_mission_or_stolen_cargo,
        f"cargo={snap.cargo_count} t, mission_or_stolen={snap.has_mission_or_stolen_cargo}",
    )
    add(
        "fuel_tank",
        snap.fuel_capacity >= route.ship.min_fuel_tons and snap.fuel_main > 0,
        f"fuel={snap.fuel_main:.2f}/{snap.fuel_capacity:.2f} t (min={route.ship.min_fuel_tons:.2f} t)",
    )

    passed = all(c["ok"] for c in checks)
    return {
        "ok": passed,
        "route_name": route.route_name,
        "route_digest": route.digest,
        "detected_ship": snap.ship_type,
        "detected_cargo_capacity": snap.cargo_capacity,
        "checks": checks,
        "failed": [c for c in checks if not c["ok"]],
    }


class TradeLoopEngine:
    """Deterministic, checkpointed two-system autonomous trade loop controller."""

    def __init__(
        self,
        route: TradeLoopRoute,
        store: CheckpointStore,
        ports: TradeLoopPorts,
        *,
        monotonic=time.monotonic,
        wall_time=time.time,
    ):
        self.route = route
        self.store = store
        self.ports = ports
        self.monotonic = monotonic
        self.wall_time = wall_time
        self._started = 0.0
        self._baseline_hull: float | None = None
        self._resolved_capacity: int = route.ship.cargo_capacity or 0
        self._last_buy_unit: dict[str, int] = {}
        self._services_clean_this_dock: bool = False
        self._cycle_durations: list[float] = []
        self._last_auto_check_cycle: int = 0
        self._relocations_done: int = 0

    def _guard(self, snap: LiveSnapshot | None = None) -> None:
        stopped, reason = self.ports.should_stop()
        if stopped:
            raise LoopHalt(f"operator_or_hotkey_stop: {reason}", status="STOPPED")
        if self.monotonic() - self._started >= self.route.limits.max_runtime_seconds:
            raise LoopHalt("max_runtime_seconds_exceeded", status="STOPPED")
        if snap is not None:
            if not snap.foreground:
                raise LoopHalt("game_foreground_lost", status="STOPPED")
            if not snap.in_main_ship:
                raise LoopHalt("not_in_main_ship", status="BLOCKED")
            if self.route.safety.stop_on_interdiction and snap.interdicted:
                raise LoopHalt("interdiction_detected", status="BLOCKED")
            if self.route.safety.stop_on_heat_warning and snap.overheating:
                raise LoopHalt("overheating_detected", status="BLOCKED")
            if (
                self.route.safety.stop_on_hull_drop
                and self._baseline_hull is not None
                and snap.hull_pct < self._baseline_hull - 0.5
            ):
                raise LoopHalt(
                    f"hull_drop_detected({self._baseline_hull:.1f}%->{snap.hull_pct:.1f}%)",
                    status="BLOCKED",
                )

    def _make_result(self, status: str, reason: str, preflight: dict | None = None) -> RunResult:
        st = self.store.state
        assert st is not None
        stats = st.stats
        return RunResult(
            status=status,
            reason=reason,
            cycles_completed=int(stats.get("cycles_completed", 0)),
            legs_completed=int(stats.get("legs_completed", 0)),
            trades_committed=int(stats.get("trades_committed", 0)),
            jumps_completed=int(stats.get("jumps_completed", 0)),
            gross_trade_profit=int(stats.get("gross_trade_profit", 0)),
            service_spent=int(stats.get("service_spent", 0)),
            tons_delivered=int(stats.get("tons_delivered", 0)),
            final_phase=st.phase,
            checkpoint_path=str(self.store.checkpoint_path),
            preflight_report=preflight or {},
        )

    def _close_market_if_open(self) -> None:
        closer = getattr(self.ports, "close_market", None)
        if callable(closer):
            closer()

    def _dispatch_market_trade(self, *, keep_market_open: bool = False, **kwargs) -> TradeReceipt:
        try:
            return self.ports.execute_market_trade(keep_market_open=keep_market_open, **kwargs)
        except TypeError:
            return self.ports.execute_market_trade(**kwargs)

    def _run_station_services(self, tag: str, cycle: int, leg_index: int) -> LiveSnapshot:
        snap = self.ports.snapshot()
        self._guard(snap)
        if (
            self._services_clean_this_dock
            and snap.fuel_main >= (snap.fuel_capacity - 0.15)
            and snap.hull_pct >= 99.9
        ):
            return snap
        self._close_market_if_open()
        snap = self.ports.snapshot()
        self._guard(snap)
        quotes = self.ports.inspect_services(snap)
        spent_this_dock = 0
        for kind in ("refuel", "repair", "restock"):
            q = quotes.get(kind)
            if not q or not q.needed or q.already_full:
                continue
            if q.cost < 0 or spent_this_dock + q.cost > self.route.limits.service_budget_per_dock:
                raise LoopHalt(f"service_{kind}_exceeds_budget({q.cost})")
            if snap.balance - q.cost < self.route.limits.credit_reserve:
                raise LoopHalt(f"service_{kind}_breaches_credit_reserve")
            token = f"c{cycle}:l{leg_index}:{tag}:svc:{kind}"
            self.store.issue_action(
                PendingAction(
                    token=token,
                    kind=f"service_{kind}",
                    cycle=cycle,
                    leg_index=leg_index,
                    issued_wall=self.wall_time(),
                    baseline_cursor=snap.cursor,
                    details={"quoted_cost": q.cost},
                )
            )
            receipt = self.ports.perform_service(kind, q.cost, snap)
            # Allow 1 Cr Elite repair rounding discrepancy observed in real gameplay
            max_delta = 1 if kind == "repair" else 0
            if receipt.kind != kind or abs(receipt.cost - q.cost) > max_delta:
                raise LoopHalt(f"service_{kind}_receipt_cost_mismatch", status="UNCERTAIN_NEEDS_REVIEW")
            expected_bal = snap.balance - receipt.cost
            if abs(receipt.balance_after - expected_bal) > max_delta:
                raise LoopHalt(f"service_{kind}_balance_mismatch", status="UNCERTAIN_NEEDS_REVIEW")
            spent_this_dock += receipt.cost
            self.store.commit_action(
                token,
                event_ids=(receipt.event_id,),
                new_cursor=receipt.cursor,
                stats_delta={"service_spent": receipt.cost},
            )
            self.ports.log(f"[Cycle {cycle}] Service {kind} confirmed: {receipt.cost:,} Cr")
            snap = self.ports.snapshot()
            self._guard(snap)
            if kind == "repair":
                self._baseline_hull = snap.hull_pct
        if snap.fuel_main < self.route.ship.min_fuel_tons:
            raise LoopHalt(f"post_service_fuel_below_floor({snap.fuel_main:.2f}t < {self.route.ship.min_fuel_tons:.2f}t)")
        self._services_clean_this_dock = True
        return snap

    def _read_full_market(self, endpoint: StationEndpoint, fallback_commodities: tuple[str, ...]) -> dict[str, MarketQuote]:
        reader = getattr(self.ports, "read_station_market", None)
        if callable(reader):
            mkt = reader(endpoint)
            if isinstance(mkt, dict):
                return mkt
        out: dict[str, MarketQuote] = {}
        for comm in fallback_commodities:
            q = self.ports.open_and_read_market(endpoint, comm)
            out[q.commodity] = q
        return out

    def _get_cached_market(self, endpoint: StationEndpoint) -> dict[str, MarketQuote] | None:
        getter = getattr(self.ports, "get_cached_station_market", None)
        if callable(getter):
            try:
                cached = getter(endpoint, max_age_s=float(self.route.dynamic_trade.market_cache_max_age_s))
            except TypeError:
                cached = getter(endpoint)
            if isinstance(cached, dict) and cached:
                return cached
        return None

    def _run_market_sell(
        self,
        *,
        endpoint: StationEndpoint,
        incoming_order: CommodityOrder,
        outgoing_commodity: str | None = None,
        outgoing_destination: StationEndpoint | None = None,
        keep_market_open: bool = False,
        cycle: int,
        leg_index: int,
        tag: str,
    ) -> LiveSnapshot:
        snap = self.ports.snapshot()
        self._guard(snap)
        if snap.has_mission_or_stolen_cargo:
            raise LoopHalt("mission_or_stolen_cargo_present")
        if snap.cargo_count == 0:
            self.ports.log(f"[Cycle {cycle}] Hold empty at {endpoint.station}; skipping sell")
            return snap

        # Dynamic trade mode: sell all incoming commodities at live market prices (no per-item price floor)
        # while preserving cargo already bought at this origin for the upcoming leg.
        if self.route.dynamic_trade.enabled:
            station_mkt = self._read_full_market(endpoint, tuple(snap.cargo_items.keys()))
            dest_mkt = self._get_cached_market(outgoing_destination) if outgoing_destination is not None else None
            to_sell: list[tuple[str, int]] = []
            for comm, qty in list(snap.cargo_items.items()):
                if qty <= 0:
                    continue
                here_q = station_mkt.get(comm)
                # Keep cargo already purchased at this station for departure (e.g. resume after buy)
                if outgoing_destination is not None and here_q is not None and here_q.buy_price > 0:
                    if dest_mkt is not None:
                        dest_q = dest_mkt.get(comm)
                        if dest_q is not None and (dest_q.sell_price - here_q.buy_price) >= self.route.dynamic_trade.min_leg_profit_per_ton:
                            self.ports.log(
                                f"[Cycle {cycle}] Keeping {qty}t {comm} already loaded for {outgoing_destination.station}"
                            )
                            continue
                    elif outgoing_commodity and comm == outgoing_commodity and here_q.sell_price <= here_q.buy_price:
                        self.ports.log(
                            f"[Cycle {cycle}] Keeping {qty}t {comm} already loaded as outgoing cargo"
                        )
                        continue
                to_sell.append((comm, qty))

            if not to_sell:
                if not keep_market_open:
                    self._close_market_if_open()
                return snap

            for idx_s, (comm, qty) in enumerate(to_sell):
                snap = self.ports.snapshot()
                self._guard(snap)
                cur_qty = snap.cargo_items.get(comm, 0)
                if cur_qty <= 0:
                    continue
                quote = station_mkt.get(comm)
                if quote is None or quote.market_id != endpoint.market_id or quote.sell_price <= 0:
                    quote = self.ports.open_and_read_market(endpoint, comm)
                if quote.market_id != endpoint.market_id or quote.commodity != comm or quote.sell_price <= 0:
                    raise LoopHalt(f"cannot_sell_commodity_at_station({comm})")

                dyn_order = CommodityOrder(
                    commodity=comm,
                    display_name=quote.display_name or (incoming_order.display_name if comm == incoming_order.commodity else comm),
                    amount=cur_qty,
                    max_buy_price=1,
                    min_sell_price=1,
                    min_profit_per_ton=0,
                )
                token = f"c{cycle}:l{leg_index}:{tag}:sell:{comm}"
                self.store.issue_action(
                    PendingAction(
                        token=token,
                        kind="market_sell",
                        cycle=cycle,
                        leg_index=leg_index,
                        issued_wall=self.wall_time(),
                        baseline_cursor=snap.cursor,
                        details={
                            "station": endpoint.station,
                            "market_id": endpoint.market_id,
                            "commodity": comm,
                            "quantity": cur_qty,
                            "unit_price": quote.sell_price,
                        },
                    )
                )
                keep_open_now = keep_market_open or (idx_s + 1 < len(to_sell))
                receipt = self._dispatch_market_trade(
                    keep_market_open=keep_open_now,
                    endpoint=endpoint,
                    side="sell",
                    order=dyn_order,
                    quantity=cur_qty,
                    expected_unit_price=quote.sell_price,
                    expected_balance=snap.balance,
                    expected_cargo=snap.cargo_count,
                    cargo_capacity=self._resolved_capacity,
                    wait_timeout_s=self.route.limits.max_trade_receipt_wait_s,
                )
                if (
                    receipt.side != "sell"
                    or receipt.market_id != endpoint.market_id
                    or receipt.commodity != comm
                    or receipt.quantity != cur_qty
                    or receipt.unit_price <= 0
                    or receipt.total != receipt.quantity * receipt.unit_price
                    or receipt.cargo_after != snap.cargo_count - cur_qty
                    or receipt.balance_after != snap.balance + receipt.total - receipt.crew_wage
                ):
                    raise LoopHalt("sell_receipt_reconciliation_failed", status="UNCERTAIN_NEEDS_REVIEW")

                buy_unit = self._last_buy_unit.pop(comm, quote.sell_price)
                profit = (receipt.unit_price - buy_unit) * receipt.quantity - receipt.crew_wage
                self.store.commit_action(
                    token,
                    event_ids=(receipt.event_id,),
                    new_cursor=receipt.cursor,
                    stats_delta={
                        "trades_committed": 1,
                        "tons_delivered": receipt.quantity,
                        "gross_trade_profit": profit,
                    },
                    boundary={
                        "event": "sell_committed",
                        "station": endpoint.station,
                        "commodity": receipt.commodity,
                        "quantity": receipt.quantity,
                        "unit_price": receipt.unit_price,
                        "profit": profit,
                    },
                )
                self.ports.log(
                    f"[Cycle {cycle}] SOLD {receipt.quantity}t {receipt.commodity} @ {receipt.unit_price:,} Cr "
                    f"(+{profit:,} Cr net of buy)"
                )
            snap = self.ports.snapshot()
            self._guard(snap)
            return snap

        if (
            outgoing_commodity
            and outgoing_commodity != incoming_order.commodity
            and len(snap.cargo_items) == 1
            and snap.cargo_items.get(outgoing_commodity, 0) == snap.cargo_count
        ):
            self.ports.log(
                f"[Cycle {cycle}] Hold already loaded with outgoing {snap.cargo_count}t {outgoing_commodity}; skipping sell"
            )
            return snap
        carried = snap.cargo_items.get(incoming_order.commodity, 0)
        if carried != snap.cargo_count or len(snap.cargo_items) != 1:
            raise LoopHalt(f"unexpected_cargo_manifest_for_sell({snap.cargo_items}, expected={incoming_order.commodity})")

        quote = self.ports.open_and_read_market(endpoint, incoming_order.commodity)
        if quote.market_id != endpoint.market_id or quote.commodity != incoming_order.commodity:
            raise LoopHalt("market_sell_identity_mismatch")
        if quote.sell_price < incoming_order.min_sell_price:
            raise LoopHalt(
                f"sell_price_below_floor({quote.sell_price} < {incoming_order.min_sell_price})"
            )

        token = f"c{cycle}:l{leg_index}:{tag}:sell:{incoming_order.commodity}"
        self.store.issue_action(
            PendingAction(
                token=token,
                kind="market_sell",
                cycle=cycle,
                leg_index=leg_index,
                issued_wall=self.wall_time(),
                baseline_cursor=snap.cursor,
                details={
                    "station": endpoint.station,
                    "market_id": endpoint.market_id,
                    "commodity": incoming_order.commodity,
                    "quantity": carried,
                    "unit_price": quote.sell_price,
                },
            )
        )
        receipt = self._dispatch_market_trade(
            keep_market_open=keep_market_open,
            endpoint=endpoint,
            side="sell",
            order=incoming_order,
            quantity=carried,
            expected_unit_price=quote.sell_price,
            expected_balance=snap.balance,
            expected_cargo=snap.cargo_count,
            cargo_capacity=self._resolved_capacity,
            wait_timeout_s=self.route.limits.max_trade_receipt_wait_s,
        )
        if (
            receipt.side != "sell"
            or receipt.market_id != endpoint.market_id
            or receipt.commodity != incoming_order.commodity
            or receipt.quantity != carried
            or receipt.unit_price < incoming_order.min_sell_price
            or receipt.total != receipt.quantity * receipt.unit_price
            or receipt.cargo_after != 0
            or receipt.balance_after != snap.balance + receipt.total - receipt.crew_wage
        ):
            raise LoopHalt("sell_receipt_reconciliation_failed", status="UNCERTAIN_NEEDS_REVIEW")

        buy_unit = self._last_buy_unit.pop(incoming_order.commodity, incoming_order.max_buy_price)
        profit = (receipt.unit_price - buy_unit) * receipt.quantity - receipt.crew_wage
        self.store.commit_action(
            token,
            event_ids=(receipt.event_id,),
            new_cursor=receipt.cursor,
            stats_delta={
                "trades_committed": 1,
                "tons_delivered": receipt.quantity,
                "gross_trade_profit": profit,
            },
            boundary={
                "event": "sell_committed",
                "station": endpoint.station,
                "commodity": receipt.commodity,
                "quantity": receipt.quantity,
                "unit_price": receipt.unit_price,
                "profit": profit,
            },
        )
        self.ports.log(
            f"[Cycle {cycle}] SOLD {receipt.quantity}t {receipt.commodity} @ {receipt.unit_price:,} Cr "
            f"(+{profit:,} Cr net of buy)"
        )
        snap = self.ports.snapshot()
        self._guard(snap)
        return snap

    def _run_market_buy(self, leg: TradeLeg, cycle: int, leg_index: int) -> LiveSnapshot:
        snap = self.ports.snapshot()
        self._guard(snap)
        if snap.has_mission_or_stolen_cargo:
            raise LoopHalt("mission_or_stolen_cargo_present")

        if self.route.dynamic_trade.enabled:
            dyn = self.route.dynamic_trade
            free = self._resolved_capacity - snap.cargo_count
            if free <= 0:
                self._close_market_if_open()
                self.ports.log(f"[Cycle {cycle}] Hold already full ({snap.cargo_count}t); skipping dynamic buy")
                self.store.set_phase("PLOT_ROUTE", cursor=snap.cursor)
                return snap

            origin_mkt = self._read_full_market(leg.origin, (leg.order.commodity,))
            dest_mkt = self._get_cached_market(leg.destination)
            spendable = max(0, snap.balance - self.route.limits.credit_reserve)

            buy_plan: list[PlannedPurchase] = []
            if dest_mkt is not None:
                market_a = origin_mkt if leg_index == 0 else dest_mkt
                market_b = dest_mkt if leg_index == 0 else origin_mkt
                eval_res = evaluate_cycle_profitability(
                    market_a,
                    market_b,
                    cargo_capacity=self._resolved_capacity,
                    spendable_credits=spendable,
                    min_leg_profit_per_ton=dyn.min_leg_profit_per_ton,
                    max_commodities=dyn.max_commodities_per_leg,
                )
                proj_cycle = int(eval_res["cycle_profit"])
                if proj_cycle < dyn.min_cycle_profit:
                    raise LoopHalt(
                        f"cycle_profit_below_floor({proj_cycle:,} < {dyn.min_cycle_profit:,})",
                        status="BLOCKED",
                    )
                buy_plan, leg_profit = plan_leg_purchases(
                    origin_mkt,
                    dest_mkt,
                    free_capacity=free,
                    spendable_credits=spendable,
                    min_profit_per_ton=dyn.min_leg_profit_per_ton,
                    max_commodities=dyn.max_commodities_per_leg,
                )
                if not buy_plan:
                    if dyn.allow_empty_leg_if_cycle_profitable and proj_cycle >= dyn.min_cycle_profit:
                        self._close_market_if_open()
                        self.ports.log(
                            f"[Cycle {cycle}] No profitable commodity on {leg.name}, but full cycle profit "
                            f"{proj_cycle:,} Cr >= {dyn.min_cycle_profit:,} Cr — departing empty on this leg"
                        )
                        self.store.set_phase("PLOT_ROUTE", cursor=snap.cursor)
                        return snap
                    raise LoopHalt(f"no_profitable_commodity_for_{leg.name}", status="BLOCKED")

                plan_desc = ", ".join(
                    f"{p.quantity}t {p.display_name} (+{p.unit_profit:,}/t)" for p in buy_plan
                )
                self.ports.log(
                    f"[Cycle {cycle}] Dynamic trade plan ({leg.name}): {plan_desc} | "
                    f"leg +{leg_profit:,} Cr, projected cycle +{proj_cycle:,} Cr (floor {dyn.min_cycle_profit:,} Cr)"
                )
            else:
                # Cold start: destination station market not cached yet — buy configured seed commodity
                # (up to available stock) and cache destination market on arrival for full auto-selection.
                seed_q = origin_mkt.get(leg.order.commodity)
                if seed_q is None or seed_q.buy_price <= 0 or seed_q.stock <= 0:
                    raise LoopHalt(f"seed_commodity_unavailable_before_dest_cache({leg.order.commodity})", status="BLOCKED")
                affordable = spendable // seed_q.buy_price
                seed_qty = min(free, seed_q.stock, affordable)
                if seed_qty <= 0:
                    raise LoopHalt(
                        f"zero_buy_quantity(desired={free},stock={seed_q.stock},affordable={affordable})"
                    )
                buy_plan = [
                    PlannedPurchase(
                        commodity=seed_q.commodity,
                        display_name=seed_q.display_name or leg.order.display_name,
                        quantity=seed_qty,
                        buy_price=seed_q.buy_price,
                        expected_sell_price=max(seed_q.buy_price + 1, leg.order.min_sell_price),
                        unit_profit=max(1, leg.order.min_sell_price - seed_q.buy_price),
                        stock=seed_q.stock,
                    )
                ]
                self.ports.log(
                    f"[Cycle {cycle}] Destination market {leg.destination.station} not cached yet — "
                    f"buying seed {seed_qty}t {buy_plan[0].display_name} @ {seed_q.buy_price:,} Cr "
                    f"(will auto-optimize both legs after scanning {leg.destination.station})"
                )

            for idx_item, item in enumerate(buy_plan):
                snap = self.ports.snapshot()
                self._guard(snap)
                rem_space = self._resolved_capacity - snap.cargo_count
                rem_aff = max(0, (snap.balance - self.route.limits.credit_reserve) // item.buy_price)
                qty = min(item.quantity, rem_space, rem_aff)
                if qty <= 0:
                    break
                dyn_order = CommodityOrder(
                    commodity=item.commodity,
                    display_name=item.display_name,
                    amount=qty,
                    max_buy_price=item.buy_price,
                    min_sell_price=max(item.buy_price + 1, item.expected_sell_price),
                    min_profit_per_ton=0,
                )
                token = f"c{cycle}:l{leg_index}:buy:{item.commodity}"
                self.store.issue_action(
                    PendingAction(
                        token=token,
                        kind="market_buy",
                        cycle=cycle,
                        leg_index=leg_index,
                        issued_wall=self.wall_time(),
                        baseline_cursor=snap.cursor,
                        details={
                            "station": leg.origin.station,
                            "market_id": leg.origin.market_id,
                            "commodity": item.commodity,
                            "quantity": qty,
                            "unit_price": item.buy_price,
                            "rank": idx_item + 1,
                        },
                    )
                )
                receipt = self._dispatch_market_trade(
                    keep_market_open=(idx_item + 1 < len(buy_plan)),
                    endpoint=leg.origin,
                    side="buy",
                    order=dyn_order,
                    quantity=qty,
                    expected_unit_price=item.buy_price,
                    expected_balance=snap.balance,
                    expected_cargo=snap.cargo_count,
                    cargo_capacity=self._resolved_capacity,
                    wait_timeout_s=self.route.limits.max_trade_receipt_wait_s,
                )
                if (
                    receipt.side != "buy"
                    or receipt.market_id != leg.origin.market_id
                    or receipt.commodity != item.commodity
                    or receipt.quantity != qty
                    or receipt.unit_price != item.buy_price
                    or receipt.total != qty * item.buy_price
                    or receipt.cargo_after != snap.cargo_count + qty
                    or receipt.balance_after != snap.balance - receipt.total
                ):
                    raise LoopHalt("buy_receipt_reconciliation_failed", status="UNCERTAIN_NEEDS_REVIEW")

                self._last_buy_unit[item.commodity] = receipt.unit_price
                self.store.commit_action(
                    token,
                    event_ids=(receipt.event_id,),
                    new_cursor=receipt.cursor,
                    next_phase="PLOT_ROUTE" if idx_item + 1 == len(buy_plan) else "MARKET_BUY",
                    stats_delta={"trades_committed": 1},
                    boundary={
                        "event": "buy_committed",
                        "station": leg.origin.station,
                        "commodity": receipt.commodity,
                        "quantity": receipt.quantity,
                        "unit_price": receipt.unit_price,
                    },
                )
                self.ports.log(
                    f"[Cycle {cycle}] BOUGHT #{idx_item + 1} {receipt.quantity}t {receipt.commodity} "
                    f"@ {receipt.unit_price:,} Cr (total {receipt.total:,} Cr)"
                )

            self._close_market_if_open()
            snap = self.ports.snapshot()
            self._guard(snap)
            self.store.set_phase("PLOT_ROUTE", cursor=snap.cursor)
            return snap

        order = leg.order
        already_loaded = snap.cargo_items.get(order.commodity, 0)
        target_cap = self._resolved_capacity if order.amount is None else min(order.amount, self._resolved_capacity)
        if already_loaded >= target_cap and len(snap.cargo_items) == 1:
            self._close_market_if_open()
            self.ports.log(
                f"[Cycle {cycle}] Hold already loaded with {already_loaded}t {order.commodity}; skipping buy"
            )
            self.store.set_phase("PLOT_ROUTE", cursor=snap.cursor)
            return snap
        free = self._resolved_capacity - snap.cargo_count
        if free <= 0:
            raise LoopHalt("no_free_cargo_space_for_buy")
        quote = self.ports.open_and_read_market(leg.origin, order.commodity)
        if quote.market_id != leg.origin.market_id or quote.commodity != order.commodity:
            raise LoopHalt("market_buy_identity_mismatch")
        if quote.buy_price <= 0 or quote.buy_price > order.max_buy_price:
            raise LoopHalt(f"buy_price_above_ceiling({quote.buy_price} > {order.max_buy_price})")
        if order.min_sell_price - quote.buy_price < order.min_profit_per_ton:
            raise LoopHalt(
                f"projected_margin_below_floor({order.min_sell_price - quote.buy_price} < {order.min_profit_per_ton})"
            )

        desired = free if order.amount is None else min(order.amount, free)
        affordable = max(0, (snap.balance - self.route.limits.credit_reserve) // quote.buy_price)
        qty = min(desired, quote.stock, affordable)
        if qty <= 0:
            raise LoopHalt(
                f"zero_buy_quantity(desired={desired},stock={quote.stock},affordable={affordable})"
            )

        token = f"c{cycle}:l{leg_index}:buy:{order.commodity}"
        self.store.issue_action(
            PendingAction(
                token=token,
                kind="market_buy",
                cycle=cycle,
                leg_index=leg_index,
                issued_wall=self.wall_time(),
                baseline_cursor=snap.cursor,
                details={
                    "station": leg.origin.station,
                    "market_id": leg.origin.market_id,
                    "commodity": order.commodity,
                    "quantity": qty,
                    "unit_price": quote.buy_price,
                },
            )
        )
        receipt = self.ports.execute_market_trade(
            endpoint=leg.origin,
            side="buy",
            order=order,
            quantity=qty,
            expected_unit_price=quote.buy_price,
            expected_balance=snap.balance,
            expected_cargo=snap.cargo_count,
            cargo_capacity=self._resolved_capacity,
            wait_timeout_s=self.route.limits.max_trade_receipt_wait_s,
        )
        if (
            receipt.side != "buy"
            or receipt.market_id != leg.origin.market_id
            or receipt.commodity != order.commodity
            or receipt.quantity != qty
            or receipt.unit_price != quote.buy_price
            or receipt.total != qty * quote.buy_price
            or receipt.cargo_after != snap.cargo_count + qty
            or receipt.balance_after != snap.balance - receipt.total
        ):
            raise LoopHalt("buy_receipt_reconciliation_failed", status="UNCERTAIN_NEEDS_REVIEW")

        self._last_buy_unit[order.commodity] = receipt.unit_price
        self.store.commit_action(
            token,
            event_ids=(receipt.event_id,),
            new_cursor=receipt.cursor,
            next_phase="PLOT_ROUTE",
            stats_delta={"trades_committed": 1},
            boundary={
                "event": "buy_committed",
                "station": leg.origin.station,
                "commodity": receipt.commodity,
                "quantity": receipt.quantity,
                "unit_price": receipt.unit_price,
            },
        )
        self.ports.log(
            f"[Cycle {cycle}] BOUGHT {receipt.quantity}t {receipt.commodity} @ {receipt.unit_price:,} Cr "
            f"(total {receipt.total:,} Cr)"
        )
        snap = self.ports.snapshot()
        self._guard(snap)
        return snap

    def _run_flight_leg(self, leg: TradeLeg, cycle: int, leg_index: int) -> None:
        snap = self.ports.snapshot()
        self._guard(snap)
        already_in_dest_space = (
            not snap.docked
            and snap.system.casefold() == leg.destination.system.casefold()
            and snap.system_address == leg.destination.system_address
        )
        if already_in_dest_space:
            self.ports.log(
                f"[Cycle {cycle}] Already in destination system {leg.destination.system}; "
                f"proceeding directly to station approach ({leg.destination.station})"
            )
        else:
            # 1. Plot two-system route while safely docked (or in origin space)
            plot = self.ports.plot_system_route(leg.destination, leg.max_hops)
            if (
                not (1 <= plot.hops <= leg.max_hops)
                or not plot.route_systems
                or plot.route_systems[0].casefold() != leg.origin.system.casefold()
                or plot.route_systems[-1].casefold() != leg.destination.system.casefold()
            ):
                raise LoopHalt(f"invalid_plotted_route({plot.route_systems}, hops={plot.hops})")
            if snap.has_fuel_scoop and self.route.fuel_scoop.enabled:
                needed_fuel = max(0.5, snap.max_fuel_per_jump) + self.route.ship.min_fuel_tons
            else:
                needed_fuel = plot.hops * max(0.5, snap.max_fuel_per_jump) + self.route.ship.min_fuel_tons
            if snap.fuel_main < needed_fuel:
                raise LoopHalt(
                    f"insufficient_fuel_for_{plot.hops}_hops(have={snap.fuel_main:.2f}t,need={needed_fuel:.2f}t)"
                )
            self.store.set_phase("UNDOCK_AND_CLEAR", cursor=plot.cursor)
            self.ports.log(
                f"[Cycle {cycle}] Route plotted: {' -> '.join(plot.route_systems)} ({plot.hops} hop(s))"
            )

            # 2. Pre-departure re-check of fuel, repair, and restock, then undock via ADC
            snap = self.ports.snapshot()
            self._guard(snap)
            if snap.docked:
                self.store.set_phase("PRE_DEPARTURE_CHECK", cursor=snap.cursor)
                if (
                    not self._services_clean_this_dock
                    or snap.fuel_main < (snap.fuel_capacity - 0.15)
                    or snap.hull_pct < 99.5
                ):
                    snap = self._run_station_services(f"pre_depart_{leg.name}", cycle, leg_index)
                if snap.fuel_main < needed_fuel:
                    raise LoopHalt(
                        f"pre_departure_fuel_insufficient(have={snap.fuel_main:.2f}t,need={needed_fuel:.2f}t)"
                    )
                if self.route.safety.stop_on_hull_drop and snap.hull_pct < 99.5:
                    raise LoopHalt(f"pre_departure_hull_not_repaired({snap.hull_pct:.1f}%)")
                self.ports.log(
                    f"[Cycle {cycle}] Pre-departure check OK: fuel={snap.fuel_main:.2f}/{snap.fuel_capacity:.2f}t, "
                    f"hull={snap.hull_pct:.1f}%"
                )
                self.store.set_phase("UNDOCK_AND_CLEAR", cursor=snap.cursor)
                undock_token = f"c{cycle}:l{leg_index}:undock:{leg.origin.market_id}"
                self.store.issue_action(
                    PendingAction(
                        token=undock_token,
                        kind="undock",
                        cycle=cycle,
                        leg_index=leg_index,
                        issued_wall=self.wall_time(),
                        baseline_cursor=snap.cursor,
                        details={"origin": leg.origin.station},
                    )
                )
                undock = self.ports.request_undock_and_clear(leg.origin, self.route.limits.undock_queue_timeout_s)
                self._services_clean_this_dock = False
                if undock.market_id != leg.origin.market_id:
                    raise LoopHalt("undock_receipt_station_mismatch", status="UNCERTAIN_NEEDS_REVIEW")
                self.store.commit_action(
                    undock_token,
                    event_ids=(undock.event_id,),
                    new_cursor=undock.cursor,
                    next_phase="HYPERSPACE_JUMPS",
                )
                self.ports.log(f"[Cycle {cycle}] Undocked and clear from {leg.origin.station}")
            else:
                self.ports.log(f"[Cycle {cycle}] Already undocked in space; proceeding directly to hyperspace jumps")
                self.store.set_phase("HYPERSPACE_JUMPS", cursor=snap.cursor)

            # 3. Execute 1..max_hops hyperspace jumps (NO fuel scoop; safe star clearance only)
            hops_sequence = list(plot.route_systems[1:])
            for hop_idx, next_sys in enumerate(hops_sequence, start=1):
                snap = self.ports.snapshot()
                self._guard(snap)
                if snap.fuel_main < self.route.ship.min_fuel_tons:
                    raise LoopHalt(f"fuel_below_floor_before_jump({snap.fuel_main:.2f}t)")
                jump_token = f"c{cycle}:l{leg_index}:jump:{hop_idx}:{next_sys}"
                self.store.issue_action(
                    PendingAction(
                        token=jump_token,
                        kind="hyperspace_jump",
                        cycle=cycle,
                        leg_index=leg_index,
                        issued_wall=self.wall_time(),
                        baseline_cursor=snap.cursor,
                        details={"hop": hop_idx, "target_system": next_sys},
                    )
                )
                jr = self.ports.align_and_jump(next_sys, self.route.limits.jump_timeout_s)
                if jr.target_system.casefold() != next_sys.casefold():
                    raise LoopHalt(
                        f"jump_arrived_wrong_system(got={jr.target_system},expected={next_sys})",
                        status="UNCERTAIN_NEEDS_REVIEW",
                    )
                self.store.commit_action(
                    jump_token,
                    event_ids=(jr.event_id,),
                    new_cursor=jr.cursor,
                    stats_delta={"jumps_completed": 1},
                )
                self.ports.log(f"[Cycle {cycle}] Arrived in {jr.target_system} (fuel={jr.fuel_after:.2f}t)")
                # Clear star safely (with optional Fuel Scoop when fitted & needed)
                try:
                    self.ports.clear_star_after_jump(star_class=jr.star_class)
                except TypeError:
                    self.ports.clear_star_after_jump()
                snap = self.ports.snapshot()
                self._guard(snap)

        snap = self.ports.snapshot()
        self._guard(snap)
        if snap.system.casefold() != leg.destination.system.casefold() or snap.system_address != leg.destination.system_address:
            raise LoopHalt(f"wrong_destination_system({snap.system} != {leg.destination.system})")

        # 4. Select orbital station & Supercruise Approach (skip if already dropped in normal space at destination!)
        already_at_station_normal = False
        if not snap.docked and not snap.supercruise:
            if (
                snap.normal_space_station
                and snap.normal_space_station.casefold() == leg.destination.station.casefold()
            ):
                already_at_station_normal = True
                self.ports.log(
                    f"[Cycle {cycle}] Journal confirms ship is already in normal space at {leg.destination.station}; "
                    f"skipping SC approach and proceeding straight to docking"
                )
                self.store.set_phase("NORMAL_SPACE_APPROACH_AND_DOCK", cursor=snap.cursor)
            else:
                probe = self.ports.read_normal_range(leg.destination, require_settled_pair=False)
                if probe.verified and math.isfinite(probe.distance_km) and 0.0 < probe.distance_km <= 15.0:
                    already_at_station_normal = True
                    self.ports.log(
                        f"[Cycle {cycle}] Already in normal space {probe.distance_km:.2f} km from {leg.destination.station}; "
                        f"skipping SC approach and proceeding straight to docking"
                    )
                    self.store.set_phase("NORMAL_SPACE_APPROACH_AND_DOCK", cursor=snap.cursor)

        if not already_at_station_normal:
            self.store.set_phase("SELECT_STATION_AND_SC_APPROACH", cursor=snap.cursor)
            exit_rcpt = self.ports.select_and_approach_station(
                leg.destination,
                use_sca=self.route.ship.require_sca,
                timeout_s=self.route.limits.sc_approach_timeout_s,
                allow_occlusion_bypass=self.route.safety.allow_occlusion_bypass,
            )
            if (
                exit_rcpt.system_address != leg.destination.system_address
                or exit_rcpt.market_id != leg.destination.market_id
                or exit_rcpt.station.casefold() != leg.destination.station.casefold()
            ):
                raise LoopHalt("sc_exit_wrong_station", status="UNCERTAIN_NEEDS_REVIEW")
            self.store.set_phase(
                "NORMAL_SPACE_APPROACH_AND_DOCK",
                cursor=exit_rcpt.cursor,
                boundary={"event": "station_exit", "station": exit_rcpt.station, "body_id": exit_rcpt.body_id},
            )
            self.ports.log(f"[Cycle {cycle}] Exited SC at {exit_rcpt.station} (Body {exit_rcpt.body_id})")

        # 5. Normal-space controlled range approach (>7.5 km -> <=7.5 km) + verified docking
        snap = self.ports.snapshot()
        self._guard(snap)
        if snap.supercruise or snap.docked:
            raise LoopHalt("expected_normal_space_after_sc_exit")

        rng = self.ports.read_normal_range(leg.destination, require_settled_pair=False)
        if not rng.verified or not math.isfinite(rng.distance_km):
            raise LoopHalt("normal_space_range_unverified")

        steps = 0
        while rng.distance_km > 7.5:
            if rng.distance_km > 15.0:
                raise LoopHalt(f"station_distance_too_far({rng.distance_km:.2f} km > 15 km)")
            if steps >= self.route.limits.max_approach_steps:
                raise LoopHalt(f"approach_step_budget_exceeded(dist={rng.distance_km:.2f} km)")
            steps += 1
            prev_km = rng.distance_km
            self.ports.log(
                f"[Cycle {cycle}] Controlled approach step {steps}/{self.route.limits.max_approach_steps}: "
                f"{prev_km:.2f} km -> <=7.5 km"
            )
            nxt = self.ports.bounded_approach_step(leg.destination, prev_km, 6.8)
            snap = self.ports.snapshot()
            self._guard(snap)
            if not nxt.verified or not math.isfinite(nxt.distance_km) or nxt.speed_mps > 1.0:
                raise LoopHalt("post_approach_step_unsettled")
            if nxt.distance_km >= prev_km - 0.1:
                raise LoopHalt(f"approach_made_no_progress({prev_km:.2f}->{nxt.distance_km:.2f} km)")
            if nxt.distance_km < 3.0:
                raise LoopHalt(f"approach_too_close_to_station({nxt.distance_km:.2f} km)")
            rng = nxt

        # Two fresh consecutive settled observations <= 7.5 km and <= 1 m/s before requesting docking
        settled = self.ports.read_normal_range(leg.destination, require_settled_pair=True)
        if (
            not settled.verified
            or not settled.settled_pair
            or not (0.0 < settled.distance_km <= 7.5)
            or settled.speed_mps > 1.0
        ):
            raise LoopHalt(
                f"dock_range_gate_failed(dist={settled.distance_km},speed={settled.speed_mps},pair={settled.settled_pair})"
            )

        dock_token = f"c{cycle}:l{leg_index}:dock:{leg.destination.market_id}"
        self.store.issue_action(
            PendingAction(
                token=dock_token,
                kind="dock_request",
                cycle=cycle,
                leg_index=leg_index,
                issued_wall=self.wall_time(),
                baseline_cursor=snap.cursor,
                details={"station": leg.destination.station, "distance_km": settled.distance_km},
            )
        )
        dock = self.ports.request_docking_and_wait(leg.destination, self.route.limits.dock_queue_timeout_s)
        self._services_clean_this_dock = False
        if dock.market_id != leg.destination.market_id or dock.station.casefold() != leg.destination.station.casefold():
            raise LoopHalt("docked_wrong_station", status="UNCERTAIN_NEEDS_REVIEW")
        self.store.commit_action(
            dock_token,
            event_ids=(dock.request_event_id, dock.grant_event_id, dock.docked_event_id),
            new_cursor=dock.cursor,
            stats_delta={"legs_completed": 1},
            boundary={"event": "docked", "station": dock.station, "pad": dock.landing_pad},
        )
        self.ports.log(f"[Cycle {cycle}] Docked at {dock.station} (Pad {dock.landing_pad})")

    def _current_cycle_seconds_estimate(self) -> float:
        if self._cycle_durations:
            return max(180.0, sum(self._cycle_durations[-5:]) / len(self._cycle_durations[-5:]))
        return 960.0

    def _maybe_relocate_autonomous(
        self,
        *,
        cycle: int,
        current_endpoint: StationEndpoint,
        force: bool = False,
        departure: LiveSnapshot | None = None,
    ) -> bool:
        """Evaluate Spansh trade loops and relocate when net gain exceeds relocation loss
        (or when current route has exhausted below min_cycle_profit).
        Returns True if active route was switched and ship is now docked at new origin A.
        """
        auto = self.route.autonomous
        dyn = self.route.dynamic_trade
        if not auto.enabled:
            return False
        discover_fn = getattr(self.ports, "discover_better_route", None)
        if not callable(discover_fn):
            return False

        snap = self.ports.snapshot()
        self._guard(snap)
        def verify_departure(now: LiveSnapshot) -> None:
            if departure is not None and (
                not _can_recover_empty_departure(self.route, now)
                or now.verified_departure != current_endpoint
                or now.destination_system_address != departure.destination_system_address
                or now.ship_id != departure.ship_id or now.balance != departure.balance
            ):
                raise LoopHalt("empty_departure_evidence_changed")

        verify_departure(snap)
        if (not snap.docked and departure is None) or snap.cargo_count > 0:
            return False

        # Compute live/cached current route profitability first (or 0 if starting away from configured loop)
        on_configured_loop = snap.market_id in (
            self.route.outbound.origin.market_id,
            self.route.outbound.destination.market_id,
        )
        if departure is not None or not on_configured_loop:
            cur_profit = 0
        else:
            other_endpoint = (
                self.route.outbound.destination
                if current_endpoint.market_id == self.route.outbound.origin.market_id
                else self.route.outbound.origin
            )
            spendable = max(0, snap.balance - self.route.limits.credit_reserve)
            origin_mkt = self._read_full_market(
                current_endpoint,
                (self.route.outbound.order.commodity, self.route.return_leg.order.commodity),
            )
            other_mkt = self._get_cached_market(other_endpoint)
            if other_mkt is not None:
                ev_cur = evaluate_cycle_profitability(
                    origin_mkt,
                    other_mkt,
                    cargo_capacity=self._resolved_capacity,
                    spendable_credits=spendable,
                    min_leg_profit_per_ton=dyn.min_leg_profit_per_ton,
                    max_commodities=dyn.max_commodities_per_leg,
                )
                cur_profit = int(ev_cur["cycle_profit"])
            else:
                # No destination cache yet — do not assume exhausted unless forced
                cur_profit = max(dyn.min_cycle_profit, 1)

        cur_exhausted = cur_profit < dyn.min_cycle_profit
        due_periodic = force or (cycle - self._last_auto_check_cycle >= auto.check_every_cycles)
        if not cur_exhausted and not due_periodic:
            return False

        self._last_auto_check_cycle = cycle

        from autonomous_route_discovery import build_route_for_candidate

        for reloc_try in range(2):
            snap = self.ports.snapshot()
            self._guard(snap)
            try:
                decision = discover_fn(
                    snap=snap,
                    current_route=self.route,
                    current_cycle_profit=cur_profit,
                    current_cycle_seconds=self._current_cycle_seconds_estimate(),
                )
            except Exception as exc:
                self.ports.log(f"[AUTO] Route discovery failed ({exc}); staying on current route")
                return False

            if not decision.should_switch or decision.best_candidate is None:
                self.ports.log(f"[AUTO] {decision.reason}")
                return False

            cand = decision.best_candidate
            if departure is not None:
                snap = self.ports.snapshot()
                self._guard(snap)
                verify_departure(snap)
            self.ports.log(f"[AUTO] Switching route: {decision.reason}")
            self._close_market_if_open()

            new_route = build_route_for_candidate(self.route, cand)
            seeder = getattr(self.ports, "seed_cached_station_market", None)
            if callable(seeder):
                seeder(cand.station_b.market_id, cand.station_b.station, cand.station_b.quotes)

            target_a = cand.station_a.to_endpoint()
            already_at_a = snap.docked and snap.market_id == target_a.market_id
            if not already_at_a:
                reloc_origin = StationEndpoint(
                    system=snap.system,
                    system_address=snap.system_address,
                    station=snap.station or current_endpoint.station,
                    market_id=snap.market_id or current_endpoint.market_id,
                    body_id=None,
                )
                reloc_leg = TradeLeg(
                    name="relocate",
                    origin=reloc_origin,
                    destination=target_a,
                    order=new_route.outbound.order,
                    max_hops=max(2, auto.max_relocation_hops),
                )
                self.store.set_phase("AUTONOMOUS_RELOCATE", cycle=cycle, leg_index=0)
                self._run_flight_leg(reloc_leg, cycle, leg_index=0)
                self._run_station_services("reloc_arrive", cycle, 0)
                departure = None

            # Verify live Market.json at new origin A against candidate B forecast
            live_a_mkt = self._read_full_market(
                target_a,
                (new_route.outbound.order.commodity, new_route.return_leg.order.commodity),
            )
            snap_a = self.ports.snapshot()
            self._guard(snap_a)
            ev_live = evaluate_cycle_profitability(
                live_a_mkt,
                cand.station_b.quotes,
                cargo_capacity=self._resolved_capacity,
                spendable_credits=max(0, snap_a.balance - self.route.limits.credit_reserve),
                min_leg_profit_per_ton=dyn.min_leg_profit_per_ton,
                max_commodities=dyn.max_commodities_per_leg,
            )
            live_proj = int(ev_live["cycle_profit"])
            if live_proj < dyn.min_cycle_profit:
                self.ports.log(
                    f"[AUTO] Live market at {target_a.station} projected only {live_proj:,} Cr "
                    f"(< floor {dyn.min_cycle_profit:,} Cr; stale EDDN data) — blacklisting pair!"
                )
                bl_fn = getattr(self.ports, "blacklist_route", None)
                if callable(bl_fn):
                    bl_fn(
                        cand.station_a.market_id,
                        cand.station_b.market_id,
                        reason=f"live_below_floor({live_proj})",
                        cooldown_s=auto.blacklist_cooldown_s,
                    )
                cur_profit = 0
                cur_exhausted = True
                current_endpoint = target_a
                continue

            self.route = new_route
            if hasattr(self.ports, "route"):
                self.ports.route = new_route
            self._cycle_durations.clear()
            self._relocations_done += 1
            self.ports.log(
                f"[AUTO] Active loop switched (#{self._relocations_done}): "
                f"{new_route.outbound.origin.system}/{new_route.outbound.origin.station} <-> "
                f"{new_route.outbound.destination.system}/{new_route.outbound.destination.station} "
                f"(live-verified projected cycle +{live_proj:,} Cr)"
            )
            return True

        return False

    def run(self) -> RunResult:
        """Execute configured trade loop cycles from checkpoint to terminal state."""
        self._started = self.monotonic()
        preflight: dict = {}
        try:
            st = self.store.ensure_resumable()
        except StoreError as exc:
            return self._make_result("UNCERTAIN_NEEDS_REVIEW", str(exc))

        try:
            snap = self.ports.snapshot()
            self._guard(snap)
            start_leg = self.route.leg(st.leg_index)
            if (snap.verified_departure and snap.in_danger and not self.route.safety.dry_run
                    and self.route.autonomous.enabled and hasattr(self.ports, "wait_departure_scan")):
                snap = self.ports.wait_departure_scan(snap, self._guard)
                self._guard(snap)
            preflight = evaluate_preflight(self.route, snap, expected_origin=start_leg.origin)
            if not preflight["ok"]:
                failed_names = ", ".join(f"{c['check']}({c['detail']})" for c in preflight["failed"])
                raise LoopHalt(f"preflight_failed: {failed_names}", status="BLOCKED")

            self._resolved_capacity = snap.cargo_capacity
            self._baseline_hull = snap.hull_pct
            if self.route.safety.dry_run:
                self.store.mark_terminal("COMPLETED", "dry_run_preflight_passed")
                return self._make_result("COMPLETED", "dry_run_preflight_passed", preflight)

            # Only after ensure_resumable, preflight and the dry-run exit.
            # A relocation can open the galaxy map before any station services.
            if snap.docked and snap.gui_focus == 5:
                snap = self.ports.restore_station_menu(snap, self._guard)
                self._guard(snap)
            start_cycle = st.cycle
            start_leg_idx = st.leg_index
            if _can_recover_empty_departure(self.route, snap):
                if snap.dropped_at_primary:
                    self.ports.recover_star_drop()
                    after = self.ports.snapshot()
                    self._guard(after)
                    if (not after.supercruise or after.system_address != snap.system_address
                            or not _can_recover_empty_departure(self.route, after)
                            or after.destination_system_address != snap.destination_system_address):
                        raise LoopHalt("star_escape_not_confirmed")
                    snap = after
                elif snap.supercruise:
                    self.ports.clear_star_after_jump(star_class=snap.last_star_class)
                    after = self.ports.snapshot()
                    self._guard(after)
                    if (not _can_recover_empty_departure(self.route, after)
                            or after.verified_departure != snap.verified_departure
                            or after.destination_system_address != snap.destination_system_address):
                        raise LoopHalt("empty_relocation_changed_during_star_clear")
                    snap = after
                self.ports.log("[AUTO] Re-evaluating interrupted empty relocation from current system")
                if not self._maybe_relocate_autonomous(
                    cycle=start_cycle, current_endpoint=snap.verified_departure, force=True, departure=snap,
                ):
                    raise LoopHalt("autonomous_no_viable_route_from_space")
                snap = self.ports.snapshot()
                self._guard(snap)
                if not snap.docked or snap.market_id != self.route.outbound.origin.market_id or snap.cargo_count:
                    raise LoopHalt("empty_departure_arrival_not_verified")
                start_leg_idx = 0
            if start_leg_idx == 0 and _is_docked_at_destination(self.route, snap):
                self.ports.log(
                    f"[Cycle {start_cycle}] Already docked at destination station {snap.station}; "
                    f"resuming directly on return leg (sell -> buy -> return home)"
                )
                start_leg_idx = 1
            elif start_leg_idx == 0 and _can_resume_in_space_return(self.route, snap):
                cargo_str = ", ".join(f"{q}t {c}" for c, q in sorted(snap.cargo_items.items())) or self.route.return_leg.order.commodity
                self.ports.log(
                    f"[Cycle {start_cycle}] Already in space carrying return cargo ({cargo_str}); "
                    f"resuming directly on return leg"
                )
                start_leg_idx = 1
            elif (
                self.route.autonomous.enabled
                and snap.docked
                and snap.market_id
                and snap.market_id not in (self.route.outbound.origin.market_id, self.route.outbound.destination.market_id)
            ):
                self.ports.log(
                    f"[AUTO] Starting autonomous mode from {snap.system}/{snap.station} — searching best trade loop..."
                )
                cur_ep = StationEndpoint(
                    system=snap.system,
                    system_address=snap.system_address,
                    station=snap.station or "Unknown",
                    market_id=snap.market_id,
                    body_id=None,
                )
                if not self._maybe_relocate_autonomous(cycle=start_cycle, current_endpoint=cur_ep, force=True):
                    raise LoopHalt("autonomous_no_viable_route_from_current_station", status="BLOCKED")
                start_leg_idx = 0

            for cycle in range(start_cycle, self.route.limits.cycles + 1):
                cycle_started = self.monotonic()
                leg_idx = start_leg_idx if cycle == start_cycle else 0
                cycle_is_full = (leg_idx == 0)
                while leg_idx < 2:
                    leg = self.route.leg(leg_idx)
                    cur_snap = self.ports.snapshot()
                    self._guard(cur_snap)
                    self.ports.log(
                        f"=== Cycle {cycle}/{self.route.limits.cycles} | Leg {leg.name}: "
                        f"{leg.origin.system}/{leg.origin.station} -> {leg.destination.system}/{leg.destination.station} ==="
                    )

                    if cur_snap.docked:
                        # Services at origin (refuel/repair/restock)
                        self.store.set_phase("STATION_SERVICES", cycle=cycle, leg_index=leg_idx)
                        self._run_station_services(f"origin_{leg.name}", cycle, leg_idx)

                        # Sell incoming cargo (if carrying cargo from previous leg); keep market open for immediate buy!
                        self.store.set_phase("MARKET_SELL", cycle=cycle, leg_index=leg_idx)
                        incoming_order = self.route.return_leg.order if leg_idx == 0 else self.route.outbound.order
                        self._run_market_sell(
                            endpoint=leg.origin,
                            incoming_order=incoming_order,
                            outgoing_commodity=leg.order.commodity,
                            outgoing_destination=leg.destination,
                            keep_market_open=True,
                            cycle=cycle,
                            leg_index=leg_idx,
                            tag=f"origin_{leg.name}",
                        )

                        # Autonomous mode: after selling (hold is 0t), check if relocating to a better loop pays off!
                        if self._maybe_relocate_autonomous(
                            cycle=cycle,
                            current_endpoint=leg.origin,
                            force=(cycle == start_cycle and leg_idx == start_leg_idx and not self._relocations_done),
                        ):
                            leg_idx = 0
                            leg = self.route.leg(0)
                            cycle_started = self.monotonic()
                            cycle_is_full = True
                            self.ports.log(
                                f"=== Cycle {cycle}/{self.route.limits.cycles} | New Leg {leg.name}: "
                                f"{leg.origin.system}/{leg.origin.station} -> {leg.destination.system}/{leg.destination.station} ==="
                            )

                        # Buy outbound/return commodity
                        self.store.set_phase("MARKET_BUY", cycle=cycle, leg_index=leg_idx)
                        self._run_market_buy(leg, cycle, leg_idx)
                    else:
                        cycle_is_full = False
                        self.ports.log(f"[Cycle {cycle}] Resuming mid-leg from space with loaded {leg.order.commodity}")
                        self.store.set_phase("PLOT_ROUTE", cycle=cycle, leg_index=leg_idx)

                    # Fly leg: plot route -> undock -> 1..2 jumps -> SC/SCA -> controlled approach -> ADC dock
                    self._run_flight_leg(leg, cycle, leg_idx)
                    leg_idx += 1

                # Close cycle cleanly back at Station A: refuel/service + sell return cargo -> hold 0 t!
                home = self.route.outbound.origin
                self.store.set_phase("CYCLE_CLOSE_SERVICES", cycle=cycle, leg_index=0)
                self._run_station_services("cycle_close", cycle, 1)
                self.store.set_phase("CYCLE_CLOSE_SELL", cycle=cycle, leg_index=0)
                self._run_market_sell(
                    endpoint=home,
                    incoming_order=self.route.return_leg.order,
                    keep_market_open=(cycle < self.route.limits.cycles),
                    cycle=cycle,
                    leg_index=1,
                    tag="cycle_close",
                )
                if cycle_is_full:
                    cycle_elapsed = max(60.0, self.monotonic() - cycle_started)
                    self._cycle_durations.append(cycle_elapsed)
                self.store.set_phase(
                    "CYCLE_COMPLETE",
                    cycle=cycle,
                    leg_index=0,
                    stats_delta={"cycles_completed": 1},
                    boundary={"event": "cycle_completed", "cycle": cycle, "station": home.station},
                )
                self.ports.log(f"=== Cycle {cycle}/{self.route.limits.cycles} COMPLETE at {home.station} ===")

            self.store.mark_terminal("COMPLETED", f"all_{self.route.limits.cycles}_cycles_completed")
            return self._make_result("COMPLETED", f"all_{self.route.limits.cycles}_cycles_completed", preflight)

        except LoopHalt as exc:
            self.ports.emergency_halt(exc.reason)
            self.store.mark_terminal(exc.status, exc.reason)
            self.ports.log(f"HALT [{exc.status}]: {exc.reason}")
            return self._make_result(exc.status, exc.reason, preflight)
        except Exception as exc:
            reason = f"unexpected_error: {type(exc).__name__}: {exc}"
            self.ports.emergency_halt(reason)
            status = "UNCERTAIN_NEEDS_REVIEW" if self.store.state and self.store.state.pending_action else "BLOCKED"
            self.store.mark_terminal(status, reason)
            self.ports.log(f"HALT [{status}]: {reason}")
            return self._make_result(status, reason, preflight)
