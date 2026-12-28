"""Read-only, deterministic Elite Dangerous trade *proposal* planner.

No game input, live JSON polling, networking, order execution or automatic retries.
All prices, routes, time bounds and fees are caller-supplied observations/estimates.
A valid task plan is a proposal, NOT live authority; recheck every local quote.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, asdict
from fractions import Fraction
import heapq
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Optional, Tuple

from elite_task_plan import parse_task, strict_loads
from trade_validation_lab import Rejected

MAX_MARKETS = 32
MAX_QUOTES = 128
MAX_PATHS = 256
MAX_HOPS = 16
MAX_CREDITS = 10**14
PAD_SIZE = {"S": 0, "M": 1, "L": 2}


def require(ok, message):
    if not ok:
        raise Rejected(message)


def obj(value, keys, where):
    require(type(value) is dict and set(value) == set(keys),
            f"{where}: unknown or missing fields")
    return value


def int_field(value, where, minimum=0, maximum=MAX_CREDITS):
    require(type(value) is int and minimum <= value <= maximum, f"{where}: invalid integer")
    return value


def label(value, where):
    require(type(value) is str and 0 < len(value) <= 120 and value == value.strip()
            and not any(ord(ch) < 32 for ch in value), f"{where}: invalid label")
    return value


def seq(value, where, maximum, minimum=0):
    require(type(value) is list and minimum <= len(value) <= maximum,
            f"{where}: invalid list length")
    return value


def pad(value, where):
    require(type(value) is str and value in PAD_SIZE, f"{where}: invalid pad")
    return value


def commodity(value, where):
    require(type(value) is str and re.fullmatch(r"[a-z0-9_]{1,60}", value) is not None,
            f"{where}: canonical commodity token required")
    return value


def age_ok(timestamp, when, maximum):
    return 0 <= when - timestamp <= maximum


@dataclass(frozen=True)
class Quote:
    commodity: str
    buy: int
    sell: int
    stock: int
    demand: int


@dataclass(frozen=True)
class Market:
    market: int
    system: str
    system_address: int
    station: str
    max_pad: str
    observed_at: int
    source: str
    dwell_seconds: int
    quotes: tuple[Quote, ...]


@dataclass(frozen=True)
class Hop:
    from_system: str
    from_address: int
    to_system: str
    to_address: int
    distance_mly: int


@dataclass(frozen=True)
class PathProof:
    origin_market: int
    destination_market: int
    observed_at: int
    source: str
    verified: bool
    hops: tuple[Hop, ...]
    travel_seconds: int
    expenses_cr_upper: int
    fuel_milli_tons_upper: int


@dataclass(frozen=True)
class Ship:
    observed_at: int
    current_market: int
    current_system_address: int
    current_station: str
    docked: bool
    pad: str
    cargo_capacity: int
    occupied: int
    credits: int
    reserve: int
    laden_range_mly: int
    fuel_milli_tons: int
    crew_profit_bps: int


@dataclass(frozen=True)
class Limits:
    market_max_age: int
    path_max_age: int
    runtime_quote_max_age: int
    max_seconds: int
    min_fuel: int


@dataclass(frozen=True)
class Inputs:
    as_of: int
    mode: str
    ship: Ship
    limits: Limits
    markets: tuple[Market, ...]
    paths: tuple[PathProof, ...]


def parse_inputs(raw: str) -> Inputs:
    d = obj(strict_loads(raw), ("version", "mode", "as_of", "ship", "limits", "markets", "paths"), "root")
    int_field(d["version"], "version", 1, 1)
    require(d["mode"] in ("snapshot", "fixture"), "mode: expected snapshot or fixture")
    now = int_field(d["as_of"], "as_of", 1, 10**12)
    l = obj(d["limits"], Limits.__annotations__, "limits")
    limits = Limits(
        int_field(l["market_max_age"], "market_max_age", 1, 86400),
        int_field(l["path_max_age"], "path_max_age", 1, 86400),
        int_field(l["runtime_quote_max_age"], "runtime_quote_max_age", 1, 60),
        int_field(l["max_seconds"], "max_seconds", 1, 86400),
        int_field(l["min_fuel"], "min_fuel", 1, 1000))
    s = obj(d["ship"], Ship.__annotations__, "ship")
    require(s["docked"] is True, "ship: exact current docked state required")
    ship = Ship(
        int_field(s["observed_at"], "ship observed_at", 1, now),
        int_field(s["current_market"], "ship market", 1),
        int_field(s["current_system_address"], "ship system address", 1, 2**64-1),
        label(s["current_station"], "ship station"),
        True,
        pad(s["pad"], "ship pad"),
        int_field(s["cargo_capacity"], "ship cargo capacity", 1, 10000),
        int_field(s["occupied"], "ship occupied", 0, 10000),
        int_field(s["credits"], "ship credits"),
        int_field(s["reserve"], "ship reserve"),
        int_field(s["laden_range_mly"], "laden jump range", 1, 10**7),
        int_field(s["fuel_milli_tons"], "ship fuel", 1, 10**7),
        int_field(s["crew_profit_bps"], "crew profit basis points", 0, 10000))
    require(age_ok(ship.observed_at, now, limits.runtime_quote_max_age), "ship: stale state")
    require(ship.occupied <= ship.cargo_capacity, "ship: occupied exceeds capacity")
    require(ship.credits >= ship.reserve, "ship: credits below reserve")
    require(ship.fuel_milli_tons >= limits.min_fuel * 1000, "ship: fuel below reserve")

    systems_by_id, systems_by_name = {}, {}
    markets_by_id, station_by_name = {}, {}

    def add_system(address, name):
        require(address not in systems_by_id or systems_by_id[address] == name,
                "system address/name conflict")
        folded = name.casefold()
        require(folded not in systems_by_name or systems_by_name[folded] == address,
                "system name/address conflict")
        systems_by_id[address] = name
        systems_by_name[folded] = address

    for raw_m in seq(d["markets"], "markets", MAX_MARKETS, 1):
        m = obj(raw_m, Market.__annotations__, "market")
        mid = int_field(m["market"], "market ID", 1)
        require(mid not in markets_by_id, "duplicate market ID")
        system = label(m["system"], "market system")
        address = int_field(m["system_address"], "market system address", 1, 2**64-1)
        add_system(address, system)
        station = label(m["station"], "market station")
        station_key = (address, station.casefold())
        require(station_key not in station_by_name, "duplicate station/market identity")
        station_by_name[station_key] = mid
        quote_map = {}
        for raw_q in seq(m["quotes"], "quotes", MAX_QUOTES):
            q = obj(raw_q, Quote.__annotations__, "quote")
            item = commodity(q["commodity"], "quote commodity")
            require(item not in quote_map, f"duplicate commodity {item} in market {mid}")
            quote_map[item] = Quote(item,
                int_field(q["buy"], "quote buy"), int_field(q["sell"], "quote sell"),
                int_field(q["stock"], "quote stock", 0, 10**12),
                int_field(q["demand"], "quote demand", 0, 10**12))
        markets_by_id[mid] = Market(mid, system, address, station,
            pad(m["max_pad"], "market pad"), int_field(m["observed_at"], "market observed_at", 1, now),
            label(m["source"], "market source"),
            int_field(m["dwell_seconds"], "market dwell", 1, 86400),
            tuple(quote_map[k] for k in sorted(quote_map)))
    require(ship.current_market in markets_by_id, "current market missing")
    current = markets_by_id[ship.current_market]
    require((current.system_address, current.station) == (ship.current_system_address, ship.current_station),
            "current ship and market identity mismatch")
    require(PAD_SIZE[current.max_pad] >= PAD_SIZE[ship.pad], "current pad incompatible")
    path_map = {}
    for raw_p in seq(d["paths"], "paths", MAX_PATHS):
        p = obj(raw_p, PathProof.__annotations__, "path")
        origin = int_field(p["origin_market"], "path origin", 1)
        dest = int_field(p["destination_market"], "path destination", 1)
        require(origin != dest and origin in markets_by_id and dest in markets_by_id,
                "path: invalid market endpoints")
        require((origin, dest) not in path_map, "duplicate directed path")
        require(type(p["verified"]) is bool, "path: verified must be boolean")
        start, end = markets_by_id[origin], markets_by_id[dest]
        last = start.system_address
        visited = {last}
        hops = []
        for raw_h in seq(p["hops"], "path hops", MAX_HOPS):
            h = obj(raw_h, Hop.__annotations__, "hop")
            a = int_field(h["from_address"], "hop from address", 1, 2**64-1)
            b = int_field(h["to_address"], "hop to address", 1, 2**64-1)
            an = label(h["from_system"], "hop from name")
            bn = label(h["to_system"], "hop to name")
            add_system(a, an)
            add_system(b, bn)
            require(a == last and b not in visited, "path: discontinuous or cyclic hops")
            visited.add(b)
            last = b
            hops.append(Hop(an, a, bn, b, int_field(h["distance_mly"], "hop distance", 1, 10**7)))
        require(last == end.system_address and bool(hops) == (start.system_address != end.system_address),
                "path: hops do not connect exact endpoint systems")
        fuel = int_field(p["fuel_milli_tons_upper"], "path fuel upper bound", 1, 10**7)
        path_map[(origin, dest)] = PathProof(origin, dest,
            int_field(p["observed_at"], "path observed_at", 1, now),
            label(p["source"], "path source"), p["verified"], tuple(hops),
            int_field(p["travel_seconds"], "path travel seconds", 1, 86400),
            int_field(p["expenses_cr_upper"], "path expenses upper bound"),
            fuel)
    return Inputs(now, d["mode"], ship, limits,
                  tuple(markets_by_id[k] for k in sorted(markets_by_id)),
                  tuple(path_map[k] for k in sorted(path_map)))


@dataclass(frozen=True)
class Leg:
    origin: Market
    destination: Market
    path: PathProof
    commodity: str
    amount: int
    buy_price: int
    sell_price: int
    gross_profit_cr: int
    wages_upper_cr: int
    net_profit_cr: int
    end_balance_cr: int


@dataclass(frozen=True)
class Candidate:
    legs: tuple[Leg, ...]
    seconds: int
    net_profit_cr: int
    end_balance_cr: int
    fuel_upper_milli_tons: int

    @property
    def kind(self):
        return "round_trip" if len(self.legs) == 2 else "one_way"

    @property
    def sort_key(self):
        # Exact rational ordering. Stable, deterministic tie break on route & commodity.
        return (-Fraction(self.net_profit_cr * 3600, self.seconds),
                -self.net_profit_cr, self.seconds, len(self.legs),
                tuple((leg.origin.market, leg.destination.market, leg.commodity)
                      for leg in self.legs))


def _path_is_eligible(inputs, path, when, fuel_left, rejected):
    if not path.verified:
        rejected["path_unverified"] += 1
        return False
    if not age_ok(path.observed_at, when, inputs.limits.path_max_age):
        rejected["path_stale_at_departure"] += 1
        return False
    if any(h.distance_mly > inputs.ship.laden_range_mly for h in path.hops):
        rejected["jump_exceeds_laden_range"] += 1
        return False
    if fuel_left - path.fuel_milli_tons_upper < inputs.limits.min_fuel * 1000:
        rejected["fuel_reserve"] += 1
        return False
    return True


def _legs(inputs, origin, destination, path, *, balance, depart, arrive,
          fuel_left, rejected):
    """Enumerate positive trades for one already proven directed path."""
    if PAD_SIZE[destination.max_pad] < PAD_SIZE[inputs.ship.pad]:
        rejected["destination_pad_incompatible"] += 1
        return
    if not _path_is_eligible(inputs, path, depart, fuel_left, rejected):
        return
    if not age_ok(origin.observed_at, depart, inputs.limits.market_max_age):
        rejected["origin_market_stale_at_purchase"] += 1
        return
    if not age_ok(destination.observed_at, arrive, inputs.limits.market_max_age):
        rejected["destination_market_stale_at_sale"] += 1
        return
    if arrive > inputs.as_of + inputs.limits.max_seconds:
        rejected["estimated_time_exceeds_limit"] += 1
        return
    destination_quotes = {q.commodity: q for q in destination.quotes}
    budget = balance - inputs.ship.reserve - path.expenses_cr_upper
    for buy in origin.quotes:
        sell = destination_quotes.get(buy.commodity)
        if sell is None:
            rejected["no_matching_sell_quote"] += 1
            continue
        if not (buy.buy > 0 and sell.sell > buy.buy and buy.stock > 0 and sell.demand > 0):
            rejected["no_positive_available_margin"] += 1
            continue
        amount = min(inputs.ship.cargo_capacity - inputs.ship.occupied, buy.stock, sell.demand,
                     max(0, budget) // buy.buy)
        if amount <= 0:
            rejected["insufficient_cargo_or_credits"] += 1
            continue
        gross = amount * (sell.sell - buy.buy)
        wages = (gross * inputs.ship.crew_profit_bps + 9999) // 10000
        net = gross - wages - path.expenses_cr_upper
        if net <= 0:
            rejected["nonpositive_net_profit"] += 1
            continue
        yield Leg(origin, destination, path, buy.commodity, amount, buy.buy, sell.sell,
                  gross, wages, net, balance + net)


def _stages_for(candidate):
    start = candidate.legs[0].origin
    stages = [{"kind": "fly_to_system", "system": start.system},
              {"kind": "fly_to_station", "system": start.system, "station": start.station,
               "market": start.market},
              {"kind": "dock", "system": start.system, "station": start.station,
               "market": start.market}]
    for leg in candidate.legs:
        a, b = leg.origin, leg.destination
        stages.append({"kind": "buy", "system": a.system, "station": a.station, "market": a.market,
                       "commodity": leg.commodity, "amount": leg.amount,
                       "unit_price": leg.buy_price, "budget": leg.amount * leg.buy_price})
        for hop in leg.path.hops:
            stages.append({"kind": "fly_to_system", "system": hop.to_system})
        if not leg.path.hops:
            # Required explicit matching system stage. A live controller must recognize
            # same-system/already-docked stages as verified no-ops, not issue a jump.
            stages.append({"kind": "fly_to_system", "system": b.system})
        stages.extend([{"kind": "fly_to_station", "system": b.system, "station": b.station,
                        "market": b.market},
                       {"kind": "dock", "system": b.system, "station": b.station,
                        "market": b.market},
                       {"kind": "sell", "system": b.system, "station": b.station, "market": b.market,
                        "commodity": leg.commodity, "amount": leg.amount, "unit_price": leg.sell_price}])
    return stages


def proposal_digest(report):
    """Stable checksum binds all proposal fields; integrity only, NOT authorization."""
    payload = {k: v for k, v in report.items() if k != "proposal_digest"}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _candidate_report(candidate, inputs):
    # Existing task schema deliberately does not include system addresses. Preserve
    # exact mappings and paths alongside it; never resolve from ambiguous labels.
    task = {"version": 1,
            "stages": _stages_for(candidate),
            "stop": {"cycles": 1, "max_seconds": inputs.limits.max_seconds,
                     "max_age": inputs.limits.runtime_quote_max_age,
                     "min_fuel": inputs.limits.min_fuel,
                     "credit_reserve": inputs.ship.reserve}}
    digest = parse_task(json.dumps(task, ensure_ascii=False)).digest
    system_ids = {}
    for leg in candidate.legs:
        for market in (leg.origin, leg.destination):
            system_ids[market.system] = market.system_address
        for hop in leg.path.hops:
            system_ids[hop.from_system] = hop.from_address
            system_ids[hop.to_system] = hop.to_address
    profit_per_hour = candidate.net_profit_cr * 3600 // candidate.seconds
    report = {"kind": candidate.kind, "estimated_seconds": candidate.seconds,
            "estimated_net_profit_cr": candidate.net_profit_cr,
            "estimated_net_profit_per_hour_cr_floor": profit_per_hour,
            "estimated_end_balance_cr": candidate.end_balance_cr,
            "fuel_upper_milli_tons": candidate.fuel_upper_milli_tons,
            "task": task, "task_digest": digest, "system_addresses": system_ids,
            "planning_evidence": {"as_of": inputs.as_of, "mode": inputs.mode,
                                  "ship": asdict(inputs.ship), "limits": asdict(inputs.limits)},
            "market_bindings": {
                str(m.market): {"station": m.station, "system": m.system, "system_address": m.system_address,
                                "pad": m.max_pad, "source": m.source, "observed_at": m.observed_at}
                for leg in candidate.legs for m in (leg.origin, leg.destination)},
            "legs": [{"origin_market": leg.origin.market, "destination_market": leg.destination.market,
                      "commodity": leg.commodity, "amount": leg.amount, "buy_price": leg.buy_price,
                      "sell_price": leg.sell_price,
                      "purchase_quote": asdict(next(q for q in leg.origin.quotes if q.commodity == leg.commodity)),
                      "sale_quote": asdict(next(q for q in leg.destination.quotes if q.commodity == leg.commodity)),
                      "purchase_total_max_cr": leg.amount * leg.buy_price,
                      "sale_total_min_cr": leg.amount * leg.sell_price,
                      "gross_profit_cr": leg.gross_profit_cr,
                      "wages_upper_cr": leg.wages_upper_cr,
                      "expenses_upper_cr": leg.path.expenses_cr_upper,
                      "net_profit_cr": leg.net_profit_cr, "end_balance_cr": leg.end_balance_cr,
                      "path_proof": asdict(leg.path)} for leg in candidate.legs],
            "requires_fresh_local_revalidation": True}
    report["proposal_digest"] = proposal_digest(report)
    return report


def plan(inputs: Inputs, *, top=5):
    """Return strictly ranked one-way and two-station round-trip proposals.

    All route/fuel/dwell/expense estimates supplied by caller are treated as bounds.
    Prices and stock/demand are estimates, not fills. No predicted refuel credit,
    no assumed reverse leg, no stock reuse across cycles.
    """
    require(type(top) is int and 1 <= top <= 20, "top: expected integer in 1..20")
    require(type(inputs) is Inputs, "expected parsed Inputs")
    # The pure API might receive manually constructed or dataclasses.replace()-ed
    # objects instead of parser output. Revalidate before issuing a proposal.
    try:
        inputs = parse_inputs(json.dumps({"version": 1, **asdict(inputs)},
                                         ensure_ascii=False, separators=(",", ":")))
    except Rejected:
        raise
    except (TypeError, ValueError) as exc:
        raise Rejected("invalid Inputs object") from exc
    markets = {m.market: m for m in inputs.markets}
    paths = {(p.origin_market, p.destination_market): p for p in inputs.paths}
    a = markets[inputs.ship.current_market]
    rejected = Counter()
    seen = Counter()
    # Restrict starting market to actual user-supplied dock. No deadheading or invented route.
    def enumerate_candidates(kind):
        for b in inputs.markets:
            if b.market == a.market:
                continue
            outbound = paths.get((a.market, b.market))
            if outbound is None:
                rejected["outbound_path_missing"] += (kind == "one_way")
                continue
            reverse = paths.get((b.market, a.market))
            if kind == "round_trip" and reverse is None:
                rejected["return_path_missing"] += 1
                continue
            departure = inputs.as_of + a.dwell_seconds
            arrival = departure + outbound.travel_seconds + b.dwell_seconds
            # Avoid duplicate rejection counters when enumerating the round trip.
            stats = rejected if kind == "one_way" else Counter()
            for first in _legs(inputs, a, b, outbound, balance=inputs.ship.credits,
                               depart=departure, arrive=arrival, fuel_left=inputs.ship.fuel_milli_tons,
                               rejected=stats):
                if kind == "one_way":
                    seen[kind] += 1
                    yield Candidate((first,), arrival - inputs.as_of, first.net_profit_cr,
                                    first.end_balance_cr, outbound.fuel_milli_tons_upper)
                else:
                    # Arrive-time includes B dwell (sell then buy, service). No implicit
                    # replenishment or extra load assumed between the two distinct markets.
                    back_arrival = arrival + reverse.travel_seconds + a.dwell_seconds
                    for second in _legs(inputs, b, a, reverse, balance=first.end_balance_cr,
                                        depart=arrival, arrive=back_arrival,
                                        fuel_left=inputs.ship.fuel_milli_tons-outbound.fuel_milli_tons_upper,
                                        rejected=rejected):
                        seen[kind] += 1
                        yield Candidate((first, second), back_arrival-inputs.as_of,
                                        first.net_profit_cr+second.net_profit_cr,
                                        second.end_balance_cr,
                                        outbound.fuel_milli_tons_upper+reverse.fuel_milli_tons_upper)
    best_one = heapq.nsmallest(top, enumerate_candidates("one_way"), key=lambda c: c.sort_key)
    best_round = heapq.nsmallest(top, enumerate_candidates("round_trip"), key=lambda c: c.sort_key)
    combined = heapq.nsmallest(top, best_one + best_round, key=lambda c: c.sort_key)
    return {"status": ("fixture_proposals" if inputs.mode == "fixture" else "snapshot_proposals")
                      if combined else "no_feasible_candidate",
            "as_of": inputs.as_of,
            "mode": inputs.mode,
            "authority": "advisory_only_never_live_execution",
            "candidate_counts": {k: seen[k] for k in ("one_way", "round_trip")},
            "rejection_counts": {k: v for k,v in sorted(rejected.items()) if v},
            "best_one_way": _candidate_report(best_one[0], inputs) if best_one else None,
            "best_round_trip": _candidate_report(best_round[0], inputs) if best_round else None,
            "ranked": [_candidate_report(c, inputs) for c in combined],
            "notes": ["Prices, stock, demand, travel and fee/fuel estimates are input evidence only.",
                      "No live order authorized; revalidate exact local Market.json and journal before each action.",
                      "No repeated cycles: refresh both market snapshots after completing a proposal.",
                      "System-address and path proof sidecars must be enforced by the runtime.",
                      "Displayed demand is conservatively capped; additional demand is not assumed.",
                      "No implicit intermediate or destination refueling included in feasibility."]}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", type=Path, required=True, help="explicit offline snapshot JSON")
    p.add_argument("--top", type=int, default=5)
    a = p.parse_args(argv)
    try:
        # Bounded initial read protects strict_loads from large arbitrary files.
        with a.input.open("rb") as f:
            raw = f.read(1_000_001)
        require(len(raw) <= 1_000_000, "oversized input")
        inputs = parse_inputs(raw.decode("utf-8-sig"))
        print(json.dumps(plan(inputs, top=a.top), ensure_ascii=True, indent=2))
    except (OSError, UnicodeError, Rejected, TypeError) as exc:
        print(json.dumps({"status": "rejected", "reason": str(exc)}, ensure_ascii=True))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
