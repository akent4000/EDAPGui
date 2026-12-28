"""Pure bounded quantity-control proof for Type-9 game dialogs.

No live capture, input, timing loop or purchase/sale. HOLD is a proposed
navigation-only token, allowed only when requested quantity equals the exact
verified UI maximum, and only with a caller-calibrated explicit duration.
Each follow-up requires a distinct fresh frame and exact progress. Never
confirms a transaction; READY hands off to the existing one-shot verifier.
"""
from dataclasses import asdict,dataclass,replace
from enum import Enum
import hashlib,json,math
from trade_validation_lab import Quote,Rejected
from type9_mixed_trade_lab import MarketRef


class Decision(str,Enum):
    ACTIVE="active"
    WAIT="wait_for_new_frame"
    READY="ready_transaction"
    BLOCKED="blocked"


class Action(str,Enum):
    HOLD_MAX="bounded_increase_hold_at_verified_max"
    INCREMENT="increment_one"
    FOCUS="focus_confirmation_without_submitting"


@dataclass(frozen=True)
class Goal:
    order_id:str
    market:MarketRef
    item:str
    side:str
    amount:int
    quote:Quote
    displayed_max:int
    balance:int
    cargo_count:int
    item_count:int
    credit_reserve:int
    capacity:int=784
    calibrated_hold_ms:int=0
    max_steps:int=12
    max_holds:int=5
    max_seconds:float=30
    frame_age:float=1.5
    quote_age:float=60


@dataclass(frozen=True)
class Observation:
    frame_id:str
    captured_at:float
    window_id:int
    foreground_verified:bool
    docked:bool
    gui_focus:int
    market:MarketRef
    item:str
    side:str
    dialog_verified:bool
    focus:str
    quantity:int
    displayed_max:int
    unit_price:int
    total:int
    balance:int
    cargo_count:int
    capacity:int
    action_selected:bool
    action_enabled:bool


@dataclass(frozen=True)
class Token:
    id:str
    action:Action
    before_frame:str
    before_time:float
    before_quantity:int
    hold_ms:int=0


@dataclass(frozen=True)
class State:
    goal:Goal
    window_id:int
    started:float
    revision:int=0
    decision:Decision=Decision.ACTIVE
    steps:int=0
    holds:int=0
    pending:Token|None=None
    detail:str=""


@dataclass(frozen=True)
class Result:
    state:State
    token:Token|None=None


def require(condition,reason):
    if not condition:raise Rejected(reason)


def finite(v):return type(v) in (float,int) and math.isfinite(v)


