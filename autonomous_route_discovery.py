"""Autonomous Elite Dangerous trade loop discovery & economic switch evaluator.

Queries Spansh live EDDN-backed station search API (read-only HTTPS JSON, no auth),
runs the exact local multi-commodity round-trip optimizer over eligible orbital
stations, and decides whether relocating to a superior loop yields a positive net
gain after accounting for relocation travel time, opportunity cost, fuel range,
and stock sustainability.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Callable
import urllib.request

from trade_loop_config import (
    CommodityOrder,
    StationEndpoint,
    TradeLeg,
    TradeLoopRoute,
)
from trade_loop_engine import (
    MarketQuote,
    PlannedPurchase,
    evaluate_cycle_profitability,
)


SPANSH_STATIONS_SEARCH_URL = "https://spansh.co.uk/api/stations/search"

ORBITAL_STARPORT_TYPES: tuple[str, ...] = (
    "Coriolis Starport",
    "Orbis Starport",
    "Ocellus Starport",
    "Asteroid base",
)
PLANETARY_PORT_TYPES: tuple[str, ...] = (
    "Planetary Port",
    "Crater Port",
    "Surface Port",
)

# Exact mapping for Elite Dangerous commodities whose English display name on Spansh
# does not match regex-stripped journal symbol name.
_SPANSH_COMMODITY_ALIASES: dict[str, str] = {
    "agrimedicines": "agriculturalmedicines",
    "atmosphericprocessors": "atmosphericextractors",
    "hesuits": "hazardousenvironmentsuits",
    "microbialfurnaces": "heliostaticfurnaces",
    "marineequipment": "marinesupplies",
    "landenrichmentsystems": "terrainenrichmentsystems",
    "energygridassembly": "powergridassembly",
    "powertransferbus": "powertransferconduits",
    "microweavecoolinghoses": "coolinghoses",
    "hardwarediagnosticsensor": "diagnosticsensor",
    "muonimager": "mutomimager",
    "voidopal": "opal",
    "lowtemperaturediamonds": "lowtemperaturediamond",
    "skimmercomponents": "skimercomponents",
    "guardiancasket": "ancientcasket",
    "guardianorb": "ancientorb",
    "guardianrelic": "ancientrelic",
    "guardiantablet": "ancienttablet",
    "guardiantotem": "ancienttotem",
    "guardianurn": "ancienturn",
    "unclassifiedrelic": "ancientrelictg",
    "commercialsamples": "comercialsamples",
    "encrypteddatastorage": "encripteddatastorage",
    "largesurveydatacache": "largeexplorationdatacash",
    "smallsurveydatacache": "smallexplorationdatacash",
    "unoccupiedescapepod": "unocuppiedescapepod",
    "rareartwork": "usscargorareartwork",
}

# Categories or commodities that are frequently illegal/contraband in Federation/High-Sec
# systems or non-standard salvage/rare items — excluded from autonomous discovery.
_EXCLUDED_CATEGORIES = {
    "salvage",
    "slavery",
    "nonmarketable",
}
_POTENTIALLY_ILLEGAL_SYMBOLS = {
    "slaves",
    "imperialslaves",
    "narcotics",
    "tobacco",
    "bootlegliquor",
    "battleweapons",
    "personalweapons",
    "combatstabilisers",
    "landmines",
    "nerveagents",
    "toxicwaste",
    "onionhead",
    "onionheada",
    "onionheadb",
    "onionheadc",
    "transgeniconionhead",
}


def spansh_commodity_to_symbol(name: str) -> str:
    """Convert a Spansh English commodity name into canonical Elite journal symbol."""
    stripped = re.sub(r"[^a-z0-9]+", "", str(name or "").lower())
    if not stripped:
        return ""
    return _SPANSH_COMMODITY_ALIASES.get(stripped, stripped)


def _parse_iso_utc(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    txt = raw.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


@dataclass(frozen=True)
class SpanshStation:
    market_id: int
    station: str
    system: str
    system_address: int
    x: float
    y: float
    z: float
    distance_ly: float
    distance_to_arrival_ls: float
    station_type: str
    is_planetary: bool
    has_large_pad: bool
    market_updated_wall: float
    services: tuple[str, ...]
    quotes: dict[str, MarketQuote]

    def to_endpoint(self) -> StationEndpoint:
        return StationEndpoint(
            system=self.system,
            system_address=self.system_address,
            station=self.station,
            market_id=self.market_id,
            body_id=None,
        )


@dataclass(frozen=True)
class LoopCandidate:
    station_a: SpanshStation
    station_b: SpanshStation
    leg_distance_ly: float
    loop_hops_per_leg: int
    outbound_plan: tuple[PlannedPurchase, ...]
    return_plan: tuple[PlannedPurchase, ...]
    outbound_profit: int
    return_profit: int
    cycle_profit: int
    estimated_cycle_seconds: float
    credits_per_hour: float
    sustainable_cycles: float
    relocation_distance_ly: float
    relocation_hops: int
    relocation_seconds: float
    relocation_opportunity_cost_cr: int
    expected_net_gain_cr: int
    fuel_feasible: bool
    reason: str = ""

    @property
    def pair_key(self) -> tuple[int, int]:
        a, b = int(self.station_a.market_id), int(self.station_b.market_id)
        return (a, b) if a <= b else (b, a)


@dataclass(frozen=True)
class RouteSwitchDecision:
    should_switch: bool
    reason: str
    current_cycle_profit: int
    current_credits_per_hour: float
    current_exhausted: bool
    best_candidate: LoopCandidate | None
    top_candidates: tuple[LoopCandidate, ...] = field(default_factory=tuple)


def _dist_3d(a: SpanshStation, b: SpanshStation) -> float:
    return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)


def estimate_sc_seconds(dist_ls: float) -> float:
    """Calibrated Supercruise + SCA approach duration in seconds from arrival star."""
    return 65.0 + 42.0 * math.log10(max(10.0, float(dist_ls)))


def estimate_leg_seconds(
    hops: int,
    arrival_ls: float,
    num_commodities: int,
    *,
    scoop_stops: int = 0,
) -> float:
    """Calibrated single trade-leg time: undock + jumps + scoop + SC/dock + market."""
    undock_s = 95.0
    jump_s = max(1, int(hops)) * 52.0
    scoop_s = max(0, int(scoop_stops)) * 32.0
    sc_and_dock_s = estimate_sc_seconds(arrival_ls) + 125.0
    market_s = 35.0 + max(1, int(num_commodities)) * 12.0
    return undock_s + jump_s + scoop_s + sc_and_dock_s + market_s


def estimate_relocation_seconds(
    reloc_hops: int,
    arrival_ls: float,
    *,
    same_station: bool = False,
    has_fuel_scoop: bool = False,
    fuel_capacity: float = 128.0,
    max_fuel_per_jump: float = 8.0,
) -> tuple[float, int]:
    """Return (relocation_seconds, scoop_stops) to fly empty to the new origin station."""
    if same_station:
        return 0.0, 0
    if reloc_hops <= 0:
        return 95.0 + estimate_sc_seconds(arrival_ls) + 125.0, 0
    est_fuel_per_hop = max(1.0, float(max_fuel_per_jump) * 0.65)
    usable_tank = max(8.0, float(fuel_capacity) * 0.65)
    scoop_stops = 0
    if has_fuel_scoop and (reloc_hops * est_fuel_per_hop) > usable_tank:
        scoop_stops = int(math.floor((reloc_hops * est_fuel_per_hop) / usable_tank))
    total_s = 95.0 + reloc_hops * 52.0 + scoop_stops * 35.0 + estimate_sc_seconds(arrival_ls) + 125.0
    return total_s, scoop_stops


def _parse_spansh_station(raw: dict, *, now_wall: float, max_market_age_s: float) -> SpanshStation | None:
    if not isinstance(raw, dict):
        return None
    market_id = raw.get("market_id")
    sys_addr = raw.get("system_id64")
    station_name = str(raw.get("name") or "").strip()
    sys_name = str(raw.get("system_name") or "").strip()
    if not isinstance(market_id, int) or market_id <= 0:
        return None
    if not isinstance(sys_addr, int) or sys_addr <= 0:
        return None
    if not station_name or not sys_name:
        return None
    if not raw.get("has_market"):
        return None

    updated_ts = _parse_iso_utc(raw.get("market_updated_at") or raw.get("updated_at"))
    if updated_ts is None:
        return None
    age_s = now_wall - updated_ts
    # Allow small clock skew (e.g. local test clock or UTC jitter), enforce upper staleness bound
    if max_market_age_s > 0 and age_s > max_market_age_s:
        return None

    x = raw.get("system_x")
    y = raw.get("system_y")
    z = raw.get("system_z")
    dist_ly = raw.get("distance")
    dist_ls = raw.get("distance_to_arrival")
    if not all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in (x, y, z, dist_ly, dist_ls)):
        return None

    services_raw = raw.get("services") or []
    services = tuple(
        str(s.get("name") if isinstance(s, dict) else s)
        for s in services_raw
        if s
    )

    quotes: dict[str, MarketQuote] = {}
    for item in raw.get("market") or []:
        if not isinstance(item, dict):
            continue
        cat_cf = str(item.get("category") or "").strip().casefold()
        if cat_cf in _EXCLUDED_CATEGORIES:
            continue
        en_name = str(item.get("commodity") or "").strip()
        sym = spansh_commodity_to_symbol(en_name)
        if not sym or sym in _POTENTIALLY_ILLEGAL_SYMBOLS:
            continue
        buy_p = int(item.get("buy_price") or 0)
        sell_p = int(item.get("sell_price") or 0)
        stock = int(item.get("supply") or 0)
        demand = int(item.get("demand") or 0)
        if buy_p <= 0 and sell_p <= 0:
            continue
        quotes[sym] = MarketQuote(
            market_id=market_id,
            station=station_name,
            commodity=sym,
            buy_price=buy_p,
            sell_price=sell_p,
            stock=stock,
            demand=demand,
            cursor={},
            display_name=en_name,
            illegal_elsewhere=False,
            rare=False,
        )
    if not quotes:
        return None

    return SpanshStation(
        market_id=market_id,
        station=station_name,
        system=sys_name,
        system_address=sys_addr,
        x=float(x),
        y=float(y),
        z=float(z),
        distance_ly=max(0.0, float(dist_ly)),
        distance_to_arrival_ls=max(0.0, float(dist_ls)),
        station_type=str(raw.get("type") or ""),
        is_planetary=bool(raw.get("is_planetary", False)),
        has_large_pad=bool(raw.get("has_large_pad", False)),
        market_updated_wall=updated_ts,
        services=services,
        quotes=quotes,
    )


def _default_http_post_json(url: str, payload: dict, timeout_s: float = 15.0) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "EDAPGui/2.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_spansh_stations(
    reference_system: str,
    *,
    search_radius_ly: float = 80.0,
    max_arrival_ls: int = 2500,
    require_large_pad: bool = True,
    allow_planetary: bool = False,
    allow_carriers: bool = False,
    max_market_age_hours: float = 12.0,
    require_refuel_service: bool = True,
    max_stations: int = 180,
    http_post_json: Callable[[str, dict, float], dict] | None = None,
    now_wall: float | None = None,
) -> list[SpanshStation]:
    """Fetch fresh eligible stations with live EDDN market tables around reference_system."""
    post_fn = http_post_json or _default_http_post_json
    now_ts = time.time() if now_wall is None else float(now_wall)
    max_age_s = max(60.0, float(max_market_age_hours) * 3600.0) if max_market_age_hours > 0 else 0.0

    allowed_types = list(ORBITAL_STARPORT_TYPES)
    if allow_planetary:
        allowed_types.extend(PLANETARY_PORT_TYPES)
    if allow_carriers:
        allowed_types.append("Drake-Class Carrier")

    filters: dict = {
        "has_market": {"value": True},
        "type": {"value": allowed_types},
        "distance_to_arrival": {"comparison": "<=>", "value": [0, int(max_arrival_ls)]},
        "distance": {"min": "0", "max": str(round(float(search_radius_ly), 2))},
    }
    if require_large_pad:
        filters["has_large_pad"] = {"value": True}
    if require_refuel_service:
        filters["services"] = {"value": ["Refuel"]}

    stations: list[SpanshStation] = []
    seen_ids: set[int] = set()
    page_size = min(50, max(10, int(max_stations)))
    max_pages = max(1, math.ceil(max_stations / page_size))

    for page in range(max_pages):
        payload = {
            "filters": filters,
            "reference_system": reference_system,
            "sort": [{"market_updated_at": {"direction": "desc"}}, {"distance": {"direction": "asc"}}],
            "size": page_size,
            "page": page,
        }
        data = post_fn(SPANSH_STATIONS_SEARCH_URL, payload, 15.0)
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            break
        for raw in results:
            parsed = _parse_spansh_station(raw, now_wall=now_ts, max_market_age_s=max_age_s)
            if parsed is None or parsed.market_id in seen_ids:
                continue
            if not allow_planetary and parsed.is_planetary:
                continue
            if require_large_pad and not parsed.has_large_pad:
                continue
            seen_ids.add(parsed.market_id)
            stations.append(parsed)
            if len(stations) >= max_stations:
                break
        if len(results) < page_size or len(stations) >= max_stations:
            break

    return stations


def _sustainable_cycles_for_plans(
    out_plan: list[PlannedPurchase],
    ret_plan: list[PlannedPurchase],
    horizon_cycles: int,
) -> float:
    """Estimate how many full cycles the listed commodity supply can sustain."""
    ratios: list[float] = []
    for plan in (out_plan, ret_plan):
        if not plan:
            continue
        leg_tons = sum(p.quantity for p in plan)
        if leg_tons <= 0:
            continue
        # Profit-weighted sustainability ratio across items in the leg
        weighted = 0.0
        total_prof = sum(max(1, p.quantity * p.unit_profit) for p in plan)
        for p in plan:
            item_cycles = float(p.stock) / float(max(1, p.quantity))
            weighted += min(float(horizon_cycles), item_cycles) * (max(1, p.quantity * p.unit_profit) / total_prof)
        ratios.append(weighted)
    if not ratios:
        return 0.0
    return max(0.25, min(float(horizon_cycles), min(ratios)))


def load_route_blacklist(path: Path, *, now_wall: float | None = None) -> set[tuple[int, int]]:
    """Load unexpired blacklisted station-pair keys from JSON."""
    if not path.is_file():
        return set()
    now_ts = time.time() if now_wall is None else float(now_wall)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    out: set[tuple[int, int]] = set()
    if isinstance(raw, dict):
        for k, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            exp = entry.get("expires_wall")
            if isinstance(exp, (int, float)) and float(exp) > now_ts:
                parts = str(k).split(":")
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    a, b = int(parts[0]), int(parts[1])
                    out.add((a, b) if a <= b else (b, a))
    return out


def blacklist_route_pair(
    path: Path,
    market_id_a: int,
    market_id_b: int,
    *,
    reason: str,
    cooldown_s: int = 7200,
    now_wall: float | None = None,
) -> None:
    """Persist a temporary cooldown blacklist entry for a stale/unprofitable station pair."""
    now_ts = time.time() if now_wall is None else float(now_wall)
    a, b = int(market_id_a), int(market_id_b)
    key = f"{min(a, b)}:{max(a, b)}"
    data: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                # Prune expired entries on write
                data = {
                    k: v
                    for k, v in loaded.items()
                    if isinstance(v, dict) and float(v.get("expires_wall", 0.0)) > now_ts
                }
        except Exception:
            data = {}
    data[key] = {
        "market_a": min(a, b),
        "market_b": max(a, b),
        "reason": reason,
        "added_wall": now_ts,
        "expires_wall": now_ts + max(60, int(cooldown_s)),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def discover_best_trade_loops(
    stations: list[SpanshStation],
    *,
    current_market_id: int | None,
    current_pair_market_ids: tuple[int, int] | None,
    cargo_capacity: int,
    spendable_credits: int,
    laden_jump_range_ly: float,
    unladen_jump_range_ly: float | None = None,
    fuel_capacity: float,
    max_fuel_per_jump: float,
    min_fuel_tons: float,
    has_fuel_scoop: bool,
    current_cycle_profit: int,
    current_credits_per_hour: float,
    min_cycle_profit: int,
    min_leg_profit_per_ton: int = 1,
    max_commodities_per_leg: int = 6,
    max_loop_leg_ly: float = 35.0,
    max_relocation_hops: int = 12,
    horizon_cycles: int = 3,
    blacklist: set[tuple[int, int]] | None = None,
    top_n: int = 5,
) -> list[LoopCandidate]:
    """Evaluate all eligible distinct-system station pairs and rank by expected net gain."""
    if len(stations) < 2 or cargo_capacity <= 0 or spendable_credits <= 0:
        return []

    jump_range = float(laden_jump_range_ly)
    if not math.isfinite(jump_range) or jump_range <= 0:
        return []
    reloc_jump_range = jump_range
    if unladen_jump_range_ly is not None:
        ul = float(unladen_jump_range_ly)
        if math.isfinite(ul) and ul > 0:
            reloc_jump_range = max(jump_range, ul)
    eff_loop_ly = max(1.0, float(max_loop_leg_ly))
    cur_pair_key = (
        (min(current_pair_market_ids), max(current_pair_market_ids))
        if current_pair_market_ids is not None
        else None
    )
    blocked = blacklist or set()
    est_fuel_per_hop = max(1.0, float(max_fuel_per_jump) * 0.70)

    candidates: list[LoopCandidate] = []
    n = len(stations)
    for i in range(n):
        sa = stations[i]
        for j in range(i + 1, n):
            sb = stations[j]
            if sa.system_address == sb.system_address:
                continue
            pair_key = (min(sa.market_id, sb.market_id), max(sa.market_id, sb.market_id))
            if pair_key in blocked:
                continue
            if cur_pair_key is not None and pair_key == cur_pair_key:
                continue

            leg_dist = _dist_3d(sa, sb)
            if leg_dist > eff_loop_ly:
                continue
            loop_hops = max(1, math.ceil(leg_dist / jump_range))
            if loop_hops > 2:
                continue
            # Straight-line distance only gives a lower bound. Require a known
            # intermediate star within loaded range of both endpoints before
            # buying cargo. Spansh may omit usable uninhabited systems.
            if loop_hops == 2 and not any(
                via.system_address not in (sa.system_address, sb.system_address)
                and _dist_3d(sa, via) <= jump_range
                and _dist_3d(via, sb) <= jump_range
                for via in stations
            ):
                continue

            # Start at whichever endpoint is closer to current position
            first, second = (sa, sb) if sa.distance_ly <= sb.distance_ly else (sb, sa)

            ev = evaluate_cycle_profitability(
                first.quotes,
                second.quotes,
                cargo_capacity=cargo_capacity,
                spendable_credits=spendable_credits,
                min_leg_profit_per_ton=min_leg_profit_per_ton,
                max_commodities=max_commodities_per_leg,
            )
            cyc_profit = int(ev["cycle_profit"])
            if cyc_profit < min_cycle_profit:
                continue

            out_plan = ev["outbound_plan"]
            ret_plan = ev["return_plan"]
            leg1_s = estimate_leg_seconds(loop_hops, second.distance_to_arrival_ls, len(out_plan))
            leg2_s = estimate_leg_seconds(loop_hops, first.distance_to_arrival_ls, len(ret_plan))
            cyc_s = leg1_s + leg2_s
            cph = cyc_profit / (cyc_s / 3600.0)

            sust_cycles = _sustainable_cycles_for_plans(out_plan, ret_plan, horizon_cycles)
            same_origin = current_market_id is not None and first.market_id == current_market_id
            reloc_dist = 0.0 if same_origin else first.distance_ly
            reloc_hops = 0 if (same_origin or reloc_dist < 0.01) else max(1, math.ceil(reloc_dist / reloc_jump_range))
            if reloc_hops > max_relocation_hops:
                continue

            reloc_s, _ = estimate_relocation_seconds(
                reloc_hops,
                first.distance_to_arrival_ls,
                same_station=same_origin,
                has_fuel_scoop=has_fuel_scoop,
                fuel_capacity=fuel_capacity,
                max_fuel_per_jump=max_fuel_per_jump,
            )

            # Fuel feasibility: if no Fuel Scoop, must reach new origin within one tank + reserve
            fuel_ok = True
            if not has_fuel_scoop and reloc_hops > 0:
                fuel_needed = reloc_hops * est_fuel_per_hop + float(min_fuel_tons)
                if fuel_needed > float(fuel_capacity):
                    fuel_ok = False
            if not fuel_ok:
                continue

            horizon_hours = (sust_cycles * cyc_s) / 3600.0
            opp_cost = int(round((reloc_s / 3600.0) * max(0.0, float(current_credits_per_hour))))
            gross_gain = (cph - max(0.0, float(current_credits_per_hour))) * horizon_hours
            net_gain = int(round(gross_gain - opp_cost))

            candidates.append(
                LoopCandidate(
                    station_a=first,
                    station_b=second,
                    leg_distance_ly=round(leg_dist, 2),
                    loop_hops_per_leg=loop_hops,
                    outbound_plan=tuple(out_plan),
                    return_plan=tuple(ret_plan),
                    outbound_profit=int(ev["outbound_profit"]),
                    return_profit=int(ev["return_profit"]),
                    cycle_profit=cyc_profit,
                    estimated_cycle_seconds=round(cyc_s, 1),
                    credits_per_hour=round(cph, 1),
                    sustainable_cycles=round(sust_cycles, 2),
                    relocation_distance_ly=round(reloc_dist, 2),
                    relocation_hops=reloc_hops,
                    relocation_seconds=round(reloc_s, 1),
                    relocation_opportunity_cost_cr=opp_cost,
                    expected_net_gain_cr=net_gain,
                    fuel_feasible=fuel_ok,
                )
            )

    candidates.sort(key=lambda c: (c.expected_net_gain_cr, c.credits_per_hour, c.cycle_profit), reverse=True)
    return candidates[: max(1, int(top_n))]


def evaluate_route_switch(
    stations: list[SpanshStation],
    *,
    current_market_id: int | None,
    current_pair_market_ids: tuple[int, int] | None,
    cargo_capacity: int,
    spendable_credits: int,
    laden_jump_range_ly: float,
    unladen_jump_range_ly: float | None = None,
    fuel_capacity: float,
    max_fuel_per_jump: float,
    min_fuel_tons: float,
    has_fuel_scoop: bool,
    current_cycle_profit: int,
    current_cycle_seconds: float,
    min_cycle_profit: int,
    min_leg_profit_per_ton: int = 1,
    max_commodities_per_leg: int = 6,
    max_loop_leg_ly: float = 35.0,
    max_relocation_hops: int = 12,
    horizon_cycles: int = 3,
    min_switch_net_gain: int = 10_000_000,
    min_switch_ratio: float = 1.25,
    blacklist: set[tuple[int, int]] | None = None,
) -> RouteSwitchDecision:
    """Decide whether staying on the current loop or relocating yields strictly higher net value."""
    cur_exhausted = int(current_cycle_profit) < int(min_cycle_profit)
    eff_cur_s = max(120.0, float(current_cycle_seconds))
    cur_cph = 0.0 if cur_exhausted else (float(current_cycle_profit) / (eff_cur_s / 3600.0))

    top = discover_best_trade_loops(
        stations,
        current_market_id=current_market_id,
        current_pair_market_ids=current_pair_market_ids,
        cargo_capacity=cargo_capacity,
        spendable_credits=spendable_credits,
        laden_jump_range_ly=laden_jump_range_ly,
        unladen_jump_range_ly=unladen_jump_range_ly,
        fuel_capacity=fuel_capacity,
        max_fuel_per_jump=max_fuel_per_jump,
        min_fuel_tons=min_fuel_tons,
        has_fuel_scoop=has_fuel_scoop,
        current_cycle_profit=current_cycle_profit,
        current_credits_per_hour=cur_cph,
        min_cycle_profit=min_cycle_profit,
        min_leg_profit_per_ton=min_leg_profit_per_ton,
        max_commodities_per_leg=max_commodities_per_leg,
        max_loop_leg_ly=max_loop_leg_ly,
        max_relocation_hops=max_relocation_hops,
        horizon_cycles=horizon_cycles,
        blacklist=blacklist,
        top_n=5,
    )
    if not top:
        return RouteSwitchDecision(
            should_switch=False,
            reason="no_eligible_candidate_loop_found",
            current_cycle_profit=current_cycle_profit,
            current_credits_per_hour=round(cur_cph, 1),
            current_exhausted=cur_exhausted,
            best_candidate=None,
            top_candidates=(),
        )

    best = top[0]
    if cur_exhausted:
        return RouteSwitchDecision(
            should_switch=True,
            reason=(
                f"current_route_exhausted({current_cycle_profit:,} < {min_cycle_profit:,} Cr); "
                f"relocating to {best.station_a.station} <-> {best.station_b.station} "
                f"({best.cycle_profit:,} Cr/cycle, {best.credits_per_hour/1e6:.1f}M Cr/h, "
                f"{best.relocation_distance_ly:.1f} ly / ~{best.relocation_hops} jumps)"
            ),
            current_cycle_profit=current_cycle_profit,
            current_credits_per_hour=round(cur_cph, 1),
            current_exhausted=True,
            best_candidate=best,
            top_candidates=tuple(top),
        )

    ratio = (best.credits_per_hour / cur_cph) if cur_cph > 0 else float("inf")
    if best.expected_net_gain_cr >= int(min_switch_net_gain) and ratio >= float(min_switch_ratio):
        return RouteSwitchDecision(
            should_switch=True,
            reason=(
                f"better_loop_found({best.station_a.station} <-> {best.station_b.station}: "
                f"{best.credits_per_hour/1e6:.1f}M vs {cur_cph/1e6:.1f}M Cr/h [{ratio:.2f}x], "
                f"net_gain=+{best.expected_net_gain_cr:,} Cr after -{best.relocation_opportunity_cost_cr:,} Cr "
                f"relocation cost over {best.relocation_distance_ly:.1f} ly)"
            ),
            current_cycle_profit=current_cycle_profit,
            current_credits_per_hour=round(cur_cph, 1),
            current_exhausted=False,
            best_candidate=best,
            top_candidates=tuple(top),
        )

    return RouteSwitchDecision(
        should_switch=False,
        reason=(
            f"stay_on_current_route(best={best.station_a.station}<->{best.station_b.station}: "
            f"{best.credits_per_hour/1e6:.1f}M vs {cur_cph/1e6:.1f}M Cr/h, "
            f"net_gain={best.expected_net_gain_cr:+,} Cr < threshold {min_switch_net_gain:,} Cr)"
        ),
        current_cycle_profit=current_cycle_profit,
        current_credits_per_hour=round(cur_cph, 1),
        current_exhausted=False,
        best_candidate=best,
        top_candidates=tuple(top),
    )


def build_route_for_candidate(base_route: TradeLoopRoute, cand: LoopCandidate) -> TradeLoopRoute:
    """Create a new TradeLoopRoute targeting cand.station_a <-> cand.station_b."""
    ep_a = cand.station_a.to_endpoint()
    ep_b = cand.station_b.to_endpoint()

    def _fallback_order(plans: tuple[PlannedPurchase, ...], default_order: CommodityOrder) -> CommodityOrder:
        if plans:
            p0 = plans[0]
            return CommodityOrder(
                commodity=p0.commodity,
                display_name=p0.display_name or p0.commodity,
                amount=None,
                max_buy_price=max(1, p0.buy_price * 2),
                min_sell_price=max(p0.buy_price + 1, p0.expected_sell_price),
                min_profit_per_ton=1,
            )
        return default_order

    out_order = _fallback_order(cand.outbound_plan, base_route.outbound.order)
    ret_order = _fallback_order(cand.return_plan, base_route.return_leg.order)
    max_hops = max(2, cand.loop_hops_per_leg)

    return TradeLoopRoute(
        schema_version=base_route.schema_version,
        route_name=f"Auto: {ep_a.station} <-> {ep_b.station}",
        ship=base_route.ship,
        outbound=TradeLeg(
            name="outbound",
            origin=ep_a,
            destination=ep_b,
            order=out_order,
            max_hops=max_hops,
        ),
        return_leg=TradeLeg(
            name="return",
            origin=ep_b,
            destination=ep_a,
            order=ret_order,
            max_hops=max_hops,
        ),
        limits=base_route.limits,
        safety=base_route.safety,
        digest=base_route.digest,
        dynamic_trade=base_route.dynamic_trade,
        autonomous=base_route.autonomous,
        fuel_scoop=base_route.fuel_scoop,
    )
