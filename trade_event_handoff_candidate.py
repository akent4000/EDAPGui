"""Offline next-stage planner after a verified Elite Dangerous trade receipt.
No game input, I/O, polling, command dispatch, or authority to execute.
"""
from dataclasses import dataclass,asdict
import hashlib,json,math
from trade_snapshot_adapter import Batch,JournalState,update_context,state_from_snapshots,quote_from_market,timestamp,Rejected
from type9_round_trip_audit import audit
from type9_mixed_fill_planner import HAV,WITT,require
from EDAP_data import FlagsInMainShip,FlagsDocked,FlagsSupercruise,FlagsFsdCharging,FlagsFsdJump,Flags2OnFoot,GuiFocusNoFocus,GuiFocusStationServices
from trade_validation_lab import plan_trade

@dataclass(frozen=True)
class Line:
    commodity:str
    quantity:int
    price_limit:int

@dataclass(frozen=True)
class Scope:
    leg_id:str
    start_identity:str
    baseline_balance:int
    side:str
    lines:tuple[Line,...]
    reserve:int

@dataclass(frozen=True)
class Evidence:
    batch:Batch
    status:dict
    cargo:dict
    market:dict
    current_window:int
    verified_game_window:int
    foreground_checked_at:float
    captured_at:float
    journal_tail_unchanged:bool
    controller_idle:bool
    pending_action:bool

@dataclass(frozen=True)
class Proposal:
    state:str
    reason:str
    receipt_identity:str=""
    cargo_ack_identity:str=""
    token:str=""
    next_line:Line|None=None
    next_station:str|None=None
    authorizes_input:bool=False

def fresh(t,now,age):
    return type(t) in (float,int) and math.isfinite(t) and 0<=now-t<=age

def pending(state,reason):return Proposal(state,reason)