def start(goal,now,window_id):
    require(goal.item in ("gold","silver") and goal.side in ("buy","sell")
            and goal.capacity==784 and type(goal.order_id) is str and goal.order_id,
            "unsupported Type-9 quantity goal")
    require(goal.quote.source=="local" and goal.quote.market==goal.market.market
            and goal.quote.item==goal.item and finite(now) and finite(goal.quote.time)
            and 0<=now-goal.quote.time<=goal.quote_age,"fresh matching quote required")
    require(all(type(x) is int for x in (goal.amount,goal.displayed_max,goal.balance,
            goal.cargo_count,goal.item_count,goal.credit_reserve,goal.calibrated_hold_ms,
            goal.max_steps,goal.max_holds)),"invalid quantity policy")
    require(0<goal.amount<=goal.displayed_max<=goal.capacity and
            0<=goal.item_count<=goal.cargo_count<=goal.capacity and
            goal.balance>=goal.credit_reserve>=0,"invalid cargo/balance/amount")
    unit=goal.quote.buy if goal.side=="buy" else goal.quote.sell
    require(type(unit) is int and unit>0,"invalid exact quote price")
    if goal.side=="buy":
        actual_max=min(goal.quote.stock,goal.capacity-goal.cargo_count,goal.balance//unit)
        require(goal.displayed_max==actual_max and goal.balance-goal.amount*unit>=goal.credit_reserve,
                "UI maximum or affordable requested quantity not independently verified")
    else:
        require(goal.displayed_max==goal.item_count,"sale maximum differs from owned lot")
    require(0<=goal.calibrated_hold_ms<=1500 and 1<=goal.max_holds<=8 and
            1<=goal.max_steps<=30 and 0<goal.frame_age<=3 and
            0<goal.max_seconds<=90 and 0<goal.quote_age<=120,
            "invalid bounded quantity policy")
    require(type(window_id) is int and window_id>0,"exact window required")
    return State(goal,window_id,now)


def check_observation(state,o,now):
    g=state.goal
    require(finite(o.captured_at) and 0<=now-o.captured_at<=g.frame_age and o.frame_id,
            "stale/missing dialog frame")
    require(o.window_id==state.window_id and o.foreground_verified is True and
            o.docked is True and o.gui_focus==5 and o.dialog_verified is True,
            "fresh exact game confirmation dialog not independently verified")
    require((o.market,o.item,o.side,o.displayed_max,o.balance,o.cargo_count,o.capacity)==
            (g.market,g.item,g.side,g.displayed_max,g.balance,g.cargo_count,g.capacity),
            "dialog market/item/side/max/account changed")
    price=g.quote.buy if g.side=="buy" else g.quote.sell
    require(type(o.quantity) is int and 0<=o.quantity<=g.displayed_max and
            o.unit_price==price and o.total==o.quantity*price,
            "dialog quantity/price/total inconsistent")
    require(o.action_enabled is (o.quantity>0),"dialog enable state inconsistent")
    require(o.focus in ("quantity","confirmation") and
            (o.action_selected is (o.focus=="confirmation")),"focus/selection mismatch")
    require(o.quantity<=g.amount,"requested quantity exceeded; do not confirm")


def proposal(state,o,action,ms=0):
    require(state.steps<state.goal.max_steps,"quantity step budget exhausted")
    require(action!=Action.HOLD_MAX or state.holds<state.goal.max_holds,"hold budget exhausted")
    token=hashlib.sha256(json.dumps({"goal":asdict(state.goal),"revision":state.revision,
          "frame":o.frame_id,"time":o.captured_at,"action":action.value,"ms":ms},
          sort_keys=True,separators=(",",":")).encode()).hexdigest()
    p=Token(token,action,o.frame_id,o.captured_at,o.quantity,ms)
    return Result(replace(state,revision=state.revision+1,decision=Decision.WAIT,
                          steps=state.steps+1,holds=state.holds+(action==Action.HOLD_MAX),
                          pending=p,detail="persist unique navigation token before caller action"),p)


def step(state,o,now):
    if state.decision in (Decision.READY,Decision.BLOCKED):
        return Result(state)
    try:
        g=state.goal
        require(finite(now) and state.started<=now<=state.started+g.max_seconds
                and 0<=now-g.quote.time<=g.quote_age,"quantity deadline/quote expired")
        if not isinstance(o,Observation) or not finite(o.captured_at) or not 0<=now-o.captured_at<=g.frame_age:
            return Result(replace(state,detail="await fresh frame; no repeat"))
        check_observation(state,o,now)
        if state.pending:
            p=state.pending
            if o.frame_id==p.before_frame or o.captured_at<=p.before_time:
                return Result(replace(state,detail="same/older frame; no repeat"))
            if p.action==Action.HOLD_MAX:
                require(p.before_quantity<o.quantity<=g.amount and o.focus=="quantity",
                        "hold progress not independently confirmed")
            elif p.action==Action.INCREMENT:
                require(o.quantity==p.before_quantity+1 and o.focus=="quantity",
                        "single increment not independently confirmed")
            elif p.action==Action.FOCUS:
                require(o.quantity==g.amount==p.before_quantity and o.focus=="confirmation",
                        "confirmation focus not independently confirmed")
            state=replace(state,revision=state.revision+1,decision=Decision.ACTIVE,pending=None)
        if o.quantity==g.amount:
            if o.focus=="confirmation" and o.action_enabled:
                return Result(replace(state,revision=state.revision+1,decision=Decision.READY,
                                      detail="exact quantity selected; delegate transaction verification"))
            require(o.focus=="quantity","unknown quantity focus")
            return proposal(state,o,Action.FOCUS)
        require(o.focus=="quantity" and not o.action_selected,"wrong quantity with confirmation selected")
        if g.amount==g.displayed_max and g.calibrated_hold_ms>0:
            return proposal(state,o,Action.HOLD_MAX,g.calibrated_hold_ms)
        remaining=g.amount-o.quantity
        require(remaining<=g.max_steps-state.steps-1,
                "partial target exceeds bounded fine increments; no blind hold or batch")
        return proposal(state,o,Action.INCREMENT)
    except (Rejected,TypeError,AttributeError,ValueError) as exc:
        return Result(replace(state,revision=state.revision+1,decision=Decision.BLOCKED,detail=str(exc)))
