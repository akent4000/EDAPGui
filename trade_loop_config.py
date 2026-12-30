"""Strict two-system autonomous trade loop route configuration.

Pure parsing and validation only; no game I/O, network calls, or input dispatch.
Enforces closed A <-> B orbital station loop between two distinct star systems
with explicit price guards, credit reserve, fuel floor, and safety bounds.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import re

SCHEMA_VERSION = "edap.trade-loop-route.v1"
COMMODITY_RE = re.compile(r"^[a-z0-9_]{1,60}$")
HEX64_RE = re.compile(r"^[a-f0-9]{64}$")
MAX_CONFIG_BYTES = 262_144


class ConfigError(ValueError):
    """Raised when a trade loop configuration is invalid or unsafe."""


def _need(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def _strict_loads(raw: str) -> dict:
    _need(isinstance(raw, str) and 0 < len(raw) <= MAX_CONFIG_BYTES, "invalid or oversized config JSON")

    def _no_dups(pairs):
        out = {}
        for k, v in pairs:
            _need(k not in out, f"duplicate JSON key: {k}")
            out[k] = v
        return out

    def _bad_const(val):
        raise ConfigError(f"non-finite JSON constant: {val}")

    try:
        obj = json.loads(raw, object_pairs_hook=_no_dups, parse_constant=_bad_const)
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError(f"invalid JSON: {exc}") from exc
    _need(isinstance(obj, dict), "root config must be a JSON object")
    return obj


def _req_str(d: dict, key: str, *, max_len: int = 120) -> str:
    val = d.get(key)
    _need(
        isinstance(val, str)
        and val.strip() == val
        and 0 < len(val) <= max_len
        and not any(ord(c) < 32 for c in val),
        f"invalid string field: {key}",
    )
    return val


def _opt_str(d: dict, key: str, *, max_len: int = 120) -> str | None:
    val = d.get(key)
    if val is None or val == "":
        return None
    _need(
        isinstance(val, str)
        and val.strip() == val
        and 0 < len(val) <= max_len
        and not any(ord(c) < 32 for c in val),
        f"invalid optional string field: {key}",
    )
    return val


def _req_int(d: dict, key: str, lo: int, hi: int = 10**15) -> int:
    val = d.get(key)
    _need(type(val) is int and lo <= val <= hi, f"invalid integer field {key} (expected {lo}..{hi})")
    return val


def _opt_int(d: dict, key: str, lo: int, hi: int = 10**15) -> int | None:
    val = d.get(key)
    if val is None:
        return None
    _need(type(val) is int and lo <= val <= hi, f"invalid optional integer field {key}")
    return val


def _req_num(d: dict, key: str, lo: float, hi: float) -> float:
    val = d.get(key)
    _need(
        type(val) in (int, float) and math.isfinite(val) and lo <= float(val) <= hi,
        f"invalid numeric field {key} (expected {lo}..{hi})",
    )
    return float(val)


def _req_bool(d: dict, key: str, default: bool | None = None) -> bool:
    if key not in d and default is not None:
        return default
    val = d.get(key)
    _need(type(val) is bool, f"invalid boolean field: {key}")
    return val


def _req_dict(d: dict, key: str) -> dict:
    val = d.get(key)
    _need(isinstance(val, dict), f"missing or invalid object field: {key}")
    return val


@dataclass(frozen=True)
class StationEndpoint:
    system: str
    system_address: int
    station: str
    market_id: int
    body_id: int | None = None

    def same_station(self, other: "StationEndpoint") -> bool:
        return (
            self.system.casefold() == other.system.casefold()
            and self.system_address == other.system_address
            and self.station.casefold() == other.station.casefold()
            and self.market_id == other.market_id
            and (self.body_id is None or other.body_id is None or self.body_id == other.body_id)
        )


@dataclass(frozen=True)
class CommodityOrder:
    commodity: str          # canonical Elite journal symbol, e.g. 'cobalt'
    display_name: str       # exact game UI commodity name, e.g. 'Кобальт'
    amount: int | None      # None means 'full' available cargo capacity
    max_buy_price: int
    min_sell_price: int
    min_profit_per_ton: int = 1


@dataclass(frozen=True)
class TradeLeg:
    name: str               # 'outbound' or 'return'
    origin: StationEndpoint
    destination: StationEndpoint
    order: CommodityOrder
    max_hops: int = 2


@dataclass(frozen=True)
class ShipSpec:
    ship_type: str          # canonical Elite journal ship type (e.g. 'panthermkii', 'type9') or 'auto'
    cargo_capacity: int | None  # None means 'auto' (read exact CargoCapacity from live Loadout)
    min_fuel_tons: float
    require_adc: bool = True
    require_sca: bool = True
    ship_id: int | None = None
    ship_ident: str | None = None
    hud_profile_id: str | None = None


@dataclass(frozen=True)
class LoopLimits:
    cycles: int = 1
    max_runtime_seconds: int = 14_400
    credit_reserve: int = 10_000_000
    service_budget_per_dock: int = 100_000
    dock_queue_timeout_s: int = 240
    undock_queue_timeout_s: int = 240
    jump_timeout_s: int = 240
    sc_approach_timeout_s: int = 1_800
    max_approach_steps: int = 6
    max_trade_receipt_wait_s: float = 20.0
    max_status_age_s: float = 3.0


@dataclass(frozen=True)
class SafetySpec:
    emergency_stop_hotkey: str = "end"
    stop_on_takeover: bool = True
    stop_on_interdiction: bool = True
    stop_on_hull_drop: bool = True
    stop_on_heat_warning: bool = True
    allow_occlusion_bypass: bool = False
    require_calibrated_hud: bool = True
    dry_run: bool = False


@dataclass(frozen=True)
class TradeLoopRoute:
    schema_version: str
    route_name: str
    ship: ShipSpec
    outbound: TradeLeg
    return_leg: TradeLeg
    limits: LoopLimits
    safety: SafetySpec
    digest: str

    def leg(self, index: int) -> TradeLeg:
        return self.outbound if index == 0 else self.return_leg


def _parse_endpoint(d: dict, label: str) -> StationEndpoint:
    _need(isinstance(d, dict), f"invalid endpoint {label}")
    allowed = {"system", "system_address", "station", "market_id", "body_id"}
    extra = set(d) - allowed
    _need(not extra, f"unknown fields in {label}: {sorted(extra)}")
    return StationEndpoint(
        system=_req_str(d, "system"),
        system_address=_req_int(d, "system_address", 1),
        station=_req_str(d, "station"),
        market_id=_req_int(d, "market_id", 1),
        body_id=_opt_int(d, "body_id", 1, 10_000),
    )


def _parse_order(d: dict, label: str, cargo_capacity: int | None) -> CommodityOrder:
    _need(isinstance(d, dict), f"invalid order {label}")
    allowed = {
        "commodity",
        "display_name",
        "amount",
        "max_buy_price",
        "min_sell_price",
        "min_profit_per_ton",
    }
    extra = set(d) - allowed
    _need(not extra, f"unknown fields in {label}: {sorted(extra)}")
    commodity = _req_str(d, "commodity", max_len=60)
    _need(COMMODITY_RE.fullmatch(commodity) is not None, f"{label}.commodity must be canonical lowercase symbol")
    display_name = _req_str(d, "display_name", max_len=120)
    raw_amount = d.get("amount", "full")
    max_cap = 5_000 if cargo_capacity is None else cargo_capacity
    if raw_amount is None or raw_amount == "full":
        amount = None
    else:
        _need(type(raw_amount) is int and 1 <= raw_amount <= max_cap, f"{label}.amount must be 1..{max_cap} or 'full'")
        amount = raw_amount
    max_buy = _req_int(d, "max_buy_price", 1, 10**9)
    min_sell = _req_int(d, "min_sell_price", 1, 10**9)
    min_profit = _req_int(d, "min_profit_per_ton", 0, 10**9) if "min_profit_per_ton" in d else 1
    _need(
        min_sell - max_buy >= min_profit,
        f"{label}: min_sell_price ({min_sell}) - max_buy_price ({max_buy}) < min_profit_per_ton ({min_profit})",
    )
    return CommodityOrder(
        commodity=commodity,
        display_name=display_name,
        amount=amount,
        max_buy_price=max_buy,
        min_sell_price=min_sell,
        min_profit_per_ton=min_profit,
    )


def _parse_leg(d: dict, name: str, cargo_capacity: int | None) -> TradeLeg:
    _need(isinstance(d, dict), f"invalid leg: {name}")
    allowed = {"origin", "destination", "order", "max_hops"}
    extra = set(d) - allowed
    _need(not extra, f"unknown fields in leg {name}: {sorted(extra)}")
    origin = _parse_endpoint(_req_dict(d, "origin"), f"{name}.origin")
    dest = _parse_endpoint(_req_dict(d, "destination"), f"{name}.destination")
    _need(
        origin.system.casefold() != dest.system.casefold() and origin.system_address != dest.system_address,
        f"{name}: two-system loop requires distinct origin and destination systems",
    )
    _need(origin.market_id != dest.market_id, f"{name}: origin and destination market_id must differ")
    order = _parse_order(_req_dict(d, "order"), f"{name}.order", cargo_capacity)
    max_hops = _req_int(d, "max_hops", 1, 2) if "max_hops" in d else 2
    return TradeLeg(name=name, origin=origin, destination=dest, order=order, max_hops=max_hops)


def parse_route_json(raw: str) -> TradeLoopRoute:
    root = _strict_loads(raw)
    allowed_root = {"schema_version", "route_name", "ship", "outbound", "return_leg", "limits", "safety"}
    extra_root = set(root) - allowed_root
    _need(not extra_root, f"unknown root config fields: {sorted(extra_root)}")
    version = _req_str(root, "schema_version", max_len=64)
    _need(version == SCHEMA_VERSION, f"unsupported schema_version: {version}")
    route_name = _req_str(root, "route_name", max_len=120)

    ship_d = _req_dict(root, "ship")
    allowed_ship = {
        "ship_type",
        "cargo_capacity",
        "min_fuel_tons",
        "require_adc",
        "require_sca",
        "ship_id",
        "ship_ident",
        "hud_profile_id",
    }
    _need(not (set(ship_d) - allowed_ship), f"unknown ship fields: {sorted(set(ship_d) - allowed_ship)}")
    ship_type = _req_str(ship_d, "ship_type", max_len=64).casefold()
    _need(ship_type == "auto" or COMMODITY_RE.fullmatch(ship_type) is not None, "invalid canonical ship_type")
    raw_cap = ship_d.get("cargo_capacity", "auto")
    if raw_cap is None or raw_cap == "auto":
        cargo_capacity = None
    else:
        _need(type(raw_cap) is int and 1 <= raw_cap <= 5_000, "invalid cargo_capacity (expected 1..5000 or 'auto')")
        cargo_capacity = raw_cap
    min_fuel_tons = _req_num(ship_d, "min_fuel_tons", 0.5, 512.0)
    hud_profile_id = _opt_str(ship_d, "hud_profile_id", max_len=64)
    if hud_profile_id is not None:
        _need(HEX64_RE.fullmatch(hud_profile_id) is not None, "ship.hud_profile_id must be 64-char hex SHA-256")
    ship = ShipSpec(
        ship_type=ship_type,
        cargo_capacity=cargo_capacity,
        min_fuel_tons=min_fuel_tons,
        require_adc=_req_bool(ship_d, "require_adc", True),
        require_sca=_req_bool(ship_d, "require_sca", True),
        ship_id=_opt_int(ship_d, "ship_id", 0, 10_000),
        ship_ident=_opt_str(ship_d, "ship_ident", max_len=32),
        hud_profile_id=hud_profile_id,
    )

    outbound = _parse_leg(_req_dict(root, "outbound"), "outbound", cargo_capacity)
    return_leg = _parse_leg(_req_dict(root, "return_leg"), "return", cargo_capacity)
    _need(
        outbound.destination.same_station(return_leg.origin),
        "return_leg.origin must match outbound.destination",
    )
    _need(
        return_leg.destination.same_station(outbound.origin),
        "return_leg.destination must match outbound.origin",
    )

    lim_d = _req_dict(root, "limits")
    allowed_lim = {
        "cycles",
        "max_runtime_seconds",
        "credit_reserve",
        "service_budget_per_dock",
        "dock_queue_timeout_s",
        "undock_queue_timeout_s",
        "jump_timeout_s",
        "sc_approach_timeout_s",
        "max_approach_steps",
        "max_trade_receipt_wait_s",
        "max_status_age_s",
    }
    _need(not (set(lim_d) - allowed_lim), f"unknown limits fields: {sorted(set(lim_d) - allowed_lim)}")
    limits = LoopLimits(
        cycles=_req_int(lim_d, "cycles", 1, 50) if "cycles" in lim_d else 1,
        max_runtime_seconds=_req_int(lim_d, "max_runtime_seconds", 300, 86_400) if "max_runtime_seconds" in lim_d else 14_400,
        credit_reserve=_req_int(lim_d, "credit_reserve", 0, 10**13) if "credit_reserve" in lim_d else 10_000_000,
        service_budget_per_dock=_req_int(lim_d, "service_budget_per_dock", 0, 10**8) if "service_budget_per_dock" in lim_d else 100_000,
        dock_queue_timeout_s=_req_int(lim_d, "dock_queue_timeout_s", 5, 300) if "dock_queue_timeout_s" in lim_d else 240,
        undock_queue_timeout_s=_req_int(lim_d, "undock_queue_timeout_s", 5, 300) if "undock_queue_timeout_s" in lim_d else 240,
        jump_timeout_s=_req_int(lim_d, "jump_timeout_s", 60, 600) if "jump_timeout_s" in lim_d else 240,
        sc_approach_timeout_s=_req_int(lim_d, "sc_approach_timeout_s", 120, 2_700) if "sc_approach_timeout_s" in lim_d else 1_800,
        max_approach_steps=_req_int(lim_d, "max_approach_steps", 1, 12) if "max_approach_steps" in lim_d else 6,
        max_trade_receipt_wait_s=_req_num(lim_d, "max_trade_receipt_wait_s", 5.0, 45.0) if "max_trade_receipt_wait_s" in lim_d else 20.0,
        max_status_age_s=_req_num(lim_d, "max_status_age_s", 0.5, 10.0) if "max_status_age_s" in lim_d else 3.0,
    )

    saf_d = root.get("safety", {})
    _need(isinstance(saf_d, dict), "invalid safety section")
    allowed_saf = {
        "emergency_stop_hotkey",
        "stop_on_takeover",
        "stop_on_interdiction",
        "stop_on_hull_drop",
        "stop_on_heat_warning",
        "allow_occlusion_bypass",
        "require_calibrated_hud",
        "dry_run",
    }
    _need(not (set(saf_d) - allowed_saf), f"unknown safety fields: {sorted(set(saf_d) - allowed_saf)}")
    safety = SafetySpec(
        emergency_stop_hotkey=_req_str(saf_d, "emergency_stop_hotkey", max_len=32) if "emergency_stop_hotkey" in saf_d else "end",
        stop_on_takeover=_req_bool(saf_d, "stop_on_takeover", True),
        stop_on_interdiction=_req_bool(saf_d, "stop_on_interdiction", True),
        stop_on_hull_drop=_req_bool(saf_d, "stop_on_hull_drop", True),
        stop_on_heat_warning=_req_bool(saf_d, "stop_on_heat_warning", True),
        allow_occlusion_bypass=_req_bool(saf_d, "allow_occlusion_bypass", False),
        require_calibrated_hud=_req_bool(saf_d, "require_calibrated_hud", True),
        dry_run=_req_bool(saf_d, "dry_run", False),
    )

    canonical = {
        "schema_version": version,
        "route_name": route_name,
        "ship": asdict(ship),
        "outbound": asdict(outbound),
        "return_leg": asdict(return_leg),
        "limits": asdict(limits),
        "safety": asdict(safety),
    }
    digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return TradeLoopRoute(
        schema_version=version,
        route_name=route_name,
        ship=ship,
        outbound=outbound,
        return_leg=return_leg,
        limits=limits,
        safety=safety,
        digest=digest,
    )


def load_route_file(path: str | Path) -> TradeLoopRoute:
    p = Path(path)
    _need(p.is_file(), f"route config file not found: {p}")
    raw = p.read_text(encoding="utf-8-sig")
    return parse_route_json(raw)


def route_to_dict(route: TradeLoopRoute) -> dict:
    return {
        "schema_version": route.schema_version,
        "route_name": route.route_name,
        "ship": {
            **asdict(route.ship),
            "cargo_capacity": "auto" if route.ship.cargo_capacity is None else route.ship.cargo_capacity,
        },
        "outbound": {
            "origin": asdict(route.outbound.origin),
            "destination": asdict(route.outbound.destination),
            "order": {
                **asdict(route.outbound.order),
                "amount": "full" if route.outbound.order.amount is None else route.outbound.order.amount,
            },
            "max_hops": route.outbound.max_hops,
        },
        "return_leg": {
            "origin": asdict(route.return_leg.origin),
            "destination": asdict(route.return_leg.destination),
            "order": {
                **asdict(route.return_leg.order),
                "amount": "full" if route.return_leg.order.amount is None else route.return_leg.order.amount,
            },
            "max_hops": route.return_leg.max_hops,
        },
        "limits": asdict(route.limits),
        "safety": asdict(route.safety),
    }


def example_route_dict() -> dict:
    """Return a clean editable universal template for a two-system orbital trade loop."""
    return {
        "schema_version": SCHEMA_VERSION,
        "route_name": "Universal Two-System Orbital Trade Loop (Template)",
        "ship": {
            "ship_type": "auto",
            "cargo_capacity": "auto",
            "min_fuel_tons": 8.0,
            "require_adc": True,
            "require_sca": True,
            "ship_id": None,
            "ship_ident": None,
            "hud_profile_id": None,
        },
        "outbound": {
            "origin": {
                "system": "System A",
                "system_address": 100000000001,
                "station": "Station A Orbital",
                "market_id": 3200000001,
                "body_id": None,
            },
            "destination": {
                "system": "System B",
                "system_address": 100000000002,
                "station": "Station B Orbital",
                "market_id": 3200000002,
                "body_id": None,
            },
            "order": {
                "commodity": "cobalt",
                "display_name": "Кобальт",
                "amount": "full",
                "max_buy_price": 11000,
                "min_sell_price": 12500,
                "min_profit_per_ton": 500,
            },
            "max_hops": 2,
        },
        "return_leg": {
            "origin": {
                "system": "System B",
                "system_address": 100000000002,
                "station": "Station B Orbital",
                "market_id": 3200000002,
                "body_id": None,
            },
            "destination": {
                "system": "System A",
                "system_address": 100000000001,
                "station": "Station A Orbital",
                "market_id": 3200000001,
                "body_id": None,
            },
            "order": {
                "commodity": "agronomictreatment",
                "display_name": "Средство очистки почвы",
                "amount": "full",
                "max_buy_price": 5500,
                "min_sell_price": 6200,
                "min_profit_per_ton": 300,
            },
            "max_hops": 2,
        },
        "limits": {
            "cycles": 1,
            "max_runtime_seconds": 14400,
            "credit_reserve": 20000000,
            "service_budget_per_dock": 100000,
            "dock_queue_timeout_s": 240,
            "undock_queue_timeout_s": 240,
            "jump_timeout_s": 240,
            "sc_approach_timeout_s": 1800,
            "max_approach_steps": 6,
            "max_trade_receipt_wait_s": 20.0,
            "max_status_age_s": 3.0,
        },
        "safety": {
            "emergency_stop_hotkey": "end",
            "stop_on_takeover": True,
            "stop_on_interdiction": True,
            "stop_on_hull_drop": True,
            "stop_on_heat_warning": True,
            "allow_occlusion_bypass": False,
            "require_calibrated_hud": True,
            "dry_run": False,
        },
    }
