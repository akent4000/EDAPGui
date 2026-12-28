"""Offline-only pure controller for an exact Elite Dangerous commodity trade.

No UI automation, networking, polling threads or game writes. Caller provides
read-only evidence. A caller must durably CAS-persist the ISSUED checkpoint
before any external transaction submission; no instruction is emitted on WAIT
or after a process restart. All historical examples are fixtures, not quotes.
"""
from dataclasses import asdict, dataclass, replace
from enum import Enum
import hashlib
import json
import math
import re
from trade_validation_lab import Plan, Rejected, Replay, State, plan_trade
from trade_snapshot_adapter import (Batch, Cursor, JournalState, Record,
    integer, paired_fill, quote_from_market, state_from_snapshots, timestamp,
    update_context)


class Phase(str, Enum):
    PREPARED="prepared"
    ISSUED="issued"
    WAITING="waiting_for_evidence"
    COMMITTED="committed"
    BLOCKED="blocked"


def require(condition,reason):
    if not condition: raise Rejected(reason)


@dataclass(frozen=True)
class Order:
    order_id: str
    system: str
    station: str
    market: int
    side: str
    commodity: str
    amount: int
    price_limit: int
    budget: int
    credit_reserve: int = 0


@dataclass(frozen=True)
class Preview:
    """Independent recognized confirmation dialog; not a guessed target."""
    frame_id: str
    captured_at: float
    market: int
    side: str
    commodity: str
    amount: int
    unit_price: int
    total: int
    confirmation_visible: bool
    exact_labels_verified: bool


@dataclass(frozen=True)
class Evidence:
    market_json: dict
    status_json: dict
    cargo_json: dict
    context: JournalState
    cursor: Cursor
    dock_record: Record
    market_record: Record
    preview: Preview


@dataclass(frozen=True)
class Task:
    order: Order
    phase: Phase
    revision: int
    token: str
    prepared_at: float
    deadline: float
    baseline: Cursor
    context: JournalState
    plan: Plan
    unit_price: int
    max_age: int
    preview_age: float
    max_polls: int
    polls: int = 0
    event_id: str = ""
    actual_quantity: int = 0
    issued_integrity: str = ""
    detail: str = ""


def validate_order(order):
    require(type(order.order_id) is str and 0<len(order.order_id)<=100, "order id required")
    require(all(type(s) is str and 0<len(s)<=120 and s==s.strip() for s in (
        order.system,order.station)), "exact station/system required")
    require(order.side in ("buy","sell"),"invalid side")
    require(type(order.commodity) is str and re.fullmatch(r"[a-z0-9_]{1,60}",order.commodity),
            "canonical commodity required")
    for n,label,minimum in ((order.market,"market",1),(order.amount,"amount",1),
                             (order.price_limit,"price limit",1),(order.budget,"budget",0),
                             (order.credit_reserve,"credit reserve",0)):
        require(type(n) is int and minimum<=n<=10**14,"invalid "+label)
    require(order.side!="buy" or order.budget>=order.amount*order.price_limit,
            "buy budget too small for exact quantity at limit")
    require(order.side!="sell" or order.budget==0,"sell budget must be zero")


def fresh_preview(order,preview,unit_price,now,age):
    require(type(preview.frame_id) is str and preview.frame_id, "missing preview frame id")
    require(type(preview.captured_at) in (float,int) and math.isfinite(preview.captured_at)
            and 0<=now-preview.captured_at<=age,"stale confirmation preview")
    require(preview.confirmation_visible is True and preview.exact_labels_verified is True,
            "trade confirmation dialog not independently recognized")
    require((preview.market,preview.side,preview.commodity,preview.amount,preview.unit_price,preview.total)==
            (order.market,order.side,order.commodity,order.amount,unit_price,order.amount*unit_price),
            "visible dialog market/item/side/quantity/price/total mismatch")


