"""Offline Type-9 multi-commodity receipt/circle ledger.

No game input, live market request, external trade or account action. A basket
is not permission to submit; use the existing one-shot verifier for EACH line.
Historical fixture costs and quotes are never represented as fresh prices.
"""
from dataclasses import dataclass
import math
from trade_validation_lab import Quote, Rejected, State, validate_state
from trade_snapshot_adapter import Record, integer, item_name


def require(condition,reason):
    if not condition:raise Rejected(reason)


@dataclass(frozen=True)
class MarketRef:
    market:int
    station:str
    system:str


@dataclass(frozen=True)
class Line:
    commodity:str
    quantity:int
    buy_limit:int
    sell_floor:int


@dataclass(frozen=True)
class Basket:
    source:MarketRef
    destination:MarketRef
    lines:tuple[Line,...]
    budget:int
    credit_reserve:int


@dataclass(frozen=True)
class Plan:
    basket:Basket
    before:State
    unit_prices:tuple[tuple[str,int],...]
    quote_time:int
    planned_cost:int


@dataclass(frozen=True)
class Lot:
    commodity:str
    quantity:int
    unit_cost:int
    total_cost:int
    source:MarketRef
    event_id:str
    time:int


@dataclass(frozen=True)
class Bought:
    plan:Plan
    lots:tuple[Lot,...]
    after:State

    @property
    def cost(self):return sum(l.total_cost for l in self.lots)


@dataclass(frozen=True)
class SalePlan:
    bought:Bought
    before:State
    unit_prices:tuple[tuple[str,int],...]
    quote_time:int


@dataclass(frozen=True)
class SaleReceipt:
    destination:MarketRef
    commodity:str
    quantity:int
    unit_price:int
    total:int
    wages:int
    event_id:str
    time:int


@dataclass(frozen=True)
class Sold:
    plan:SalePlan
    receipts:tuple[SaleReceipt,...]
    after:State

    @property
    def revenue(self):return sum(r.total for r in self.receipts)
    @property
    def crew_wages(self):return sum(r.wages for r in self.receipts)
    @property
    def trading_profit(self):return self.revenue-self.plan.bought.cost-self.crew_wages


def exact_inventory(cargo):
    return {k:v for k,v in cargo.items() if v}


def market_check(ref):
    require(type(ref.market) is int and ref.market>0 and
            all(type(x) is str and x and x==x.strip() for x in (ref.station,ref.system)),
            "exact market identity required")


def validate_basket(basket):
    market_check(basket.source);market_check(basket.destination)
    require(basket.source.market!=basket.destination.market,"same source/destination market")
    require(basket.source.system==basket.destination.system,
            "only explicitly same-system basket experiment supported")
    require(type(basket.budget) is int and basket.budget>0 and
            type(basket.credit_reserve) is int and basket.credit_reserve>=0,
            "invalid budget/reserve")
    require(1<=len(basket.lines)<=8 and len({l.commodity for l in basket.lines})==len(basket.lines),
            "duplicate/unknown number of basket lines")
    for line in basket.lines:
        require(line.commodity in ("gold","silver") and
                all(type(x) is int and x>0 for x in (line.quantity,line.buy_limit,line.sell_floor)),
                "unsupported commodity/amount/price in calibrated basket")


def quotes_for(ref,quotes,items,now,max_age):
    require(type(max_age) is int and 1<=max_age<=60,"invalid quote age bound")
    require(len(quotes)==len(items) and len({q.item for q in quotes})==len(items)
            and {q.item for q in quotes}==set(items),"missing/duplicate quote")
    require(len({q.time for q in quotes})==1 and all(q.source=="local"
            and q.market==ref.market and 0<=now-q.time<=max_age for q in quotes),
            "mixed market/time or stale/non-local quote")
    return {q.item:q for q in quotes}


def plan_buys(basket,before,quotes,now,*,max_age=15):
    validate_basket(basket);validate_state(before)
    require(before.market==basket.source.market and before.docked and before.capacity==784
            and 0<=now-before.time<=max_age,"fresh exact Type-9 source dock not confirmed")
    # This validated example starts empty; avoid mixing pre-existing lots
    # or unverified acquisition cost into the recorded circle.
    require(not exact_inventory(before.cargo),"existing cargo must be reconciled separately")
    require(sum(l.quantity for l in basket.lines)<=before.capacity,"basket exceeds capacity")
    q=quotes_for(basket.source,quotes,[l.commodity for l in basket.lines],now,max_age)
    worst=sum(l.quantity*l.buy_limit for l in basket.lines)
    require(worst<=basket.budget and before.credits-worst>=basket.credit_reserve,
            "worst-case basket cost breaches budget/reserve")
    cost=0;prices=[]
    for l in basket.lines:
        quote=q[l.commodity]
        require(0<quote.buy<=l.buy_limit and quote.stock>=l.quantity,
                "exact source stock/price cannot fill basket")
        cost+=l.quantity*quote.buy;prices.append((l.commodity,quote.buy))
    return Plan(basket,before,tuple(prices),next(iter(q.values())).time,cost)


