"""Pure, bounded one-step traversal for the calibrated Type-6 medicine test.

No capture, OCR implementation, process/input API or transaction submission.
A navigation proposal is NOT executed here. The caller must durably CAS the
returned pending state/token before one verified navigation action, then
provide a new independent observation. READY_TRANSACTION delegates entirely
to trade_task_runtime's separate one-shot verification/commit authority.
"""
from dataclasses import dataclass,asdict,replace
from enum import Enum
import hashlib,json,math
from typing import Optional
from trade_validation_lab import Rejected
from trade_task_orchestrator import Order,validate_order


class Phase(str,Enum):
    ACTIVE="active"
    WAIT_NAVIGATION="wait_navigation"
    READY_TRANSACTION="ready_transaction"
    BLOCKED="blocked"


class Action(str,Enum):
    RETURN_TAB_FOCUS="return_from_verified_row_to_tab"
    FOCUS_SELL_TAB="focus_sell_tab_without_activating"
    FOCUS_BUY_TAB="focus_buy_tab_without_activating"
    SELECT_TAB="select_verified_tab"
    ENTER_ROWS="enter_rows"
    NEXT_ROW="next_verified_row"
    OPEN_DIALOG="open_verified_item_dialog"
    INCREMENT_QUANTITY="increment_zero_quantity_once"
    FOCUS_CONFIRM="focus_confirmation_without_submitting"


# Symbolic navigation mapping for a future caller, never an input executor.
# UI_Select is allowed only on a verified list row or tab, never in the dialog.
KEY_HINT={
    Action.RETURN_TAB_FOCUS:"UI_Left",
    Action.FOCUS_SELL_TAB:"UI_Down",
    Action.FOCUS_BUY_TAB:"UI_Up",
    Action.SELECT_TAB:"UI_Select",
    Action.ENTER_ROWS:"UI_Right",
    Action.NEXT_ROW:"UI_Down",
    Action.OPEN_DIALOG:"UI_Select",
    Action.INCREMENT_QUANTITY:"UI_Right",
    Action.FOCUS_CONFIRM:"UI_Down",
}


@dataclass(frozen=True)
class Goal:
    order:Order
    quote_unit:int
    quote_at:float
    balance:int
    cargo_count:int
    capacity:int=50
    max_steps:int=20
    max_rows:int=12
    max_seconds:float=60
    max_frame_age:float=1.5
    max_quote_age:float=60


@dataclass(frozen=True)
class Observation:
    # Each field must come from an independent current game-only observation.
    frame_id:str
    captured_at:float
    window_id:int
    foreground_verified:bool
    docked:bool
    gui_focus:int
    market:int
    station:str
    system:str
    balance:int
    cargo_count:int
    capacity:int
    screen:str # list | dialog | unknown
    focus:str # tab | none | row | quantity | confirmation | unknown
    active_tab:str
    tab_verified:bool=False
    focused_tab:Optional[str]=None
    row_index:Optional[int]=None
    row_commodity:Optional[str]=None
    detail_commodity:Optional[str]=None
    row_verified:bool=False
    dialog_side:Optional[str]=None
    dialog_commodity:Optional[str]=None
    quantity:Optional[int]=None
    quantity_max:Optional[int]=None
    unit_price:Optional[int]=None
    total:Optional[int]=None
    action_selected:bool=False
    dialog_verified:bool=False
    action_enabled:bool=False


@dataclass(frozen=True)
class NavigationToken:
    token:str
    action:Action
    before_frame_id:str
    before_time:float
    before_row:int|None
    before_item:str|None
    before_quantity:int|None
    before_tab:str
    before_focused_tab:str|None


@dataclass(frozen=True)
class State:
    goal:Goal
    started:float
    window_id:int
    revision:int=0
    phase:Phase=Phase.ACTIVE
    steps:int=0
    row_steps:int=0
    pending:Optional[NavigationToken]=None
    seen_rows:tuple=()
    last_frame:Optional[str]=None
    last_frame_time:float=-1
    detail:str=""