def validate_evidence(order,evidence,now,max_age,preview_age):
    c=evidence.context
    dr,mr=evidence.dock_record,evidence.market_record
    require(c.sequence==evidence.cursor.sequence and 0<dr.sequence<mr.sequence<=c.sequence,
            "dock/market proof is not in journal baseline")
    require(dr.data.get("event") in ("Docked","Location"),"no exact station arrival proof")
    require(dr.data.get("event")!="Location" or dr.data.get("Docked") is True,
            "location not docked")
    require(not dr.data.get("Taxi",False) and not dr.data.get("Multicrew",False)
            and not dr.data.get("OnFoot",False),"not own ship")
    expected=(order.market,order.station,order.system)
    for d in (dr.data,mr.data,evidence.market_json):
        require((d.get("MarketID"),d.get("StationName"),d.get("StarSystem"))==expected,
                "exact station/system/market evidence mismatch")
    require(mr.data.get("event")=="Market" and mr.time==c.market_open_time
            and mr.time>=dr.time and c.docked and c.market==order.market
            and c.ship_id is not None, "fresh market/ship proof unavailable")
    quote=quote_from_market(evidence.market_json,c,order.commodity,now,max_age)
    state=state_from_snapshots(evidence.status_json,evidence.cargo_json,c,now,max_age)
    chosen=plan_trade(state,quote,order.side,order.amount,order.price_limit,now,
                      max_age=max_age,reserve=order.credit_reserve)
    require(chosen.quantity==order.amount,"exact amount unavailable within limits")
    unit=quote.buy if order.side=="buy" else quote.sell
    require(order.side!="buy" or unit*order.amount<=order.budget,"buy cost exceeds budget")
    fresh_preview(order,evidence.preview,unit,now,preview_age)
    return chosen,unit


def token_for(order,cursor,context,plan,unit,prepared_at):
    # Deterministic identity for every replay of the same prepared checkpoint.
    payload={"order":asdict(order),"cursor":asdict(cursor),"context":asdict(context),
             "plan":asdict(plan),"unit":unit,"prepared_at":prepared_at}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def prepare(order,evidence,now,*,max_age=15,preview_age=1.5,timeout=20,max_polls=30):
    """Validate exact market & confirmation dialog; prepare but do NOT submit."""
    validate_order(order)
    require(type(max_age) is int and 1<=max_age<=60 and type(max_polls) is int and 1<=max_polls<=100
            and type(timeout) in (int,float) and 1<=timeout<=120
            and type(preview_age) in (int,float) and 0<preview_age<=5, "invalid stop limits")
    require(type(now) in (float,int) and math.isfinite(now),"invalid evidence clock")
    plan,unit=validate_evidence(order,evidence,now,max_age,preview_age)
    frozen_plan=replace(plan,before=replace(plan.before,cargo=dict(plan.before.cargo)))
    context=replace(evidence.context)
    token=token_for(order,evidence.cursor,context,frozen_plan,unit,now)
    return Task(order,Phase.PREPARED,0,token,now,now+timeout,evidence.cursor, context,
                frozen_plan,unit,max_age,preview_age,max_polls)


def issued_integrity(task):
    return token_for(task.order,task.baseline,task.context,task.plan,task.unit_price,
                     task.prepared_at)


def claim(task,evidence,now,*,consumed_tokens=frozenset()):
    """Return one ISSUED checkpoint. Persist it by durable compare-and-swap
    BEFORE sending one UI confirmation externally. A stale copy has the same
    token; it MUST NOT be submitted again by the caller.
    """
    require(task.phase==Phase.PREPARED and task.revision==0,"transaction already claimed or stopped")
    require(task.token not in consumed_tokens,"token already consumed")
    require(task.prepared_at<=now<=task.deadline,"prepared transaction expired")
    require(task.token==token_for(task.order,task.baseline,task.context,task.plan,
                                  task.unit_price,task.prepared_at),"prepared checkpoint corrupted")
    require(evidence.cursor==task.baseline and evidence.context==task.context,
            "journal advanced before confirmation; return to read-only preparation")
    plan,unit=validate_evidence(task.order,evidence,now,task.max_age,task.preview_age)
    require(unit==task.unit_price and plan.before.market==task.plan.before.market
            and plan.before.capacity==task.plan.before.capacity
            and plan.before.credits==task.plan.before.credits
            and plan.before.cargo==task.plan.before.cargo, "pre-trade snapshot changed")
    # Keep baseline journal and account values. Updated timestamp gives the
    # tightest known pre-action observation; same-second ambiguous events fail.
    issued=replace(task,phase=Phase.ISSUED,revision=1,plan=replace(plan,before=replace(
        plan.before,cargo=dict(plan.before.cargo))),detail="persist issued checkpoint before external confirmation")
    return replace(issued,issued_integrity=issued_integrity(issued))


