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
from typing import Protocol

from trade_loop_config import CommodityOrder, StationEndpoint, TradeLeg, TradeLoopRoute
from trade_loop_store import CheckpointStore, PendingAction, StoreError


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


def _can_resume_in_space_outbound(route: TradeLoopRoute, snap: LiveSnapshot, origin: StationEndpoint) -> bool:
    """Allow safe continuation from space in System A OR System B when outbound cargo is already loaded."""
    if snap.docked or not snap.in_main_ship:
        return False
    out_item = route.outbound.order.commodity
    loaded = snap.cargo_items.get(out_item, 0)
    if not (loaded > 0 and len(snap.cargo_items) == 1 and loaded == snap.cargo_count):
        return False
    dest = route.outbound.destination
    in_origin = snap.system.casefold() == origin.system.casefold() and snap.system_address == origin.system_address
    in_dest = snap.system.casefold() == dest.system.casefold() and snap.system_address == dest.system_address
    return in_origin or in_dest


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
    in_space_resume = _can_resume_in_space_outbound(route, snap, origin)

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
        f"in_space_resume({snap.cargo_count}t {route.outbound.order.commodity})" if in_space_resume else f"docked={snap.docked}, station={snap.station}",
    )
    add(
        "safe_flags",
        not (snap.interdicted or snap.overheating or (snap.in_danger and not in_space_resume)),
        f"interdicted={snap.interdicted}, in_danger={snap.in_danger}, overheating={snap.overheating}",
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

    loc_ok = (
        in_space_resume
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
        f"at={snap.system}/{snap.station} (market={snap.market_id}), expected={origin.system}/{origin.station} (market={origin.market_id})",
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

    def _run_station_services(self, tag: str, cycle: int, leg_index: int) -> LiveSnapshot:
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

    def _run_market_sell(
        self,
        *,
        endpoint: StationEndpoint,
        incoming_order: CommodityOrder,
        outgoing_commodity: str | None = None,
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

        self._services_clean_this_dock = False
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
        receipt = self.ports.execute_market_trade(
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
        order = leg.order
        already_loaded = snap.cargo_items.get(order.commodity, 0)
        target_cap = self._resolved_capacity if order.amount is None else min(order.amount, self._resolved_capacity)
        if already_loaded >= target_cap and len(snap.cargo_items) == 1:
            self.ports.log(
                f"[Cycle {cycle}] Hold already loaded with {already_loaded}t {order.commodity}; skipping buy"
            )
            self.store.set_phase("PLOT_ROUTE", cursor=snap.cursor)
            return snap
        free = self._resolved_capacity - snap.cargo_count
        if free <= 0:
            raise LoopHalt("no_free_cargo_space_for_buy")
        self._services_clean_this_dock = False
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
                # Clear star safely before next hop or station approach
                self.ports.clear_star_after_jump()
                snap = self.ports.snapshot()
                self._guard(snap)

        snap = self.ports.snapshot()
        self._guard(snap)
        if snap.system.casefold() != leg.destination.system.casefold() or snap.system_address != leg.destination.system_address:
            raise LoopHalt(f"wrong_destination_system({snap.system} != {leg.destination.system})")

        # 4. Select orbital station & Supercruise Approach (native SCA + StationApproachGuard)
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
            preflight = evaluate_preflight(self.route, snap, expected_origin=start_leg.origin)
            if not preflight["ok"]:
                failed_names = ", ".join(f"{c['check']}({c['detail']})" for c in preflight["failed"])
                raise LoopHalt(f"preflight_failed: {failed_names}", status="BLOCKED")

            self._resolved_capacity = snap.cargo_capacity
            self._baseline_hull = snap.hull_pct
            if self.route.safety.dry_run:
                self.store.mark_terminal("COMPLETED", "dry_run_preflight_passed")
                return self._make_result("COMPLETED", "dry_run_preflight_passed", preflight)

            start_cycle = st.cycle
            start_leg_idx = st.leg_index

            for cycle in range(start_cycle, self.route.limits.cycles + 1):
                for leg_idx in range(start_leg_idx if cycle == start_cycle else 0, 2):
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

                        # Sell incoming cargo (if carrying cargo from previous leg)
                        self.store.set_phase("MARKET_SELL", cycle=cycle, leg_index=leg_idx)
                        incoming_order = self.route.return_leg.order if leg_idx == 0 else self.route.outbound.order
                        self._run_market_sell(
                            endpoint=leg.origin,
                            incoming_order=incoming_order,
                            outgoing_commodity=leg.order.commodity,
                            cycle=cycle,
                            leg_index=leg_idx,
                            tag=f"origin_{leg.name}",
                        )

                        # Buy outbound/return commodity
                        self.store.set_phase("MARKET_BUY", cycle=cycle, leg_index=leg_idx)
                        self._run_market_buy(leg, cycle, leg_idx)
                    else:
                        self.ports.log(f"[Cycle {cycle}] Resuming mid-leg from space with loaded {leg.order.commodity}")
                        self.store.set_phase("PLOT_ROUTE", cycle=cycle, leg_index=leg_idx)

                    # Fly leg: plot route -> undock -> 1..2 jumps -> SC/SCA -> controlled approach -> ADC dock
                    self._run_flight_leg(leg, cycle, leg_idx)

                # Close cycle cleanly back at Station A: refuel/service + sell return cargo -> hold 0 t!
                home = self.route.outbound.origin
                self.store.set_phase("CYCLE_CLOSE_SERVICES", cycle=cycle, leg_index=0)
                self._run_station_services("cycle_close", cycle, 1)
                self.store.set_phase("CYCLE_CLOSE_SELL", cycle=cycle, leg_index=0)
                self._run_market_sell(
                    endpoint=home,
                    incoming_order=self.route.return_leg.order,
                    cycle=cycle,
                    leg_index=1,
                    tag="cycle_close",
                )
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