@dataclass(frozen=True)
class Result:
    state:State
    proposal:Optional[NavigationToken]=None

    @property
    def ready_transaction(self):
        return self.state.phase==Phase.READY_TRANSACTION


def require(condition,reason):
    if not condition:raise Rejected(reason)


def finite(v):return type(v) in (float,int) and math.isfinite(v)


def start(goal,now,window_id):
    validate_order(goal.order)
    o=goal.order
    require((o.market,o.station,o.system,o.commodity,o.amount,goal.capacity)==
            (3226702336,"Hennepin Terminal","Anandini","basicmedicines",1,50),
            "only the captured Type-6 Basic Medicines quantity-one workflow is calibrated")
    require(type(goal.quote_unit) is int and goal.quote_unit>0 and
            ((o.side=="buy" and goal.quote_unit<=o.price_limit and goal.quote_unit<=o.budget)
             or (o.side=="sell" and goal.quote_unit>=o.price_limit)),"quote outside authorized bounds")
    require(type(goal.balance) is int and goal.balance>=o.credit_reserve
            and type(goal.cargo_count) is int and 0<=goal.cargo_count<=goal.capacity,
            "invalid starting cargo/balance")
    require((o.side=="buy" and goal.cargo_count==0 and goal.balance-goal.quote_unit>=o.credit_reserve)
            or (o.side=="sell" and goal.cargo_count==1),
            "starting cargo differs from calibrated exact one-unit roundtrip")
    require(finite(now) and finite(goal.quote_at) and 0<=now-goal.quote_at<=goal.max_quote_age
            and finite(goal.max_quote_age) and 0<goal.max_quote_age<=120
            and finite(goal.max_frame_age) and 0<goal.max_frame_age<=3
            and finite(goal.max_seconds) and 0<goal.max_seconds<=120
            and type(goal.max_steps) is int and 1<=goal.max_steps<=30
            and type(goal.max_rows) is int and 1<=goal.max_rows<=20,
            "invalid bounded traversal limits")
    require(type(window_id) is int and window_id>0,"exact game window required")
    return State(goal,now,window_id)


def stop(state,reason):
    return Result(replace(state,phase=Phase.BLOCKED,revision=state.revision+1,detail=reason))


def wait(state,reason):
    # No proposal or token consumption while awaiting a new observation.
    return Result(replace(state,detail=reason))


def common(state,o,now):
    g=state.goal; q=g.order
    require(o.foreground_verified is True and o.window_id==state.window_id and o.docked is True
            and o.gui_focus==5,"game foreground/dock/market GUI not confirmed")
    require((o.market,o.station,o.system)==(q.market,q.station,q.system),"station/system/market changed")
    require((o.balance,o.cargo_count,o.capacity)==(g.balance,g.cargo_count,g.capacity),
            "cargo/balance changed during navigation; reconcile before any action")
    require(o.active_tab in ("buy","sell","unknown"),"unknown tab state")
    require(o.screen in ("list","dialog","unknown"),"unknown UI classification")


def coherent_row(o):
    return (o.screen=="list" and o.focus=="row" and o.row_verified is True
            and type(o.row_index) is int and o.row_index>=0
            and type(o.row_commodity) is str and bool(o.row_commodity)
            and o.row_commodity==o.detail_commodity)


def dialog_values(state,o):
    g=state.goal; q=g.order
    require(o.screen=="dialog" and o.dialog_verified is True and
            o.active_tab==q.side and o.dialog_side==q.side and o.dialog_commodity==q.commodity,
            "exact dialog item/side not verified")
    require(type(o.quantity) is int and type(o.quantity_max) is int
            and o.quantity_max==(g.capacity if q.side=="buy" else g.cargo_count)
            and 0<=o.quantity<=o.quantity_max and o.unit_price==g.quote_unit
            and o.total==o.quantity*o.unit_price,"dialog quantity/price/total mismatch")
    if o.quantity==0:
        require(o.action_enabled is False and o.action_selected is False,
                "zero quantity confirmation unexpectedly actionable")
    if o.quantity>0:
        require(o.action_enabled is True,"positive quantity action not verified enabled")