def blocked(task,reason):
    return replace(task,phase=Phase.BLOCKED,revision=task.revision+1,detail=reason)


def waiting(task,reason):
    return replace(task,phase=Phase.WAITING,revision=task.revision+1,polls=task.polls+1,detail=reason)


def observe(task,batch,status_json,cargo_json,now,*,seen_events=frozenset()):
    """Verify one bounded journal interval from the ORIGINAL baseline cursor.

    Re-read from that baseline each poll to pair same-second NPC wages. No
    transaction is ever resubmitted. WAIT is a request for fresh read-only
    evidence, while BLOCKED is terminal and requires human reconciliation.
    """
    require(task.phase in (Phase.ISSUED,Phase.WAITING),"no outstanding issued trade")
    require(type(now) in (float,int) and math.isfinite(now),"invalid observation clock")
    if now<task.prepared_at or now>task.deadline or task.polls>=task.max_polls:
        return blocked(task,"transaction evidence deadline; uncertain outcome, do not resubmit")
    try:
        require(task.issued_integrity==issued_integrity(task),"issued checkpoint integrity mismatch")
        require(batch.cursor.file==task.baseline.file,"journal rotated during transaction")
        require(batch.cursor.sequence==task.baseline.sequence+len(batch.records)
                and batch.cursor.offset>=task.baseline.offset,"journal interval discontinuity")
        prior_offset=task.baseline.offset-1
        for seq,rec in enumerate(batch.records,task.baseline.sequence+1):
            require(rec.sequence==seq and rec.file==task.baseline.file and rec.offset>prior_offset,
                    "event sequence/offset mismatch")
            prior_offset=rec.offset
        require(not batch.records or prior_offset<batch.cursor.offset,"invalid journal end offset")
        require(not batch.capped,"bounded event batch too large")
        if batch.pending_line:
            return waiting(task,"incomplete journal line; await evidence only")
        events=[r.data["event"] for r in batch.records]
        require(not any(e in ("Undocked","Docked","Location","FSDJump","SupercruiseEntry","Died",
                              "Shutdown","LoadGame","ShipyardSwap","ShipyardBuy","ShipyardNew")
                        for e in events),"station/ship/session changed during transaction")
        transactions=sum(e in ("MarketBuy","MarketSell") for e in events)
        require(transactions<=1,"multiple possible trade events; ambiguous")
        if transactions==0:
            return waiting(task,"no confirmed market transaction yet")
        fill=paired_fill(batch.records,task.plan)
        require(fill.event_id not in seen_events,"duplicate market event")
        require(fill.quantity==task.order.amount,"partial or wrong fill; stop")
        require(fill.price==task.unit_price,"actual price differs from confirmed preview")
        require(task.order.side!="buy" or fill.total<=task.order.budget,"actual charge exceeds budget")
        context=update_context(replace(task.context),batch.records)
        require(context.docked and context.market==task.order.market and
                context.ship_id==task.context.ship_id and context.capacity==task.context.capacity,
                "post-trade ship/market mismatch")
        try:
            after=state_from_snapshots(status_json,cargo_json,context,now,task.max_age,min_cargo_time=fill.time,journal_confirmed_post_lag=2)
        except Rejected as exc:
            return waiting(task,"await consistent post-trade snapshots: "+str(exc))
        if after.time<fill.time:
            return waiting(task,"status predates trade event")
        replay=Replay(set(seen_events))
        replay.reconcile(task.plan,fill,after)
        require(after.credits>=task.order.credit_reserve,"credit reserve violated")
        return replace(task,phase=Phase.COMMITTED,revision=task.revision+1,
                       event_id=fill.event_id,actual_quantity=fill.quantity,
                       detail="exact journal fill, cargo and balance reconciled")
    except (Rejected,KeyError,TypeError,AttributeError) as exc:
        return blocked(task,str(exc))
