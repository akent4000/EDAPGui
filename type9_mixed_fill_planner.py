"""Read-only Type-9 mixed fill proposal from exact local market snapshots.

No live game input or external market service. A proposal is not permission
to trade. Source must be current local Market.json plus matching journal
Market event; destination is a separately retained local market observation
with explicit planning TTL and must be revalidated before selling.
"""
from dataclasses import dataclass,asdict
from pathlib import Path
import hashlib,json,math,re,time
from trade_validation_lab import Rejected,State,validate_state
from trade_snapshot_adapter import Record,timestamp,item_name,integer
from type9_mixed_trade_lab import MarketRef,Basket,Line


HAV=MarketRef(4262249475,"Havilland's Inheritance","Pegasi Sector ID-G a12-3")
WITT=MarketRef(4316768771,"Witt Town",HAV.system)
ALLOWED=("gold","silver","gallite")


def require(ok,reason):
    if not ok:raise Rejected(reason)


@dataclass(frozen=True)
class MarketRow:
    item:str
    localized:str
    buy:int
    sell:int
    stock:int
    demand:int


@dataclass(frozen=True)
class Snapshot:
    market:MarketRef
    observed_at:int
    journal_identity:str
    sha256:str
    rows:tuple[MarketRow,...]


@dataclass(frozen=True)
class Candidate:
    item:str
    localized:str
    buy:int
    sell:int
    cap:int
    source_stock:int
    dest_demand:int

    @property
    def margin(self):return self.sell-self.buy


@dataclass(frozen=True)
class Allocation:
    item:str
    localized:str
    amount:int
    source_buy:int
    destination_sell:int
    source_stock:int
    destination_demand:int
    cost:int
    expected_revenue:int
    expected_margin:int


@dataclass(frozen=True)
class Proposal:
    status:str
    algorithm:str
    source:MarketRef
    destination:MarketRef
    source_observed_at:int
    destination_observed_at:int
    source_sha256:str
    destination_sha256:str
    source_journal_event:str
    destination_journal_event:str
    capacity:int
    available_budget:int
    reserve:int
    lines:tuple[Allocation,...]
    total_tons:int
    unfilled_tons:int
    total_cost:int
    projected_revenue:int
    projected_gross_margin:int
    projected_post_buy_balance:int
    note:str

    def basket(self):
        """Pass explicit quantities to the existing per-line verification
        machinery; does not itself authorize any trade."""
        return Basket(self.source,self.destination,
                      tuple(Line(l.item,l.amount,l.source_buy,l.destination_sell) for l in self.lines),
                      self.total_cost,self.reserve)


    def purchase_orders(self):
        """Independent order proposals, not issued orders. Existing runtime
        must validate each against fresh local evidence and a durable token."""
        from trade_task_orchestrator import Order
        prefix=f"mixed-{self.source_observed_at}-{self.source_sha256[:12]}"
        return tuple(Order(prefix+"-"+l.item,self.source.system,self.source.station,
                           self.source.market,"buy",l.item,l.amount,l.source_buy,
                           l.cost,self.reserve) for l in self.lines)


def snapshot_from_bytes(raw,record,expected):
    require(type(raw) is bytes and 0<len(raw)<=8*1024*1024,
            "invalid/oversized Market.json")
    require(isinstance(record,Record) and record.data.get("event")=="Market",
            "matching local Market journal event required")
    try:d=json.loads(raw.decode("utf-8-sig"))
    except (ValueError,UnicodeError) as exc:raise Rejected("malformed Market.json") from exc
    require(type(d) is dict and d.get("event")=="Market","not a local Market snapshot")
    actual=(expected.market,expected.station,expected.system)
    for obj in (d,record.data):
        require((obj.get("MarketID"),obj.get("StationName"),obj.get("StarSystem"))==actual,
                "MarketID/station/system identity mismatch")
    t=timestamp(d.get("timestamp"))
    require(t==record.time,"Market.json timestamp differs from journal")
    require(type(d.get("Items")) is list and len(d["Items"])<=5000,"invalid market rows")
    rows={}
    for item in d["Items"]:
        require(type(item) is dict,"invalid market row")
        name=item_name(item.get("Name"))
        if name not in ALLOWED:continue
        require(name not in rows,"duplicate allowed commodity")
        label=item.get("Name_Localised")
        require(type(label) is str and 0<len(label)<=120,"missing exact local label")
        rows[name]=MarketRow(name,label,integer(item.get("BuyPrice"),"buy price"),
                             integer(item.get("SellPrice"),"sell price"),
                             integer(item.get("Stock"),"stock"),integer(item.get("Demand"),"demand"))
    require(rows,"market has no supported commodity quotes")
    return Snapshot(expected,t,record.identity,hashlib.sha256(raw).hexdigest(),
                    tuple(rows[k] for k in sorted(rows)))


