"""Versioned Trade Dangerous 13.2.4 structured-result adapter.

Consumes the documented planner RunResult DTO (not human-readable --raw
output). Proposals require independent strict trade_route_planner evidence.
No network, game input, solver invocation, market commands or state writes.
The separate optional TD lab may produce an export with export_run_result().
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime
from fractions import Fraction
import hashlib
from importlib.metadata import version as package_version
from itertools import product
import json
import math
from pathlib import Path
import sys

from trade_validation_lab import Rejected
from trade_route_planner import (
    Inputs, int_field, label, commodity, obj, parse_inputs, plan, PAD_SIZE,
    seq, require, strict_loads,
)

TD_VERSION = "13.2.4"
TD_EXPORT_FORMAT = "edap-tradedangerous-run-result-v1"
MAX_ROUTES = 10
MAX_LINES = 16
MAX_PROJECTIONS = 128
MAX_EXPORT_BYTES = 1_000_000


def export_run_result(result):
    """Call only in separately provisioned TD 13.2.4 process after API returns.

    This is EDAP's JSON envelope, not an alleged built-in TD --json option.
    It deliberately does not invoke solver, choose DB or inspect game state.
    """
    require(package_version("tradedangerous") == TD_VERSION, "unsupported TD installed version")
    require(is_dataclass(result) and type(result).__name__ == "RunResult" and
            type(result).__module__ == "tradedangerous.planner.run_result",
            "expected official RunResult DTO")

    def serialise(value):
        if isinstance(value, datetime):
            return value.isoformat()
        raise TypeError("unsupported DTO value")

    raw = json.dumps({"format": TD_EXPORT_FORMAT, "td_version": TD_VERSION,
                      "result": asdict(result)}, default=serialise,
                     ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    # Reject incompatible/oversized/non-finite schema here before handing off.
    parse_td_export(raw)
    return raw


def _fields(value, keys, where):
    # Fail on missing consumed fields, explicitly ignore display/diagnostic fields;
    # upstream exact version is pinned and none of those fields authorize actions.
    require(type(value) is dict and set(keys) <= set(value), f"{where}: missing fields")
    return value


def _finite(value, where):
    require(type(value) in (float, int) and abs(value) <= 10**9 and math.isfinite(value),
            f"{where}: invalid real value")
    return float(value)


@dataclass(frozen=True)
class TDStation:
    station_id: int
    name: str
    system_id: int
    system_name: str
    max_pad_size: str


@dataclass(frozen=True)
class TDSystem:
    system_id: int
    name: str
    coordinates: tuple[float, float, float]


@dataclass(frozen=True)
class TDCargo:
    item_id: int
    item_name: str
    quantity: int
    buy_price: int
    sell_price: int
    source_supply_units: int
    destination_demand_units: int
    effective_destination_demand_units: int
    bulk_sale_tax_sensitive: bool


@dataclass(frozen=True)
class TDHop:
    source: TDStation
    destination: TDStation
    systems: tuple[TDSystem, ...]
    distance_mly_upper: tuple[int, ...]
    cargo: tuple[TDCargo, ...]


@dataclass(frozen=True)
class TDRoute:
    index: int
    hops: tuple[TDHop, ...]


def _station(raw):
    s = _fields(raw, ("station_id", "name", "system_id", "system_name", "max_pad_size", "market"), "TD station")
    require(s["market"] == "Y", "TD station market not confirmed")
    require(s["max_pad_size"] in ("S", "M", "L"), "TD station pad unverified")
    return TDStation(int_field(s["station_id"], "TD station ID", 1, 2**64-2),
                     label(s["name"], "TD station name"),
                     int_field(s["system_id"], "TD system ID", 1, 2**64-2),
                     label(s["system_name"], "TD system name"),
                     s["max_pad_size"])


def _system(raw):
    s = _fields(raw, ("system_id", "name", "x", "y", "z"), "TD route system")
    return TDSystem(int_field(s["system_id"], "TD route system ID", 1, 2**64-2),
                    label(s["name"], "TD route system name"),
                    tuple(_finite(s[k], "TD coordinate") for k in ("x", "y", "z")))


def _cargo(raw):
    keys = (*TDCargo.__annotations__, "profit_per_unit", "total_cost", "total_profit")
    c = _fields(raw, keys, "TD cargo line")
    require(type(c["bulk_sale_tax_sensitive"]) is bool, "TD bulk cap flag invalid")
    line = TDCargo(
        int_field(c["item_id"], "TD item ID", 1, 2**64-2),
        label(c["item_name"], "TD item name"),
        int_field(c["quantity"], "TD cargo quantity", 1, 10_000),
        int_field(c["buy_price"], "TD buy price", 1),
        int_field(c["sell_price"], "TD sell price", 1),
        int_field(c["source_supply_units"], "TD supply", 0, 10**12),
        int_field(c["destination_demand_units"], "TD demand", 0, 10**12),
        int_field(c["effective_destination_demand_units"], "TD effective demand", 0, 10**12),
        c["bulk_sale_tax_sensitive"])
    require(line.sell_price > line.buy_price and
            line.quantity <= min(line.source_supply_units, line.effective_destination_demand_units),
            "TD cargo quantity/prices outside reported bounds")
    # --no-bulk-cap is not accepted. The upstream user-visible full-demand
    # option must not undermine our conservative quantity bound.
    cap = line.destination_demand_units // 4 if line.bulk_sale_tax_sensitive else line.destination_demand_units
    require(line.effective_destination_demand_units <= cap, "TD effective demand exceeds safe cap")
    margin = line.sell_price - line.buy_price
    require(int_field(c["profit_per_unit"], "TD margin", 1) == margin and
            int_field(c["total_cost"], "TD line cost", 1, 10**18) == line.quantity * line.buy_price and
            int_field(c["total_profit"], "TD line profit", 1, 10**18) == line.quantity * margin,
            "TD cargo totals disagree")
    return line


def _hop(raw, source, destination):
    h = _fields(raw, ("source_station", "destination_station", "cargo", "raw_profit", "jump_path"), "TD hop")
    require(_station(h["source_station"]) == source and _station(h["destination_station"]) == destination,
            "TD route/hop station mismatch")
    cargo = _fields(h["cargo"], ("lines", "units_loaded", "total_cost", "total_profit"), "TD cargo")
    lines = tuple(_cargo(x) for x in seq(cargo["lines"], "TD cargo lines", MAX_LINES, 1))
    require(len({x.item_id for x in lines}) == len(lines), "TD repeated item ID")
    qty = sum(c.quantity for c in lines)
    cost = sum(c.quantity * c.buy_price for c in lines)
    profit = sum(c.quantity * (c.sell_price-c.buy_price) for c in lines)
    require(qty == int_field(cargo["units_loaded"], "TD units", 1, 10000) and
            cost == int_field(cargo["total_cost"], "TD cargo cost", 1, 10**18) and
            profit == int_field(cargo["total_profit"], "TD cargo profit", 1, 10**18) and
            profit == int_field(h["raw_profit"], "TD hop profit", 1, 10**18),
            "TD hop cargo totals disagree")
    p = _fields(h["jump_path"], ("source_system_id", "destination_system_id", "systems", "distance_ly",
                                 "jumps", "is_same_system", "is_reachable"), "TD jump path")
    require(p["is_reachable"] is True, "TD path is not a reachable route")
    require(int_field(p["source_system_id"], "TD path source", 1, 2**64-2) == source.system_id and
            int_field(p["destination_system_id"], "TD path destination", 1, 2**64-2) == destination.system_id,
            "TD path endpoints mismatch")
    systems = tuple(_system(s) for s in seq(p["systems"], "TD path systems", 17, 1))
    same = source.system_id == destination.system_id
    require(p["is_same_system"] is same and len(systems) == int_field(p["jumps"], "TD jumps",0,16)+1 and
            (len(systems) == 1) == same, "TD path length mismatch")
    require(systems[0].system_id == source.system_id and systems[-1].system_id == destination.system_id and
            systems[0].name.casefold() == source.system_name.casefold() and
            systems[-1].name.casefold() == destination.system_name.casefold() and
            len({s.system_id for s in systems}) == len(systems),
            "TD path system chain inconsistent")
    distances = [math.dist(a.coordinates,b.coordinates) for a,b in zip(systems, systems[1:])]
    require(all(x > 0 for x in distances) and
            math.isclose(sum(distances), _finite(p["distance_ly"], "TD path length"), abs_tol=1e-6, rel_tol=1e-8),
            "TD path geometry mismatch")
    # Round up per hop, independently compare to trusted mapped path bounds later.
    return TDHop(source, destination, systems, tuple(math.ceil(x*1000) for x in distances), lines)


def parse_td_export(raw):
    d = obj(strict_loads(raw), ("format", "td_version", "result"), "TD export")
    require(d["format"] == TD_EXPORT_FORMAT and d["td_version"] == TD_VERSION,
            "unsupported TD result version or format")
    result = obj(d["result"], ("routes", "diagnostics", "warnings"), "TD RunResult")
    require(type(result["diagnostics"]) is dict and result["warnings"] == [],
            "partial or warning-bearing TD result not accepted")
    routes, excluded = [], []
    for index, raw_route in enumerate(seq(result["routes"], "TD routes", MAX_ROUTES)):
        try:
            r = _fields(raw_route, ("stations", "hops", "total_raw_profit", "start_positioning",
                                    "end_positioning", "arrival_hops"), "TD route")
            require(r["start_positioning"] is None and r["end_positioning"] is None and
                    r["arrival_hops"] is None, "TD positioning/towards unsupported")
            stations = tuple(_station(x) for x in seq(r["stations"], "TD stations", 3, 2))
            raw_hops = seq(r["hops"], "TD hops", 2, 1)
            require(len(stations) == len(raw_hops)+1, "TD station/hop count mismatch")
            require(len(raw_hops) == 1 or stations[2] == stations[0], "only two-station round trips supported")
            require(stations[0].station_id != stations[1].station_id, "TD repeated origin/destination")
            hops = tuple(_hop(h, a, b) for h,a,b in zip(raw_hops,stations,stations[1:]))
            require(sum(c.quantity*(c.sell_price-c.buy_price) for h in hops for c in h.cargo) ==
                    int_field(r["total_raw_profit"], "TD route profit", 1, 10**18), "TD route profit disagrees")
            routes.append(TDRoute(index,hops))
        except Rejected as exc:
            excluded.append({"route_index": index, "reason": str(exc)})
    return tuple(routes), excluded


def _maps(raw, inputs):
    d = obj(strict_loads(raw), ("version", "stations", "systems", "items"), "TD identity mappings")
    int_field(d["version"], "mapping version", 1, 1)
    ids, addresses, symbols = {}, {}, {}
    markets = {m.market:m for m in inputs.markets}
    sys_names = {m.system_address:m.system for m in inputs.markets}
    for path in inputs.paths:
        for hop in path.hops:
            sys_names[hop.from_address]=hop.from_system
            sys_names[hop.to_address]=hop.to_system
    for value in seq(d["stations"], "station maps", 32, 1):
        m = obj(value, ("td_station_id", "market"), "station mapping")
        key = int_field(m["td_station_id"], "TD mapped station", 1, 2**64-2)
        val = int_field(m["market"], "official mapped market", 1)
        require(key not in ids and val not in ids.values() and val in markets, "station mapping ambiguous/missing")
        ids[key]=val
    for value in seq(d["systems"], "system maps", 128, 1):
        m = obj(value, ("td_system_id", "system_address", "system_name"), "system mapping")
        key = int_field(m["td_system_id"], "TD mapped system", 1, 2**64-2)
        val = int_field(m["system_address"], "official mapped system", 1, 2**64-2)
        name = label(m["system_name"], "official system name")
        require(key not in addresses and val not in addresses.values() and sys_names.get(val) == name,
                "system mapping ambiguous/missing")
        addresses[key]=val
    for value in seq(d["items"], "item maps", 128, 1):
        m = obj(value, ("td_item_id", "td_item_name", "commodity"), "item mapping")
        key = int_field(m["td_item_id"], "TD mapped item", 1, 2**64-2)
        name = label(m["td_item_name"], "TD item mapped name")
        symbol = commodity(m["commodity"], "official item symbol")
        require(key not in symbols and symbol not in [x[1] for x in symbols.values()],
                "item mapping ambiguous")
        symbols[key]=(name,symbol)
    return ids,addresses,symbols


def _validate_hop(hop, inputs, ids, addresses):
    markets={m.market:m for m in inputs.markets}
    path_map={(p.origin_market,p.destination_market):p for p in inputs.paths}
    a=markets.get(ids.get(hop.source.station_id))
    b=markets.get(ids.get(hop.destination.station_id))
    require(a is not None and b is not None, "TD station lacks explicit MarketID map")
    for x,m in ((hop.source,a),(hop.destination,b)):
        require(addresses.get(x.system_id) == m.system_address and
                x.name.casefold() == m.station.casefold() and x.system_name.casefold() == m.system.casefold() and
                x.max_pad_size == m.max_pad, "TD station/system/pad disagrees with independent metadata")
        require(PAD_SIZE[m.max_pad] >= PAD_SIZE[inputs.ship.pad], "TD station pad cannot fit ship")
    p=path_map.get((a.market,b.market))
    require(p is not None and p.verified, "independent directed verified path missing")
    expected = ((a.system_address,a.system),)+tuple((h.to_address,h.to_system) for h in p.hops)
    actual=tuple((addresses.get(s.system_id),s.name.casefold()) for s in hop.systems)
    require(actual == tuple((i,n.casefold()) for i,n in expected), "TD route differs from independent path")
    require(len(hop.distance_mly_upper)==len(p.hops) and all(distance <= step.distance_mly
            for distance,step in zip(hop.distance_mly_upper,p.hops)), "TD geometry exceeds verified hop bounds")
    return a,b,p


def _line_cap(line, a, b, symbols):
    known=symbols.get(line.item_id)
    require(known is not None and known[0].casefold()==line.item_name.casefold(), "TD commodity map missing")
    symbol=known[1]
    qa=next((x for x in a.quotes if x.commodity==symbol),None)
    qb=next((x for x in b.quotes if x.commodity==symbol),None)
    require(qa is not None and qb is not None, "independent market quote missing")
    require(0 < qa.buy <= line.buy_price and qb.sell >= line.sell_price,
            "independent price worse than TD proposal")
    safe_demand=qb.demand//4 if line.bulk_sale_tax_sensitive else qb.demand
    cap=min(line.quantity,line.effective_destination_demand_units,qa.stock,safe_demand)
    require(cap>0,"quantity cap exhausted")
    return symbol,cap


def _projection(inputs, route, bound_hops, chosen, symbols):
    # Restrict the earlier single-commodity-per-leg verifier to exactly one line
    # per TD trade hop. Other lines remain candidates, never mixed or extrapolated.
    selected={}
    cap_buy={}
    cap_sell={}
    raw_markets={m.market:asdict(m) for m in inputs.markets}
    for (a,b,p), line in zip(bound_hops,chosen):
        symbol,cap=_line_cap(line,a,b,symbols)
        cap_buy[(a.market,symbol)]=cap
        cap_sell[(b.market,symbol)]=cap
        selected[a.market]=raw_markets[a.market]
        selected[b.market]=raw_markets[b.market]
    base={"version":1, **asdict(inputs)}
    base["markets"]=[]
    for mid in sorted(selected):
        m=asdict(next(x for x in inputs.markets if x.market==mid))
        # Source label makes the derived quantity cap explicit. The original
        # exact rows are kept separately in the adapter result, not fabricated.
        m["source"]="TD quantity-bounded projection; original evidence separate"
        m["quotes"]=[dict(q,stock=min(q["stock"],cap_buy.get((mid,q["commodity"]),0)),
                           demand=min(q["demand"],cap_sell.get((mid,q["commodity"]),0))) for q in m["quotes"]
                       if (mid,q["commodity"]) in cap_buy or (mid,q["commodity"]) in cap_sell]
        base["markets"].append(m)
    base["paths"]=[asdict(p) for _,_,p in bound_hops]
    report=plan(parse_inputs(json.dumps(base)),top=1)
    proposal=report["best_round_trip" if len(bound_hops)==2 else "best_one_way"]
    require(proposal is not None, "projected route fails independent planner bounds")
    require(len(proposal["legs"])==len(bound_hops) and all(
        (leg["origin_market"],leg["destination_market"],leg["commodity"]) ==
        (a.market,b.market,symbols[line.item_id][1]) and leg["amount"]<=line.quantity
        for leg,(a,b,_),line in zip(proposal["legs"],bound_hops,chosen)),
        "projection escaped selected TD route/commodity")
    # This checksum binds original evidence and projection for integrity only.
    result={"td_route_index":route.index,
            "single_commodity_projection": any(len(h.cargo)>1 for h in route.hops),
            "td_version":TD_VERSION,
            "td_hops":[asdict(h) for h in route.hops],
            "selected_td_lines":[asdict(x) for x in chosen],
            "independent_markets":[selected[m] for m in sorted(selected)],
            "proposal":proposal,
            "authority":"advisory_only_never_live_execution"}
    result["adapter_digest"]=hashlib.sha256(json.dumps(result,sort_keys=True,ensure_ascii=False,
                         allow_nan=False,separators=(",",":")).encode("utf-8")).hexdigest()
    return result


def adapt(raw_export, raw_evidence=None, raw_mapping=None, *, top=5):
    """Source DTO -> candidate projections -> existing strict planner.

    With no evidence/mapping return candidates only (no executable plan).
    """
    require(type(top) is int and 1<=top<=20,"invalid top")
    routes,excluded=parse_td_export(raw_export)
    if raw_evidence is None and raw_mapping is None:
        return {"status":"candidate_only" if routes else "no_supported_candidate",
                "td_version":TD_VERSION, "authority":"advisory_only_never_live_execution",
                "candidates":[asdict(r) for r in routes], "excluded":excluded,
                "missing":["independent strict market/path/ship evidence", "explicit TD-to-game ID maps"]}
    require(raw_evidence is not None and raw_mapping is not None,"both evidence and mapping are required")
    inputs=parse_inputs(raw_evidence)
    ids,addresses,symbols=_maps(raw_mapping,inputs)
    result=[]
    projection_count=0
    for route in routes:
        try:
            bound=[_validate_hop(h,inputs,ids,addresses) for h in route.hops]
            require(bound[0][0].market==inputs.ship.current_market,"TD route does not start at current dock")
        except Rejected as exc:
            excluded.append({"route_index":route.index,"reason":str(exc)})
            continue
        count=math.prod(len(h.cargo) for h in route.hops)
        require(projection_count+count<=MAX_PROJECTIONS,"too many TD commodity projections")
        projection_count+=count
        for selected in product(*(h.cargo for h in route.hops)):
            try:
                result.append(_projection(inputs,route,bound,selected,symbols))
            except Rejected as exc:
                excluded.append({"route_index":route.index,"items":[x.item_id for x in selected],"reason":str(exc)})
    result.sort(key=lambda c:(-Fraction(c["proposal"]["estimated_net_profit_cr"]*3600,
                                         c["proposal"]["estimated_seconds"]),
                              -c["proposal"]["estimated_net_profit_cr"],
                              c["proposal"]["estimated_seconds"],
                              c["td_route_index"],c["proposal"]["proposal_digest"]))
    return {"status":"fixture_proposals" if result and inputs.mode=="fixture" else
                     "snapshot_proposals" if result else "no_feasible_candidate",
            "td_version":TD_VERSION, "authority":"advisory_only_never_live_execution",
            "ranked":result[:top],"projection_count":projection_count,"excluded":excluded,
            "requires_fresh_local_revalidation":True}


def _read(path):
    with path.open("rb") as file:
        raw=file.read(MAX_EXPORT_BYTES+1)
    require(len(raw)<=MAX_EXPORT_BYTES,"oversized adapter input")
    return raw.decode("utf-8-sig")


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--td-result", type=Path, required=True)
    p.add_argument("--evidence",type=Path)
    p.add_argument("--mapping",type=Path)
    p.add_argument("--top",type=int,default=5)
    a=p.parse_args(argv)
    try:
        report=adapt(_read(a.td_result),_read(a.evidence) if a.evidence else None,
                     _read(a.mapping) if a.mapping else None,top=a.top)
        print(json.dumps(report,ensure_ascii=True,allow_nan=False,indent=2))
    except (OSError,ValueError,TypeError) as exc:
        print(json.dumps({"status":"rejected","reason":str(exc)},ensure_ascii=True))
        return 2
    return 0


if __name__=="__main__":
    raise SystemExit(main())
