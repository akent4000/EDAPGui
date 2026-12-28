"""Pure audit gate for routine Elite Dangerous ship servicing after docking.
No IO, keyboard, purchasing or game control. Only RefuelAll, RepairAll,
BuyAmmo. Vehicle purchases, cargo, modules and ARX never allowed.
"""
from dataclasses import dataclass
from enum import Enum
import math
from docking_validation_lab import normalized,Station
from docking_evidence_adapter import Cursor

EVENT={"refuel":"RefuelAll","repair":"RepairAll","restock":"BuyAmmo"}
ORDER=tuple(EVENT)
class Phase(str,Enum):
    READY="ready"; WAIT_EVENT="wait_event"; WAIT_BALANCE="wait_balance"; COMPLETE="complete"; FAILED="failed"
@dataclass(frozen=True)
class ServiceEvidence:
    system:str
    station:str
    market_id:int
    docked:bool
    foreground:bool
    cockpit_service_focus:bool
    action:str
    label:str
    expected_label:str
    label_verified:bool
    selected:bool
    enabled:bool
    displayed_cost:int|None
    cost_verified:bool
    balance:int
    captured_at:float
    already_full_verified:bool=False
class ServiceGate:
    def __init__(self,station:Station,initial_balance:int,tail:Cursor,*,budget=100_000,timeout=10,allow_verified_repair_rounding=False):
        if type(initial_balance) is not int or initial_balance<0 or type(budget) is not int or not 0<=budget<=initial_balance or not tail.generation or type(tail.sequence) is not int or tail.sequence<0:raise ValueError("invalid service session")
        self.station=station;self.initial_balance=self.balance=initial_balance;self.cursor=tail;self.budget=budget;self.timeout=timeout
        self.phase=Phase.READY;self.reason="";self.index=0;self.total=0;self.actual_total=0;self.allow_verified_repair_rounding=allow_verified_repair_rounding is True;self.current_cost=None;self.deadline=None;self.last_now=None;self.results={}
    @classmethod
    def after_docked(cls,station,system_address,docked_event,docked_cursor,initial_balance,**kwargs):
        """Start at an exact fresh Docked checkpoint, with station services
        actually advertised by that event. Feed all subsequent records in order.
        Native docked event identity, not just a generic docked flag, is required.
        """
        d=docked_event
        if (not isinstance(d,dict) or d.get("event")!="Docked"
                or normalized(d.get("StarSystem",""))!=normalized(station.system)
                or d.get("SystemAddress")!=system_address
                or normalized(d.get("StationName",""))!=normalized(station.name)
                or d.get("MarketID")!=station.market_id or d.get("Taxi") is not False
                or d.get("Multicrew") is not False
                or not isinstance(d.get("StationServices"),list)
                or not {"refuel","repair","rearm"}.issubset(d["StationServices"])):
            raise ValueError("exact Docked checkpoint or services unverified")
        return cls(station,initial_balance,docked_cursor,**kwargs)
    def fail(self,reason):
        if self.phase not in (Phase.COMPLETE,Phase.FAILED):self.phase,self.reason=Phase.FAILED,reason
        return False
    def _time(self,now):
        if not math.isfinite(now) or (self.last_now is not None and now<self.last_now):return self.fail("invalid_monotonic_clock")
        self.last_now=now
        if self.deadline is not None and now>=self.deadline:return self.fail("service_confirmation_timeout")
        return self.phase not in (Phase.COMPLETE,Phase.FAILED)
    def _finish(self,action,cost,skipped=False,debit=None):
        self.results[action]={"cost":cost,"actual_debit":cost if debit is None else debit,"already_full":skipped};self.index+=1;self.deadline=None;self.current_cost=None
        self.phase=Phase.COMPLETE if self.index==len(ORDER) else Phase.READY
    def begin(self,e:ServiceEvidence,tail:Cursor,now:float):
        """One action token only when an exact nonzero bounded price and
        service label verified; confirmed already-full no-op emits no token."""
        if self.phase!=Phase.READY or not self._time(now):return False
        if tail!=self.cursor:return self.fail("unread_journal")
        if not math.isfinite(e.captured_at) or not 0<=now-e.captured_at<=2:return self.fail("stale_evidence")
        if (not e.docked or not e.foreground or not e.cockpit_service_focus or e.market_id!=self.station.market_id or normalized(e.system)!=normalized(self.station.system) or normalized(e.station)!=normalized(self.station.name)):return self.fail("wrong_station_or_focus")
        action=ORDER[self.index]
        if (e.action!=action or not e.label_verified or not e.expected_label.strip() or normalized(e.label)!=normalized(e.expected_label) or not e.selected or not e.cost_verified or type(e.displayed_cost) is not int or e.displayed_cost<0 or e.balance!=self.balance):return self.fail("service_evidence_unverified")
        if not e.enabled and e.displayed_cost==0 and e.already_full_verified:self._finish(action,0,True);return False
        if not e.enabled or e.displayed_cost<=0:return self.fail("service_unavailable_or_ambiguous")
        if self.total+e.displayed_cost>self.budget or e.displayed_cost>self.balance:return self.fail("service_budget_exceeded")
        self.current_cost=e.displayed_cost;self.phase=Phase.WAIT_EVENT;self.deadline=now+self.timeout;return True
    def event(self,cursor:Cursor,data:dict,now,foreground=True):
        if not self._time(now):return
        if not foreground:self.fail("foreground_lost");return
        if cursor.generation!=self.cursor.generation:self.fail("journal_rotated");return
        if type(cursor.sequence) is not int or cursor.sequence<0:self.fail("invalid_cursor");return
        if cursor.sequence<=self.cursor.sequence:return
        if cursor.sequence!=self.cursor.sequence+1:self.fail("journal_gap");return
        self.cursor=cursor
        if not isinstance(data,dict) or not isinstance(data.get("event"),str):self.fail("invalid_journal_event");return
        kind=data["event"]
        if kind in ("Undocked","SupercruiseEntry","FSDJump","Died","Shutdown","Docked"):
            self.fail("dock_session_changed");return
        if kind not in EVENT.values():
            if "Cost" in data or kind in ("MarketBuy","MarketSell","RestockVehicle","BuyDrones","ModuleBuy","ShipyardBuy"):self.fail("unexpected_transaction")
            return
        if self.phase!=Phase.WAIT_EVENT or kind!=EVENT[ORDER[self.index]]:self.fail("unexpected_or_duplicate_service");return
        cost=data.get("Cost")
        if type(cost) is not int or cost!=self.current_cost:self.fail("price_mismatch");return
        if kind=="RefuelAll" and (type(data.get("Amount")) not in (int,float) or not math.isfinite(data["Amount"]) or data["Amount"]<=0):self.fail("invalid_refuel_amount");return
        self.phase=Phase.WAIT_BALANCE
    def balance_observed(self,value,now,*,docked,foreground):
        if not self._time(now):return False
        if not docked or not foreground:return self.fail("dock_or_focus_lost")
        if self.phase!=Phase.WAIT_BALANCE:return False
        if type(value) is not int:return self.fail("invalid_balance")
        if value==self.balance:return False
        action=ORDER[self.index];cost=self.current_cost;debit=self.balance-value
        # Actual fixture: RepairAll Cost11022, Status balance fell by11021.
        # Default remains exact. Explicit caller opt-in accepts ONLY a one-credit
        # smaller debit on that verified event class; never an overcharge or
        # discrepancy for refuel/ammo. Budget always reserves full display/log
        # Cost, and actual debit is reported separately (not silently rounded).
        repair_rounding=(self.allow_verified_repair_rounding and action=="repair"
                         and cost>=2 and debit==cost-1)
        if debit!=cost and not repair_rounding:return self.fail("balance_mismatch")
        self.balance=value;self.total+=cost;self.actual_total+=debit
        self._finish(action,cost,debit=debit);return True