def records_checked(records,expected,side):
    """Complete bounded interval; one exact event per line; no hidden market
    actions or session transitions. Nontrade telemetry can be retained."""
    require(1<=len(records)<=1000,"journal interval outside bound")
    ids=set();prev=None
    for r in records:
        require(isinstance(r,Record) and r.identity not in ids,"duplicate event")
        if prev is not None:
            require(r.file==prev.file and r.sequence==prev.sequence+1 and r.offset>prev.offset
                    and r.time>=prev.time,"journal discontinuity or rotation")
        prev=r;ids.add(r.identity)
    require(not any(r.data["event"] in ("Undocked","Docked","FSDJump","LoadGame","Shutdown",
               "Location","Died","ShipyardSwap","ShipyardBuy","ShipyardNew") for r in records),
            "session/station changed in trade interval")
    trades=[r for r in records if r.data["event"] in ("MarketBuy","MarketSell")]
    require(len(trades)==len(expected) and all(r.data["event"]==side for r in trades),
            "unexpected number or side of market transactions")
    require([item_name(r.data.get("Type")) for r in trades]==list(expected),
            "wrong item/order or repeated line in receipt interval")
    return trades


def reconcile_buys(plan,records,after):
    """Historical aggregate verification when complete interval is known.
    Production still reconciles each line before authorizing the next."""
    validate_state(after)
    b=plan.basket
    trades=records_checked(records,[l.commodity for l in b.lines],"MarketBuy")
    require(not any(r.data["event"]=="NpcCrewPaidWage" and integer(r.data.get("Amount"),"wage")>0
                    for r in records),"unrelated wage in purchase interval")
    prices=dict(plan.unit_prices)
    lots=[]
    for line,r in zip(b.lines,trades):
        d=r.data
        require(d.get("MarketID")==b.source.market and plan.before.time<r.time<=after.time,
                "buy from wrong source or stale event")
        qty=integer(d.get("Count"),"buy quantity")
        unit=integer(d.get("BuyPrice"),"buy price")
        total=integer(d.get("TotalCost"),"buy total")
        require(qty==line.quantity and unit==prices[line.commodity] and total==qty*unit,
                "partial/wrong quantity, price or total; do not retry")
        lots.append(Lot(line.commodity,qty,unit,total,b.source,r.identity,r.time))
    cost=sum(l.total_cost for l in lots)
    wanted={l.commodity:l.quantity for l in lots}
    require(after.market==b.source.market and after.docked and after.capacity==plan.before.capacity
            and exact_inventory(after.cargo)==wanted and after.credits==plan.before.credits-cost
            and cost<=b.budget and after.credits>=b.credit_reserve,
            "aggregate buy cargo/balance mismatch")
    return Bought(plan,tuple(lots),after)


def plan_sales(bought,before,quotes,now,*,max_age=15):
    b=bought.plan.basket;validate_state(before)
    require(before.market==b.destination.market and before.docked and before.capacity==784
            and 0<=now-before.time<=max_age,"fresh exact destination dock not confirmed")
    require(exact_inventory(before.cargo)=={l.commodity:l.quantity for l in bought.lots},
            "mixed cargo changed or wrong lot")
    q=quotes_for(b.destination,quotes,[l.commodity for l in bought.lots],now,max_age)
    floors={l.commodity:l.sell_floor for l in b.lines}
    prices=[]
    for l in bought.lots:
        quote=q[l.commodity]
        # Game demand can be less than cargo; require exact actual receipt,
        # not a false artificial demand cap or inferred sale.
        require(quote.sell>=floors[l.commodity] and quote.sell>0,
                "destination sell quote below required floor")
        prices.append((l.commodity,quote.sell))
    return SalePlan(bought,before,tuple(prices),next(iter(q.values())).time)


def project_sales(plan):
    gross=sum(l.quantity*dict(plan.unit_prices)[l.commodity] for l in plan.bought.lots)
    return {"status":"projected_not_confirmed","gross_sale":gross,
            "source_cost":plan.bought.cost,"gross_margin_before_wages_expenses":gross-plan.bought.cost}