def load_saved_snapshot(market_file,record_file,expected):
    """Read an explicit saved local Market.json and matching record metadata.
    Metadata SHA is checked, not assumed from filename."""
    raw=Path(market_file).read_bytes()
    try:metadata=json.loads(Path(record_file).read_text(encoding="utf-8-sig"))
    except (ValueError,OSError) as exc:raise Rejected("invalid snapshot record metadata") from exc
    require(type(metadata) is dict and set(metadata)=={"file_sha256","record"}
            and metadata["file_sha256"]==hashlib.sha256(raw).hexdigest(),"saved Market checksum mismatch")
    record=Record(**metadata["record"])
    return snapshot_from_bytes(raw,record,expected)


def optimize(candidates,capacity,budget):
    """Exact integer unit fill: all commodities weigh one ton. Greedy is
    optimal if its highest-margin fill is affordable. If budget binds,
    enumerate at most two bounded quantities and fill the last good with
    its largest affordable quantity. At most three supported commodities.
    """
    require(type(capacity) is int and 0<=capacity<=784 and type(budget) is int and budget>=0,
            "invalid capacity/budget")
    require(0<len(candidates)<=3 and len({c.item for c in candidates})==len(candidates)
            and all(type(c.buy) is int and c.buy>0 and type(c.cap) is int and c.cap>0
                    and c.margin>0 for c in candidates),"invalid candidate set")
    ordered=sorted(candidates,key=lambda c:(-c.margin,c.buy,c.item))
    limits=[min(c.cap,capacity) for c in ordered]
    greedy=[];free=capacity
    for limit in limits:
        q=min(limit,free);greedy.append(q);free-=q
    cost=sum(q*c.buy for q,c in zip(greedy,ordered))
    if cost<=budget:
        return "margin_greedy_optimal_affordable",tuple(zip(ordered,greedy))
    # Exactly scan the two first quantities when present. For fixed first
    # quantities and positive margin, fill the last commodity maximally.
    best_key=(-1,0,0,())
    best=None
    def evaluate(qs,cost,profit,used):
        nonlocal best_key,best
        key=(profit,used,-cost,tuple(qs))
        if key>best_key:
            best_key=key;best=tuple(qs)
    if len(ordered)==1:
        q=min(limits[0],capacity,budget//ordered[0].buy)
        return "budget_bound_exact",((ordered[0],q),)
    a=ordered[0]
    for qa in range(min(limits[0],capacity,budget//a.buy)+1):
        ca=qa*a.buy;pa=qa*a.margin
        b=ordered[1]
        qbmax=min(limits[1],capacity-qa,(budget-ca)//b.buy)
        if len(ordered)==2:
            evaluate((qa,qbmax),ca+qbmax*b.buy,pa+qbmax*b.margin,qa+qbmax)
            continue
        c=ordered[2]
        for qb in range(qbmax+1):
            cb=ca+qb*b.buy;used=qa+qb
            qc=min(limits[2],capacity-used,(budget-cb)//c.buy)
            evaluate((qa,qb,qc),cb+qc*c.buy,pa+qb*b.margin+qc*c.margin,used+qc)
    return "budget_bound_exact",tuple(zip(ordered,best))


def propose(source,destination,ship,now,*,reserve,budget,source_max_age=60,
            destination_max_age=1800,min_margin=1):
    """A proposal only. The destination age bound is planning-only, not
    transaction quote freshness. Require fresh destination at actual sale."""
    require(isinstance(source,Snapshot) and isinstance(destination,Snapshot)
            and source.market==HAV and destination.market==WITT,
            "fresh Havilland source and separate Witt destination snapshots required")
    require(type(now) is int and type(source_max_age) is int and 1<=source_max_age<=60
            and type(destination_max_age) is int and 1<=destination_max_age<=3600,
            "invalid explicit freshness bounds")
    require(0<=now-source.observed_at<=source_max_age,"source Market snapshot stale/future")
    require(0<=now-destination.observed_at<=destination_max_age,"destination planning quote stale/future")
    validate_state(ship)
    require(ship.docked and ship.market==HAV.market and ship.capacity==784
            and 0<=now-ship.time<=source_max_age,"fresh exact Type-9 source dock/status not confirmed")
    require(not any(ship.cargo.values()),"separate existing cargo lots must be reconciled first")
    require(type(reserve) is int and reserve>=0 and type(budget) is int and budget>0
            and reserve<=ship.credits and type(min_margin) is int and min_margin>=1,
            "invalid budget/reserve/margin")
    available=min(budget,ship.credits-reserve)
    require(available>0,"no spendable money after reserve")
    a={r.item:r for r in source.rows};b={r.item:r for r in destination.rows}
    candidates=[]
    for item in ALLOWED:
        if item not in a or item not in b:continue
        s,d=a[item],b[item]
        cap=min(s.stock,d.demand,ship.capacity)
        # Destination demand is a conservative planning cap, not a claim that
        # the game engine absolutely refuses greater sales.
        if cap<=0 or s.buy<=0 or d.sell-s.buy<min_margin:continue
        candidates.append(Candidate(item,s.localized,s.buy,d.sell,cap,s.stock,d.demand))
    require(candidates,"no profitable exact local candidate within stock/demand")
    algorithm,quantities=optimize(candidates,ship.capacity,available)
    lines=tuple(Allocation(c.item,c.localized,q,c.buy,c.sell,c.source_stock,c.dest_demand,
                           q*c.buy,q*c.sell,q*c.margin)
                for c,q in quantities if q)
    require(lines,"budget cannot buy any supported profitable candidate")
    tons=sum(l.amount for l in lines);cost=sum(l.cost for l in lines)
    revenue=sum(l.expected_revenue for l in lines)
    require(tons<=ship.capacity and cost<=available and ship.credits-cost>=reserve,
            "internal allocation invariant failed")
    return Proposal("projected_mixed_fill_only",algorithm,source.market,destination.market,
        source.observed_at,destination.observed_at,source.sha256,destination.sha256,
        source.journal_identity,destination.journal_identity,ship.capacity,available,reserve,
        lines,tons,ship.capacity-tons,cost,revenue,revenue-cost,ship.credits-cost,
        "No trade authority. Recheck each source line and fresh destination market before selling; margin excludes fees/wages/expenses.")


def capture_local_snapshot(directory,expected,*,max_records=50000):
    """Explicit read-only copy of current local Market.json matched to a
    unique journal Market event. No polling, game control or network."""
    from trade_snapshot_adapter import initial_cursor,read_events
    p=Path(directory)
    raw=(p/"Market.json").read_bytes()
    try:d=json.loads(raw.decode("utf-8-sig"))
    except (ValueError,UnicodeError) as exc:raise Rejected("malformed local Market.json") from exc
    require((d.get("MarketID"),d.get("StationName"),d.get("StarSystem"))==
            (expected.market,expected.station,expected.system),"current Market.json not requested station")
    batch=read_events(p,initial_cursor(p),max_records=max_records)
    require(not batch.capped and not batch.pending_line,"journal tail incomplete/bounded")
    hits=[r for r in batch.records if r.data.get("event")=="Market" and
          (r.data.get("MarketID"),r.data.get("StationName"),r.data.get("StarSystem"),r.data.get("timestamp"))==
          (expected.market,expected.station,expected.system,d.get("timestamp"))]
    require(len(hits)==1 and (p/"Market.json").read_bytes()==raw,
            "missing/ambiguous Market event or changed snapshot")
    return snapshot_from_bytes(raw,hits[0],expected),raw,hits[0]


def capture_current_source(directory,now,*,max_age=60,max_records=50000):
    """Gather current source + ship using the same read-only bounded journal
    parser. Exact own Type-9 ShipID6 and latest Havilland context required;
    no market-open command or timestamp spoofing."""
    from trade_snapshot_adapter import initial_cursor,read_events,read_json,update_context,JournalState,state_from_snapshots
    p=Path(directory)
    raw=(p/"Market.json").read_bytes()
    try:data=json.loads(raw.decode("utf-8-sig"))
    except (ValueError,UnicodeError) as exc:raise Rejected("malformed source Market.json") from exc
    require((data.get("MarketID"),data.get("StationName"),data.get("StarSystem"))==
            (HAV.market,HAV.station,HAV.system),"current Market.json is not fresh Havilland source")
    batch=read_events(p,initial_cursor(p),max_records=max_records)
    require(not batch.capped and not batch.pending_line,"source journal tail incomplete/bounded")
    context=update_context(JournalState(),batch.records)
    require(context.docked and context.market==HAV.market and context.ship_id==6 and
            context.capacity==784,"exact current own Type-9 source dock not confirmed")
    docks=[r for r in batch.records if r.data.get("event") in ("Docked","Location")]
    markets=[r for r in batch.records if r.data.get("event")=="Market"]
    require(docks and markets and docks[-1].sequence<markets[-1].sequence and
            (docks[-1].data.get("MarketID"),docks[-1].data.get("StationName"),
             docks[-1].data.get("StarSystem"))==(HAV.market,HAV.station,HAV.system),
            "latest exact source arrival/market event missing")
    event=markets[-1]
    require(event.time==context.market_open_time,"source market not currently confirmed")
    source=snapshot_from_bytes(raw,event,HAV)
    status=read_json(p/"Status.json");cargo=read_json(p/"Cargo.json")
    tail=read_events(p,batch.cursor,max_records=1)
    require(not tail.records and not tail.capped and not tail.pending_line and tail.cursor==batch.cursor
            and (p/"Market.json").read_bytes()==raw and cargo==read_json(p/"Cargo.json")
            and status==read_json(p/"Status.json"),"source changed during read")
    ship=state_from_snapshots(status,cargo,context,now,max_age)
    return source,ship


def main():
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-directory",type=Path,required=True)
    parser.add_argument("--destination-market",type=Path,required=True)
    parser.add_argument("--destination-record",type=Path,required=True)
    parser.add_argument("--budget",type=int,required=True)
    parser.add_argument("--reserve",type=int,required=True)
    parser.add_argument("--source-max-age",type=int,default=60)
    parser.add_argument("--destination-max-age",type=int,default=1800)
    args=parser.parse_args()
    try:
        now=int(time.time())
        source,ship=capture_current_source(args.source_directory,now,max_age=args.source_max_age)
        dest=load_saved_snapshot(args.destination_market,args.destination_record,WITT)
        plan=propose(source,dest,ship,now,budget=args.budget,reserve=args.reserve,
                     source_max_age=args.source_max_age,destination_max_age=args.destination_max_age)
        print(json.dumps({**asdict(plan),"purchase_order_proposals":[asdict(x) for x in plan.purchase_orders()]},ensure_ascii=True,indent=2))
        return 0
    except (Rejected,OSError,ValueError,TypeError) as exc:
        print(json.dumps({"status":"rejected_no_trade_proposal","reason":str(exc)},ensure_ascii=True))
        return 2


if __name__=="__main__":raise SystemExit(main())
