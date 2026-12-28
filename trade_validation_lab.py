"""Offline-only validation of recorded Elite Dangerous commodity transactions.

Never sends game input or performs network/file access. A plan is not a fill;
only a matching journal transaction reconciled to a newer cargo/account snapshot
can change the replay ledger.
"""
from dataclasses import dataclass, field
from typing import Literal
from itertools import islice

Side = Literal["buy", "sell"]


class Rejected(ValueError):
    pass


@dataclass(frozen=True)
class Quote:
    market: int
    item: str
    time: int
    buy: int = 0
    sell: int = 0
    stock: int = 0
    demand: int = 0
    source: str = "local"


@dataclass(frozen=True)
class State:
    time: int
    market: int
    docked: bool
    capacity: int
    credits: int
    cargo: dict[str, int]


@dataclass(frozen=True)
class Plan:
    side: Side
    market: int
    item: str
    quantity: int
    limit: int
    before: State
    demand_warning: bool


@dataclass(frozen=True)
class Fill:
    event_id: str
    time: int
    side: Side
    market: int
    item: str
    quantity: int
    price: int
    total: int
    wages: int = 0


def validate_state(state):
    if (state.capacity < 0 or state.credits < 0 or
            any(qty < 0 for qty in state.cargo.values()) or
            sum(state.cargo.values()) > state.capacity):
        raise Rejected("invalid cargo/account snapshot")


def plan_trade(state, quote, side, requested, limit, now, *,
               max_age=15, reserve=0):
    """Use a fresh local market snapshot, not remote demand as authority."""
    validate_state(state)
    if side not in ("buy", "sell") or requested <= 0 or limit <= 0 or reserve < 0:
        raise Rejected("invalid order")
    if not state.docked or state.market != quote.market:
        raise Rejected("wrong market or ship not docked")
    if quote.source != "local" or not 0 <= now - quote.time <= max_age:
        raise Rejected("stale or non-local market quote")
    if not 0 <= now - state.time <= max_age:
        raise Rejected("stale cargo/account snapshot")
    if side == "buy":
        if not 0 < quote.buy <= limit:
            raise Rejected("buy price outside limit")
        qty = min(requested, quote.stock, state.capacity - sum(state.cargo.values()),
                  max(0, state.credits - reserve) // limit)
    else:
        if not quote.sell >= limit:
            raise Rejected("sell price outside limit")
        # A low demand number is not a quantity cap. A positive local quote
        # can permit a sale over displayed demand; the event decides the fill.
        qty = min(requested, state.cargo.get(quote.item, 0))
    if qty <= 0:
        raise Rejected("nothing safely available to trade")
    return Plan(side, quote.market, quote.item, qty, limit, state,
                side == "sell" and quote.demand < qty)


@dataclass
class Replay:
    seen: set[str] = field(default_factory=set)

    def reconcile(self, plan, fill, after):
        """Return verified simulated fill count or stop; never retry implicitly."""
        validate_state(after)
        if not fill.event_id or fill.event_id in self.seen:
            raise Rejected("duplicate/missing event identity")
        if (fill.market, fill.item, fill.side) != (plan.market, plan.item, plan.side):
            raise Rejected("wrong transaction")
        if not plan.before.time < fill.time <= after.time:
            raise Rejected("stale/unordered transaction")
        if not after.docked or after.market != plan.market:
            raise Rejected("market changed")
        if not 0 < fill.quantity <= plan.quantity or fill.price <= 0:
            raise Rejected("invalid confirmed quantity/price")
        if fill.total != fill.quantity * fill.price or not 0 <= fill.wages <= fill.total:
            raise Rejected("invalid transaction totals")
        if (plan.side == "buy" and (fill.price > plan.limit or fill.wages)) or (
                plan.side == "sell" and fill.price < plan.limit):
            raise Rejected("unexpected price or wages")
        before = plan.before
        cargo = dict(before.cargo)
        sign = 1 if plan.side == "buy" else -1
        cargo[plan.item] = cargo.get(plan.item, 0) + sign * fill.quantity
        normalized = lambda data: {key: qty for key, qty in data.items() if qty}
        if normalized(after.cargo) != normalized(cargo):
            raise Rejected("cargo delta not reconciled")
        credits = before.credits - sign * fill.total - fill.wages
        if after.credits != credits:
            raise Rejected("credit delta not reconciled")
        self.seen.add(fill.event_id)
        return fill.quantity


def await_recorded_fill(records, *, max_records=20):
    """Bounded offline replay search; no record means stop and inspect status."""
    if max_records <= 0:
        raise Rejected("invalid retry budget")
    for record in islice(records, max_records):
        if record is not None:
            return record
    raise Rejected("fill not observed; do not retry an uncertain order")


def route_fixture(quantity=784, crew_percent=12, expenses=3382):
    """Historical Hennepin/Havilland replay, not live trading or a profit promise."""
    if not 0 < quantity <= 784 or not 0 <= crew_percent <= 100 or expenses < 0:
        raise Rejected("invalid fixture parameters")
    starting = 184940864
    balance = starting
    gross = wages = 0
    replay = Replay()
    for seq, (buy_market, sell_market, item, buy, sell, demand) in enumerate((
        (1, 2, "waterpurifiers", 212, 811, 1),
        (2, 1, "silver", 4194, 47646, 742),
    )):
        t = 10 + seq * 10
        before = State(t, buy_market, True, 784, balance, {})
        order = plan_trade(before, Quote(buy_market, item, t, buy=buy, stock=quantity),
                           "buy", 784, buy, t)
        bought = order.quantity
        total = bought * buy
        balance -= total
        replay.reconcile(order, Fill(f"buy{seq}", t+1, "buy", buy_market, item,
                                      bought, buy, total),
                         State(t+2, buy_market, True, 784, balance, {item: bought}))
        before = State(t+3, sell_market, True, 784, balance, {item: bought})
        order = plan_trade(before, Quote(sell_market, item, t+3, sell=sell, demand=demand),
                           "sell", bought, sell, t+3)
        profit = bought * (sell - buy)
        wage = profit * crew_percent // 100
        gross += profit
        wages += wage
        total = bought * sell
        balance += total - wage
        replay.reconcile(order, Fill(f"sell{seq}", t+4, "sell", sell_market, item,
                                      bought, sell, total, wage),
                         State(t+5, sell_market, True, 784, balance, {}))
    balance -= expenses
    return {"status": "simulated", "quantity_per_leg": quantity, "gross": gross,
            "crew_wages": wages, "expenses": expenses, "net": balance - starting,
            "ending_balance": balance}