def check_after(state,o):
    p=state.pending
    q=state.goal.order
    require(p is not None,"missing pending navigation token")
    action=p.action
    if action==Action.RETURN_TAB_FOCUS:
        require(o.screen=="list" and o.tab_verified is True and o.focus=="tab"
                and o.active_tab==p.before_tab and o.focused_tab==p.before_tab,
                "return to left tab focus unverified")
    elif action in (Action.FOCUS_BUY_TAB,Action.FOCUS_SELL_TAB):
        wanted="buy" if action==Action.FOCUS_BUY_TAB else "sell"
        require(o.screen=="list" and o.tab_verified is True and o.focus=="tab"
                and o.focused_tab==wanted and o.active_tab==p.before_tab,
                "tab focus changed incorrectly or table activated unexpectedly")
    elif action==Action.SELECT_TAB:
        require(o.screen=="list" and o.tab_verified is True and o.active_tab==q.side
                and o.focus in ("tab","none") and o.focused_tab==q.side,
                "tab activation transition unverified")
    elif action==Action.ENTER_ROWS:
        require(o.tab_verified is True and o.active_tab==q.side and coherent_row(o)
                and o.row_index==0,"first selected row transition unverified")
    elif action==Action.NEXT_ROW:
        require(o.tab_verified is True and o.active_tab==q.side and coherent_row(o)
                and o.row_index==p.before_row+1 and o.row_commodity!=p.before_item,
                "row index did not advance by exactly one verified row")
    elif action==Action.OPEN_DIALOG:
        dialog_values(state,o)
        if q.side=="buy":
            require(o.quantity==0 and o.focus=="quantity" and not o.action_selected,
                    "Buy dialog initial zero state unverified")
        else:
            require(o.quantity==1 and o.focus=="confirmation" and o.action_selected,
                    "Sell dialog default full-one selected state unverified")
    elif action==Action.INCREMENT_QUANTITY:
        dialog_values(state,o)
        require(p.before_quantity==0 and o.quantity==1 and o.focus=="quantity"
                and not o.action_selected,"quantity increment was not exactly one")
    elif action==Action.FOCUS_CONFIRM:
        dialog_values(state,o)
        require(o.quantity==q.amount and o.focus=="confirmation" and o.action_selected
                and o.action_enabled,"confirmation focus transition unverified")
    else:raise Rejected("unknown pending navigation action")


def propose(state,o,action,detail):
    require(state.steps<state.goal.max_steps,"navigation step budget exhausted")
    require(action!=Action.NEXT_ROW or state.row_steps<state.goal.max_rows,"row scan budget exhausted")
    # Deterministic identity. A stale copy produces the same proposal, so the
    # caller's durable CAS/consumed-navigation ledger is the at-most-once gate.
    payload={"order":asdict(state.goal.order),"revision":state.revision,
             "frame":o.frame_id,"time":o.captured_at,"action":action.value}
    token=hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    p=NavigationToken(token,action,o.frame_id,o.captured_at,o.row_index,o.row_commodity,o.quantity,o.active_tab,o.focused_tab)
    next_state=replace(state,phase=Phase.WAIT_NAVIGATION,revision=state.revision+1,
        steps=state.steps+1,row_steps=state.row_steps+(action==Action.NEXT_ROW),
        pending=p,last_frame=o.frame_id,last_frame_time=o.captured_at,detail=detail)
    return Result(next_state,p)


