"""Read-only local ED journal/market/cargo/status adaptation.

No input automation. Fail closed on ambiguous journal records, snapshot races,
rotations with incomplete lines, duplicate trades, stale or mismatched state.
"""
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
from typing import Optional
from trade_validation_lab import Fill, Plan, Quote, Rejected, Replay, State

MAX_LINE = 1024 * 1024
MAX_SNAPSHOT = 8 * 1024 * 1024


def timestamp(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("timezone missing")
        return int(dt.timestamp())
    except (AttributeError, TypeError, ValueError) as exc:
        raise Rejected("invalid journal timestamp") from exc


def integer(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Rejected(f"invalid {label}")
    if value < 0 or int(value) != value:
        raise Rejected(f"invalid {label}")
    return int(value)


def item_name(value):
    if not isinstance(value, str) or not value:
        raise Rejected("invalid commodity symbol")
    result = value.casefold()
    if result.startswith("$") and result.endswith("_name;"):
        result = result[1:-6]
    return result


@dataclass(frozen=True)
class Cursor:
    file: str
    offset: int = 0
    sequence: int = 0
    anchor: str = ""


@dataclass(frozen=True)
class Record:
    file: str
    offset: int
    sequence: int
    data: dict

    @property
    def identity(self):
        return f"{self.file}:{self.offset}:{self.sequence}"

    @property
    def time(self):
        return timestamp(self.data.get("timestamp"))


@dataclass(frozen=True)
class Batch:
    records: tuple
    cursor: Cursor
    pending_line: bool = False
    capped: bool = False


def journal_files(directory):
    files = sorted(Path(directory).glob("Journal.*.log"), key=lambda p: p.name)
    if not files:
        raise Rejected("no journal files")
    return files


def initial_cursor(directory, *, latest_only=True):
    paths = journal_files(directory)
    return Cursor((paths[-1] if latest_only else paths[0]).name)


def anchor(file, offset):
    file.seek(max(0, offset - 512))
    return hashlib.sha256(file.read(min(offset, 512))).hexdigest()


def read_events(directory, cursor, *, max_records=5000):
    """Resume from the exact complete-line byte offset; no scanning ambiguity."""
    if max_records <= 0 or cursor.offset < 0 or cursor.sequence < 0:
        raise Rejected("invalid journal cursor/limit")
    paths = journal_files(directory)
    matches = [i for i, path in enumerate(paths) if path.name == cursor.file]
    if len(matches) != 1:
        raise Rejected("cursor journal disappeared")
    records = []
    current = cursor
    index = matches[0]
    for i, path in enumerate(paths[index:], start=index):
        if i != index:
            current = Cursor(path.name, 0, current.sequence)
        with path.open("rb") as file:
            file.seek(0, 2)
            observed_size = file.tell()
            if current.offset > observed_size:
                raise Rejected("journal truncated")
            if current.offset and anchor(file, current.offset) != current.anchor:
                raise Rejected("journal replaced or rewritten")
            file.seek(current.offset)
            while file.tell() < observed_size:
                if len(records) >= max_records:
                    return Batch(tuple(records), current, capped=True)
                start = file.tell()
                raw = file.readline(min(MAX_LINE+1, observed_size-start))
                if len(raw) > MAX_LINE:
                    raise Rejected("oversized journal line")
                if not raw.endswith(b"\n"):
                    if i < len(paths)-1:
                        raise Rejected("incomplete line in rotated journal")
                    return Batch(tuple(records), current, pending_line=True)
                end = file.tell()
                try:
                    data = json.loads(raw.decode("utf-8-sig"))
                    if not isinstance(data, dict) or not isinstance(data.get("event"), str):
                        raise ValueError("missing event")
                    timestamp(data.get("timestamp"))
                except (UnicodeError, ValueError, TypeError) as exc:
                    raise Rejected(f"invalid complete journal line at {path.name}:{start}") from exc
                records.append(Record(path.name, start, current.sequence+1, data))
                current = Cursor(path.name, end, current.sequence+1, anchor(file, end))
                file.seek(end)
    return Batch(tuple(records), current)


@dataclass
class JournalState:
    market: Optional[int] = None
    docked: bool = False
    capacity: Optional[int] = None
    ship_id: Optional[int] = None
    sequence: int = 0
    market_open_time: Optional[int] = None


def update_context(context, records):
    """Replay trusted chronological complete events to obtain exact market/ship."""
    for record in records:
        if record.sequence != context.sequence+1:
            raise Rejected("journal context discontinuity")
        d = record.data
        event = d["event"]
        if event == "LoadGame":
            context.market = None
            context.docked = False
            context.capacity = None
            context.market_open_time = None
            context.ship_id = d.get("ShipID")
        elif event == "Loadout":
            context.ship_id = d.get("ShipID")
            context.capacity = integer(d.get("CargoCapacity"), "capacity")
        elif event == "Location":
            context.docked = d.get("Docked") is True and not d.get("OnFoot", False)
            context.market = integer(d["MarketID"], "market") if context.docked and "MarketID" in d else None
            context.market_open_time = None
        elif event == "Docked":
            context.docked = not d.get("Taxi", False) and not d.get("Multicrew", False)
            context.market = integer(d.get("MarketID"), "market") if context.docked else None
            context.market_open_time = None
        elif event in ("Undocked", "FSDJump", "SupercruiseEntry", "Died", "Shutdown"):
            context.docked = False
            context.market = None
            context.market_open_time = None
        elif event == "Market":
            if context.docked and d.get("MarketID") == context.market:
                context.market_open_time = record.time
            else:
                context.market_open_time = None
        elif event in ("ShipyardSwap", "ShipyardBuy", "ShipyardNew"):
            context.capacity = None
        context.sequence = record.sequence
    return context


def read_json(path):
    try:
        with Path(path).open("rb") as file:
            data = file.read(MAX_SNAPSHOT+1)
        if len(data) > MAX_SNAPSHOT:
            raise Rejected("snapshot too large")
        decoded = json.loads(data.decode("utf-8-sig"))
        if not isinstance(decoded, dict):
            raise Rejected("invalid snapshot")
        return decoded
    except (OSError, UnicodeError, ValueError) as exc:
        raise Rejected(f"snapshot unavailable/incomplete: {Path(path).name}") from exc


def quote_from_market(data, context, item, now, max_age=15):
    if data.get("event") != "Market":
        raise Rejected("not market snapshot")
    market = integer(data.get("MarketID"), "market")
    t = timestamp(data.get("timestamp"))
    if (not context.docked or context.market != market or
            context.market_open_time != t or not 0 <= now-t <= max_age):
        raise Rejected("market snapshot not confirmed by fresh Market journal event")
    symbol = item_name(item)
    matches = [good for good in data.get("Items", []) if item_name(good.get("Name")) == symbol]
    if len(matches) != 1:
        raise Rejected("commodity missing or duplicated")
    good = matches[0]
    return Quote(market, symbol, t, integer(good.get("BuyPrice"), "buy price"),
                 integer(good.get("SellPrice"), "sell price"),
                 integer(good.get("Stock"), "stock"),
                 integer(good.get("Demand"), "demand"))


def state_from_snapshots(status, cargo, context, now, max_age=15, *, min_cargo_time=None, journal_confirmed_post_lag=0):
    if status.get("event") != "Status" or cargo.get("event") != "Cargo" or cargo.get("Vessel") != "Ship":
        raise Rejected("wrong snapshot or carrier/foot cargo")
    t = timestamp(status.get("timestamp"))
    ct = timestamp(cargo.get("timestamp"))
    # Actual MarketBuy and MarketSell fixtures produced Status at fill time
    # and Cargo.json two seconds later, with exact count/balance deltas.
    # This opt-in applies ONLY after a unique matching journal fill; callers
    # must subsequently reconcile exact quantity, credits and inventory.
    if (type(journal_confirmed_post_lag) is not int or not 0 <= journal_confirmed_post_lag <= 2
            or (journal_confirmed_post_lag and min_cargo_time is None)):
        raise Rejected("invalid post-trade timestamp policy")
    valid_lag = (min_cargo_time is not None and journal_confirmed_post_lag > 0
                 and min_cargo_time <= t and min_cargo_time <= ct <= now
                 and 0 < ct-t <= journal_confirmed_post_lag)
    if (not 0 <= now-t <= max_age or (ct > t and not valid_lag)
            or (min_cargo_time is not None and ct < min_cargo_time)):
        raise Rejected("stale or reordered status/cargo snapshots")
    # Cargo.json changes only on cargo updates. Its age alone is not evidence
    # of staleness when inventory count matches a fresh Status snapshot.
    flags = integer(status.get("Flags"), "flags")
    if not context.docked or not flags & 1 or context.market is None or context.capacity is None:
        raise Rejected("ship not confirmed docked or capacity unknown")
    inventory = {}
    for entry in cargo.get("Inventory", []):
        name = item_name(entry.get("Name"))
        # Reject stolen or mission cargo rather than silently treating it as saleable.
        if entry.get("MissionID") or entry.get("Stolen", 0):
            raise Rejected("protected/mission/stolen cargo")
        inventory[name] = inventory.get(name, 0) + integer(entry.get("Count"), "cargo count")
    count = sum(inventory.values())
    if count != integer(cargo.get("Count"), "cargo count") or count != integer(status.get("Cargo"), "status cargo"):
        raise Rejected("cargo count disagreement")
    if count > context.capacity:
        raise Rejected("cargo exceeds ship capacity")
    return State(t, context.market, True, context.capacity,
                 integer(status.get("Balance"), "balance"), inventory)


def paired_fill(records, plan):
    """Correlate exactly one MarketBuy/Sell and same-second NPC wage.

    Multiple transactions in the unconsumed interval, or any unrelated positive
    wage, are ambiguous. Caller must preserve its pre-action cursor and never
    resubmit solely because reconciliation was incomplete.
    """
    trades = [r for r in records if r.data["event"] in ("MarketBuy", "MarketSell")]
    if len(trades) != 1:
        raise Rejected("expected exactly one market transaction")
    rec = trades[0]
    d = rec.data
    side = "buy" if d["event"] == "MarketBuy" else "sell"
    wages = 0
    for other in records:
        if other.data["event"] != "NpcCrewPaidWage":
            continue
        amount = integer(other.data.get("Amount"), "crew wages")
        if not amount:
            continue
        if side != "sell" or other.time != rec.time or abs(other.sequence-rec.sequence)>4:
            raise Rejected("unrelated or ambiguous crew wages")
        wages += amount
    if (integer(d.get("MarketID"), "market"), item_name(d.get("Type")), side) != (
            plan.market, plan.item, plan.side):
        raise Rejected("market journal event differs from pending order")
    return Fill(rec.identity, rec.time, side, plan.market, plan.item,
                integer(d.get("Count"), "fill count"),
                integer(d.get("BuyPrice" if side == "buy" else "SellPrice"), "fill price"),
                integer(d.get("TotalCost" if side == "buy" else "TotalSale"), "fill total"),
                wages)


@dataclass(frozen=True)
class Diagnostic:
    status: str
    detail: str
    quantity: int = 0
    event_id: Optional[str] = None


def reconcile_after(plan: Plan, records, status, cargo, context, now, replay: Replay):
    """One bounded verification pass. Never initiates or retries transactions."""
    try:
        fill = paired_fill(records, plan)
        after = state_from_snapshots(status, cargo, context, now, min_cargo_time=fill.time, journal_confirmed_post_lag=2)
        if after.time < fill.time:
            raise Rejected("wait for Status at or after fill timestamp")
        count = replay.reconcile(plan, fill, after)
        return Diagnostic("reconciled", "journal, cargo and balance agree", count, fill.event_id)
    except Rejected as exc:
        return Diagnostic("unconfirmed", str(exc))