def recommend(scope,e,now,*,consumed=frozenset(),inflight=frozenset()):
    """New receipt immediately enables a *read-only preflight proposal*.

    Durable owner must record consumed token before handling it, and serialize
    all actions. The next actual trade still needs independent preview, fresh
    market, one-shot durable claim and receipt reconciliation. Departure still
    needs a separate fresh guarded local proof and explicit dispatch authority.
    """
    try:
        require(isinstance(scope,Scope) and isinstance(e,Evidence) and type(scope.leg_id) is str and scope.leg_id
                and scope.side in ("buy","sell") and type(scope.lines) is tuple and 1<=len(scope.lines)<=3
                and type(scope.reserve) is int and scope.reserve>=0,"invalid route scope")
        require(all(isinstance(x,Line) and x.commodity in ("gold","silver","gallite","palladium")
                    and type(x.quantity) is int and x.quantity>0 and type(x.price_limit) is int and x.price_limit>0 for x in scope.lines)
                and len({x.commodity for x in scope.lines})==len(scope.lines)
                and sum(x.quantity for x in scope.lines)<=784,"invalid line plan")
        require(type(now) in (int,float) and math.isfinite(now),"invalid clock")
        if inflight or e.controller_idle is not True or e.pending_action is not False:
            return pending("wait_idle","an external owner or prior proposal is outstanding")
        if (e.journal_tail_unchanged is not True or not fresh(e.captured_at,now,.5)
            or not fresh(e.foreground_checked_at,now,.5)):
            return pending("observe_only","fresh matching snapshot/foreground/tail proof required")
        require(type(e.current_window) is int and e.current_window>0 and type(e.verified_game_window) is int and e.current_window==e.verified_game_window,
                "exact foreground game window mismatch")
        b=e.batch
        require(isinstance(b,Batch) and not b.capped and b.records and b.records[0].sequence==1,
                "incomplete or unbounded journal baseline")
        if b.pending_line:return pending("observe_only","incomplete journal line")
        tail=b.records[-1]
        require(b.cursor.file==tail.file and b.cursor.sequence==tail.sequence and b.cursor.offset>tail.offset,
                "cursor does not identify exact journal end")
        ledger=audit(b.records,scope.start_identity,scope.baseline_balance)
        wanted=HAV if scope.side=="buy" else WITT
        other=WITT if scope.side=="buy" else HAV
        require(ledger.pending_stage==("source_loading" if scope.side=="buy" else "destination_selling"),
                "wrong current station trade stage")
        trades=[r for r in ledger.pending_receipts if r.action==scope.side]
        require(trades and len(trades)<=len(scope.lines),"no matching receipt or excess trade")
        for actual,line in zip(trades,scope.lines):
            require((actual.item,actual.count,actual.market)==(line.commodity,line.quantity,wanted.market),
                    "actual fill does not match planned prefix")
            require(actual.price<=line.price_limit if scope.side=="buy" else actual.price>=line.price_limit,
                    "actual fill price outside plan")
        if ledger.pending_cargo_confirmation:return pending("observe_only","await exact journal Cargo ack")
        latest=trades[-1]
        ri=next(i for i,r in enumerate(b.records) if r.identity==latest.identity)
        ack=next((r for r in b.records[ri+1:] if r.data.get("event")=="Cargo"),None)
        require(ack is not None and 0<=ack.time-latest.at<=5,"exact post-receipt Cargo acknowledgement missing")
        require(ack.data.get("Vessel")=="Ship","cargo ack not ship")
        dock=[r for r in b.records if r.data.get("event") in ("Docked","Location","Undocked")][-1]
        require(dock.data.get("event") in ("Docked","Location") and
                (dock.data.get("MarketID"),dock.data.get("StationName"),dock.data.get("StarSystem"))==
                (wanted.market,wanted.station,wanted.system),"wrong exact current dock identity")
        context=update_context(JournalState(),b.records)
        require(context.docked and context.market==wanted.market and context.capacity==784 and context.ship_id==6,
                "wrong dock/ship context")
        flags=e.status.get("Flags");flags2=e.status.get("Flags2");focus=e.status.get("GuiFocus")
        require(type(flags) is int and type(flags2) is int and type(focus) is int
                and flags&FlagsDocked and flags&FlagsInMainShip and not flags&(FlagsSupercruise|FlagsFsdCharging|FlagsFsdJump)
                and not flags2&Flags2OnFoot and focus in (GuiFocusNoFocus,GuiFocusStationServices),"wrong current dock UI")
        try:
            state=state_from_snapshots(e.status,e.cargo,context,now,15,min_cargo_time=ack.time,
                                       journal_confirmed_post_lag=2)
        except Rejected as exc:return pending("observe_only","await fresh exact status/cargo: "+str(exc))
        # Journal-confirmed accounting and matching snapshot values. No balance
        # extrapolation and no stale cargo; ledger's current pending lots are exact.
        require(state.credits==ledger.expected_balance and state.credits>=scope.reserve
                and state.cargo=={item:qty for item,qty,_ in ledger.pending_cargo}
                and ack.data.get("Count")==sum(state.cargo.values()),"cargo/balance/ack mismatch")
        require((e.market.get("MarketID"),e.market.get("StationName"),e.market.get("StarSystem"))==
                (wanted.market,wanted.station,wanted.system),"market snapshot identity mismatch")
        next_line=scope.lines[len(trades)] if len(trades)<len(scope.lines) else None
        if next_line is None:
            action="departure_preflight"
            station=other.station
            # Quote age irrelevant for leaving an exactly settled dock. Do not
            # use this Market.json for any purchase or sale.
        else:
            station=None
            try:
                q=quote_from_market(e.market,context,next_line.commodity,now,15)
            except Rejected:
                action="market_refresh_preflight"
            else:
                selected=plan_trade(state,q,scope.side,next_line.quantity,next_line.price_limit,now,
                                    max_age=15,reserve=scope.reserve)
                require(selected.quantity==next_line.quantity and not selected.demand_warning,"remaining exact line unavailable or low-demand quote requires replan")
                action="trade_menu_preflight"
        # Stable under a renamed leg or changed next-line proposal. An already
        # consumed receipt/action cannot be replayed by changing plan metadata.
        payload=(latest.identity,ack.identity,action)
        token=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
        if token in consumed:return pending("observe_only","proposal token already consumed; no replay")
        return Proposal(action,"external independent read-only preflight only",latest.identity,ack.identity,token,next_line,station)
    except (Rejected,ValueError,TypeError,AttributeError,KeyError,IndexError,StopIteration) as exc:
        return pending("blocked",str(exc))