def step(state,o,now):
    """One read-only decision. Persist a returned pending proposal before
    caller-owned navigation; never send more than one action from one frame.
    No transaction confirmation action is represented by Action.
    """
    if state.phase in (Phase.BLOCKED,Phase.READY_TRANSACTION):
        return Result(state)
    try:
        g=state.goal;q=g.order
        require(finite(now) and state.started<=now<=state.started+g.max_seconds,"traversal deadline")
        require(0<=now-g.quote_at<=g.max_quote_age,"market quote expired; refresh outside traversal")
        if not isinstance(o,Observation) or not finite(o.captured_at) or not(
                0<=now-o.captured_at<=g.max_frame_age) or not o.frame_id:
            return wait(state,"await fresh independent frame")
        common(state,o,now)
        if state.pending:
            p=state.pending
            if o.frame_id==p.before_frame_id or o.captured_at<=p.before_time:
                return wait(state,"await a distinct newer frame; no repeat")
            check_after(state,o)
            state=replace(state,phase=Phase.ACTIVE,pending=None,
                          revision=state.revision+1,last_frame=o.frame_id,last_frame_time=o.captured_at)
        elif o.frame_id==state.last_frame or o.captured_at<=state.last_frame_time:
            return wait(state,"duplicate or reordered observation")
        if o.screen=="unknown":
            return wait(state,"unrecognized market screen; no action")
        if o.screen=="list":
            require(o.tab_verified is True,"tab identity not independently recognized")
            if o.active_tab!=q.side:
                if o.focus=="row":
                    require(coherent_row(o),"selected row/detail mismatch; do not navigate blindly")
                    return propose(state,o,Action.RETURN_TAB_FOCUS,"return from verified row to current table tab")
                require(o.focus=="tab" and o.focused_tab in ("buy","sell"),
                        "left tab focus not independently verified")
                if o.focused_tab==q.side:
                    return propose(state,o,Action.SELECT_TAB,"activate the independently focused desired tab")
                require(o.focused_tab==o.active_tab,"focused tab and active table identity ambiguous")
                action=Action.FOCUS_SELL_TAB if q.side=="sell" else Action.FOCUS_BUY_TAB
                return propose(state,o,action,"move tab focus only; do not treat focus as activation")
            if o.focus in ("tab","none"):
                require(o.focused_tab==q.side and o.row_index is None,"row entry pose unverified")
                return propose(state,o,Action.ENTER_ROWS,"enter first row only")
            require(coherent_row(o),"selected row/detail mismatch or unverified")
            row=(o.row_index,o.row_commodity)
            require(row not in state.seen_rows,"repeated selected row; stop rather than loop")
            state=replace(state,seen_rows=state.seen_rows+(row,))
            if o.row_commodity==q.commodity:
                return propose(state,o,Action.OPEN_DIALOG,"open exact verified item list row (not confirmation)")
            return propose(state,o,Action.NEXT_ROW,"scan exactly one further independently verified row")
        dialog_values(state,o)
        if o.quantity==q.amount and o.focus=="confirmation" and o.action_selected and o.action_enabled:
            return Result(replace(state,phase=Phase.READY_TRANSACTION,revision=state.revision+1,
                pending=None,last_frame=o.frame_id,last_frame_time=o.captured_at,
                detail="handoff exact selected dialog to trade_task_runtime; no confirmation action here"))
        require(q.side=="buy","unverified Sell quantity/focus state; stop")
        if o.quantity==0 and o.focus=="quantity" and not o.action_selected:
            return propose(state,o,Action.INCREMENT_QUANTITY,"increase quantity from zero to one only")
        if o.quantity==1 and o.focus=="quantity" and not o.action_selected and o.action_enabled:
            return propose(state,o,Action.FOCUS_CONFIRM,"focus exact Buy button without submitting")
        raise Rejected("unverified confirmation dialog state")
    except (Rejected,TypeError,AttributeError,ValueError) as exc:
        return stop(state,str(exc))
