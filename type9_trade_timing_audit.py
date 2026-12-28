"""Read-only timing extraction from verified Type-9 game trading receipts.

Intervals are wall-clock journal timestamps, not measured UI render/input or
OCR latency. Never use as authorization to submit a transaction.
"""
from dataclasses import dataclass,asdict
from statistics import median
from type9_mixed_fill_planner import HAV,WITT,require
from trade_snapshot_adapter import initial_cursor,read_events,integer
from trade_validation_lab import Rejected
from type9_round_trip_audit import audit

@dataclass(frozen=True)
class Timing:
    market:int
    side:str
    item:str
    receipt_identity:str
    quote_age:int
    cargo_ack_seconds:int|None
    prior_trade_seconds:int|None
    prior_ack_to_trade_seconds:int|None
    first_market_to_trade_seconds:int


def timings(records,start_identity,baseline):
    rs=tuple(records); report=audit(rs,start_identity,baseline)
    actual={x.identity for r in report.completed for x in r.receipts if x.action in ('buy','sell')}
    actual.update(x.identity for x in report.pending_receipts if x.action in ('buy','sell'))
    results=[]; market=None; opened=latest=None; previous=None; ack=None; current=None
    for r in rs:
        d=r.data;e=d['event']
        if e in ('Docked','Location','Undocked'):
            market=None;opened=latest=previous=ack=current=None
        elif e=='Market':
            ref={HAV.market:HAV,WITT.market:WITT}.get(d.get('MarketID'))
            if ref is None:continue
            require((d.get('StationName'),d.get('StarSystem'))==(ref.station,ref.system),'wrong Market identity')
            if market!=ref.market:market=ref.market;opened=r.time;previous=ack=None
            latest=r.time
        elif r.identity in actual:
            require(market==d.get('MarketID') and latest is not None and r.time>=latest,'verified trade missing matching market-open timestamp')
            current=Timing(market,'buy' if e=='MarketBuy' else 'sell',d.get('Type'),r.identity,
                r.time-latest,None,r.time-previous if previous is not None else None,
                r.time-ack if ack is not None else None,r.time-opened)
            results.append(current);previous=r.time;ack=None
        elif e=='Cargo' and current is not None and ack is None:
            ack=r.time
            require(0<=ack-previous<=5,'receipt Cargo acknowledgement not bounded')
            current=Timing(**{**asdict(current),'cargo_ack_seconds':ack-previous});results[-1]=current
    require(len(results)==len(actual),'incomplete timing receipt audit')
    return tuple(results)


def metrics(rows,quote_limit=60):
    require(type(quote_limit) is int and 1<=quote_limit<=120,'invalid quote limit')
    first=[r.first_market_to_trade_seconds for r in rows if r.prior_trade_seconds is None]
    between=[r.prior_trade_seconds for r in rows if r.prior_trade_seconds is not None]
    ack=[r.cargo_ack_seconds for r in rows if r.cargo_ack_seconds is not None]
    post_ack=[r.prior_ack_to_trade_seconds for r in rows if r.prior_ack_to_trade_seconds is not None]
    def sm(xs):return {'n':len(xs),'median_s':median(xs),'min_s':min(xs),'max_s':max(xs)} if xs else {'n':0}
    return {'receipt_count':len(rows),'first_market_open_to_trade':sm(first),'inter_trade':sm(between),
            'cargo_ack':sm(ack),'previous_cargo_ack_to_next_trade':sm(post_ack),
            'stale_quote_at_commit_count':sum(r.quote_age>quote_limit for r in rows),
            'quote_limit_seconds':quote_limit}