def reconcile_sales(plan,records,after):
    validate_state(after)
    b=plan.bought.plan.basket
    trades=records_checked(records,[l.commodity for l in plan.bought.lots],"MarketSell")
    prices=dict(plan.unit_prices)
    wages={r.identity:0 for r in trades}
    for r in records:
        if r.data["event"]!="NpcCrewPaidWage":continue
        amount=integer(r.data.get("Amount"),"wage")
        if not amount:continue
        candidates=[t for t in trades if t.time==r.time and abs(t.sequence-r.sequence)<=4]
        require(len(candidates)==1,"unrelated or ambiguous NPC wage")
        wages[candidates[0].identity]+=amount
    receipts=[]
    buy_ids={l.event_id for l in plan.bought.lots}
    for lot,r in zip(plan.bought.lots,trades):
        d=r.data
        require(r.identity not in buy_ids and d.get("MarketID")==b.destination.market
                and plan.before.time<r.time<=after.time,"wrong destination or stale/duplicate event")
        qty=integer(d.get("Count"),"sell quantity")
        unit=integer(d.get("SellPrice"),"sell price")
        total=integer(d.get("TotalSale"),"sell total")
        average=integer(d.get("AvgPricePaid"),"average acquisition cost")
        require(qty==lot.quantity and unit==prices[lot.commodity] and total==qty*unit
                and average==lot.unit_cost and 0<=wages[r.identity]<=total,
                "partial/wrong sale, price or acquisition cost; stop")
        receipts.append(SaleReceipt(b.destination,lot.commodity,qty,unit,total,
                                    wages[r.identity],r.identity,r.time))
    revenue=sum(r.total for r in receipts);crew=sum(r.wages for r in receipts)
    require(after.market==b.destination.market and after.docked and after.capacity==784
            and not exact_inventory(after.cargo) and after.credits==plan.before.credits+revenue-crew,
            "aggregate sale cargo/balance mismatch")
    return Sold(plan,tuple(receipts),after)


# Expense journal types explicitly supported. Unknown financial records are
# not silently inferred; final balance must reconcile after return.
EXPENSE_FIELDS={"RefuelAll":"Cost","RefuelPartial":"Cost","RepairAll":"Cost",
                "Repair":"Cost","RestockVehicle":"Cost","Restock":"Cost"}


def reconcile_circle(sold,return_records,final_state):
    """Full circle only if verified return Docked at exact source and actual
    account equals starting credits plus margin minus explicitly logged costs.
    """
    validate_state(final_state)
    b=sold.plan.bought.plan.basket
    require(1<=len(return_records)<=1000,"return interval outside bound")
    previous=None;expense=0;dock=None
    for r in return_records:
        if previous is not None:
            require(r.file==previous.file and r.sequence==previous.sequence+1
                    and r.offset>previous.offset and r.time>=previous.time,
                    "return interval discontinuity")
        previous=r
        event=r.data["event"]
        require(event not in ("MarketBuy","MarketSell","LoadGame","Died","ShipyardSwap","ShipyardBuy"),
                "unplanned market/session event on return")
        if event in EXPENSE_FIELDS:
            expense+=integer(r.data.get(EXPENSE_FIELDS[event]),"return expense")
        if event=="Docked":dock=r
    require(dock is not None and (dock.data.get("MarketID"),dock.data.get("StationName"),dock.data.get("StarSystem"))==
            (b.source.market,b.source.station,b.source.system)
            and sold.after.time<=dock.time<=final_state.time
            and final_state.docked and final_state.market==b.source.market
            and final_state.capacity==784 and not exact_inventory(final_state.cargo),
            "exact source return not confirmed")
    # Source-to-destination travel costs are whatever the verified before-sale
    # balance difference shows; do not label them fully itemized.
    outbound_cost=sold.plan.bought.after.credits-sold.plan.before.credits
    require(outbound_cost>=0,"unexpected outbound credits require reconciliation")
    require(final_state.credits==sold.after.credits-expense,"return account delta mismatch")
    net=sold.trading_profit-outbound_cost-expense
    require(final_state.credits==sold.plan.bought.plan.before.credits+net,"circle account delta mismatch")
    return {"status":"confirmed_circle","cost":sold.plan.bought.cost,"revenue":sold.revenue,
            "crew_wages":sold.crew_wages,"outbound_account_delta":outbound_cost,
            "return_logged_expenses":expense,"net_profit":net}
