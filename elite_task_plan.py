"""Offline-only strict task planner and crash-safe simulator checkpoint.

No game input, market networking, live execution API or automatic retry.
A task is explicit JSON; evidence must be supplied by an offline simulator.
"""
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Optional
from contextlib import contextmanager
import hashlib
import json
import math
import os
import re
import tempfile
from trade_validation_lab import Fill, Plan, Quote, Rejected, Replay, State, plan_trade, validate_state


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def obj(value, keys):
    require(type(value) is dict and set(value) == set(keys), "unknown or missing fields")
    return value


def number(value, name, minimum=1, maximum=10**14):
    require(type(value) is int and minimum <= value <= maximum, "invalid " + name)
    return value


def label(value):
    require(type(value) is str and value.strip() == value and 0 < len(value) <= 120
            and not any(ord(ch)<32 for ch in value), "invalid system/station name")
    return value


def strict_loads(raw):
    def pairs(values):
        result = {}
        for key, value in values:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result
    def constant(value):
        raise Rejected("non-finite JSON value")
    try:
        require(type(raw) is str and len(raw) <= 1000000, "oversized JSON")
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, TypeError) as exc:
        raise Rejected("invalid JSON: " + str(exc)) from exc


@dataclass(frozen=True)
class Stage:
    kind: str
    system: str
    station: Optional[str] = None
    market: Optional[int] = None
    commodity: Optional[str] = None
    amount: Optional[int] = None
    unit_price: Optional[int] = None
    budget: Optional[int] = None


@dataclass(frozen=True)
class Task:
    stages: tuple[Stage, ...]
    cycles: int
    max_seconds: int
    max_age: int
    min_fuel: int
    credit_reserve: int
    digest: str

    @property
    def total(self):
        return len(self.stages) * self.cycles

    def stage(self, index):
        require(0 <= index < self.total, "stage outside task")
        return self.stages[index % len(self.stages)]


def parse_task(raw):
    d = obj(strict_loads(raw), ["version","stages","stop"])
    number(d["version"],"version",1,1)
    stop = obj(d["stop"], ["cycles","max_seconds","max_age","min_fuel","credit_reserve"])
    cycles = number(stop["cycles"],"cycles",1,20)
    duration = number(stop["max_seconds"],"max_seconds",1,86400)
    max_age = number(stop["max_age"],"max_age",1,60)
    fuel = number(stop["min_fuel"],"min_fuel",1,1000)
    reserve = number(stop["credit_reserve"],"credit_reserve",0)
    require(type(d["stages"]) is list and 0 < len(d["stages"]) <= 64
            and len(d["stages"])*cycles <= 128, "invalid stage count")
    result = []
    system = station = market = None
    docked = False
    known = {}
    first_dock = last_dock = None
    traded = False
    for raw_stage in d["stages"]:
        require(type(raw_stage) is dict and type(raw_stage.get("kind")) is str,"invalid stage")
        kind = raw_stage["kind"]
        keys = ["kind","system"]
        if kind != "fly_to_system":
            keys += ["station","market"]
        if kind in ("buy","sell"):
            keys += ["commodity","amount","unit_price"]
        if kind == "buy":
            keys += ["budget"]
        require(kind in ("fly_to_system","fly_to_station","dock","buy","sell"), "unknown stage")
        s = obj(raw_stage,keys)
        sys = label(s["system"])
        if kind == "fly_to_system":
            system, station, market, docked = sys,None,None,False
            result.append(Stage(kind, sys))
            continue
        stn, mid = label(s["station"]), number(s["market"],"market")
        require(system == sys, "station/trade lacks explicit matching system stage")
        require(mid not in known or known[mid] == (sys,stn), "market names conflict")
        require((sys,stn) not in known.values() or known.get(mid)==(sys,stn), "station market IDs conflict")
        known[mid]=(sys,stn)
        if kind == "fly_to_station":
            station, market, docked = stn,mid,False
            result.append(Stage(kind,sys,stn,mid))
        elif kind == "dock":
            require((station,market)==(stn,mid),"dock without matching station stage")
            docked=True
            first_dock = first_dock or (sys,stn,mid)
            last_dock = (sys,stn,mid)
            result.append(Stage(kind,sys,stn,mid))
        else:
            require(docked and (station,market)==(stn,mid),"trade without matching dock stage")
            item = s["commodity"]
            require(type(item) is str and re.fullmatch(r"[a-z0-9_]{1,60}",item) is not None, "canonical commodity required")
            qty = number(s["amount"],"amount",1,10000)
            price = number(s["unit_price"],"price")
            budget = number(s["budget"],"budget") if kind=="buy" else None
            if budget is not None:
                require(qty*price <= budget, "buy budget does not cover exact limit quantity")
            result.append(Stage(kind,sys,stn,mid,item,qty,price,budget))
            traded=True
    if cycles > 1:
        require(traded and first_dock is not None and first_dock == last_dock and docked,
                "repeating route must explicitly close at its first dock")
    digest = hashlib.sha256(json.dumps(d,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()
    return Task(tuple(result),cycles,duration,max_age,fuel,reserve,digest)


@dataclass(frozen=True)
class Observation:
    state: State
    system: str
    station: Optional[str]
    fuel: float


@dataclass(frozen=True)
class Pending:
    before_time: int
    before: dict
    trade: bool


@dataclass(frozen=True)
class Checkpoint:
    digest: str
    started: int
    index: int = 0
    revision: int = 0
    status: str = "ready"
    pending: Optional[Pending] = None
    seen: tuple[str,...] = ()
    detail: str = ""


def validate_observation(task, observation, now):
    state = observation.state
    validate_state(state)
    require(0 <= now-state.time <= task.max_age,"stale observation")
    require(type(observation.fuel) in (float,int) and math.isfinite(observation.fuel)
            and observation.fuel >= task.min_fuel,"fuel below stop limit")
    require(state.credits >= task.credit_reserve,"credit reserve breached")
    require(not state.docked or observation.station is not None,"docked without named station")


def new_checkpoint(task, now):
    return Checkpoint(task.digest,number(now,"start",0))


def validate_checkpoint(task, cp, now, status):
    require(cp.digest==task.digest and cp.status==status and 0<=cp.index<task.total,
            "checkpoint/task mismatch or not ready")
    require(cp.started<=now<=cp.started+task.max_seconds,"task timeout")


def begin(task, cp, obs, now, quote=None):
    """Pure authorization for ONE simulator stage. Persist before action."""
    validate_checkpoint(task,cp,now,"ready")
    validate_observation(task,obs,now)
    stage=task.stage(cp.index)
    state=obs.state
    trade=stage.kind in ("buy","sell")
    if stage.kind=="fly_to_station":
        require(obs.system==stage.system,"wrong system before station flight")
    elif stage.kind=="dock":
        require((obs.system,obs.station)==(stage.system,stage.station),"wrong station before docking")
    elif trade:
        require((obs.system,obs.station,state.market,state.docked)==
                (stage.system,stage.station,stage.market,True),"not docked at exact market")
        require(isinstance(quote,Quote) and (quote.market,quote.item)==(stage.market,stage.commodity),
                "missing or wrong local commodity quote")
        order=plan_trade(state,quote,stage.kind,stage.amount,stage.unit_price,now,
                         max_age=task.max_age,reserve=task.credit_reserve)
        require(order.quantity==stage.amount,"cannot safely fill exact amount")
    else:
        require(quote is None,"unexpected quote")
    # Snapshot is copied to data so future mutable cargo cannot alter evidence.
    pending=Pending(state.time,asdict(state),trade)
    return replace(cp,status="issued",pending=pending,revision=cp.revision+1)


def block(cp, detail):
    require(cp.status=="issued","can block only an issued uncertain stage")
    return replace(cp,status="blocked",detail=str(detail)[:500],revision=cp.revision+1)


def confirm(task, cp, obs, now, fill=None):
    """Confirm simulated effect or persist BLOCKED. No partial-fill retry."""
    require(cp.digest==task.digest and cp.status=="issued" and cp.pending is not None
            and 0<=cp.index<task.total,"no matching pending stage")
    try:
        validate_checkpoint(task,cp,now,"issued")
        validate_observation(task,obs,now)
        stage=task.stage(cp.index)
        require(obs.state.time > cp.pending.before_time,"no newer observation")
        require(obs.system==stage.system,"wrong destination system")
        seen=cp.seen
        if stage.kind!="fly_to_system":
            require(obs.station==stage.station,"wrong destination station")
        if stage.kind=="dock" or cp.pending.trade:
            require(obs.state.docked and obs.state.market==stage.market,"dock/market not confirmed")
        if cp.pending.trade:
            require(isinstance(fill,Fill),"missing transaction event")
            require(fill.quantity==stage.amount,"partial/incorrect fill; stop")
            before=State(**cp.pending.before)
            order=Plan(stage.kind,stage.market,stage.commodity,stage.amount,stage.unit_price,before,False)
            replay=Replay(set(cp.seen))
            replay.reconcile(order,fill,obs.state)
            seen=tuple(sorted(replay.seen))
        else:
            require(fill is None,"unexpected trade on navigation stage")
        index=cp.index+1
        return replace(cp,index=index,status="completed" if index==task.total else "ready",
                       pending=None,seen=seen,revision=cp.revision+1)
    except Rejected as exc:
        return block(cp,exc)


class CheckpointStore:
    """Atomic replacement, simulator single-writer lease; stale lock fails closed.

    Never deletes or overwrites an unrelated existing checkpoint, and a crash
    leaving an 'issued' checkpoint cannot authorize a second action.
    """
    def __init__(self,path,task):
        self.path=Path(path)
        self.lock=self.path.with_name(self.path.name+".lock")
        self.task=task

    @contextmanager
    def lease(self):
        try:
            fd=os.open(self.lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
        except FileExistsError as exc:
            raise Rejected("checkpoint busy; inspect stale lock") from exc
        try:
            yield
        finally:
            os.close(fd)
            self.lock.unlink()

    def load(self):
        try:
            d=obj(strict_loads(self.path.read_text(encoding="utf-8")),
                  ["digest","started","index","revision","status","pending","seen","detail"])
            p=d["pending"]
            if p is not None:
                p=Pending(**obj(p,["before_time","before","trade"]))
            require(type(d["seen"]) is list and all(type(x) is str and x for x in d["seen"])
                    and len(set(d["seen"]))==len(d["seen"]),"invalid event ledger")
            if p is not None:
                obj(p.before,["time","market","docked","capacity","credits","cargo"])
                require(type(p.before_time) is int and p.before_time==p.before["time"]
                        and type(p.trade) is bool,"invalid pending evidence")
                require(type(p.before["cargo"]) is dict and all(type(k) is str and type(v) is int
                        for k,v in p.before["cargo"].items()),"invalid pending cargo")
                validate_state(State(**p.before))
            cp=Checkpoint(**{**d,"pending":p,"seen":tuple(d["seen"])})
            require(cp.digest==self.task.digest and type(cp.index) is int
                    and 0<=cp.index<=self.task.total and type(cp.revision) is int and cp.revision>=0
                    and cp.status in ("ready","issued","blocked","completed")
                    and (cp.pending is not None)==(cp.status in ("issued","blocked"))
                    and (cp.index==self.task.total)==(cp.status=="completed"),"invalid checkpoint")
            return cp
        except (OSError,ValueError,TypeError) as exc:
            raise Rejected("cannot load checkpoint") from exc

    def _write(self,cp):
        tmp=None
        try:
            with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=self.path.parent,
                                             delete=False) as file:
                tmp=Path(file.name)
                json.dump(asdict(cp),file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp,self.path)
        finally:
            if tmp and tmp.exists():
                tmp.unlink()

    def create(self,now):
        with self.lease():
            require(not self.path.exists(),"checkpoint already exists")
            cp=new_checkpoint(self.task,now)
            self._write(cp)
            return cp

    def issue(self,expected,obs,now,quote=None):
        with self.lease():
            actual=self.load()
            require(actual==expected,"stale checkpoint revision")
            cp=begin(self.task,actual,obs,now,quote)
            self._write(cp)
            return cp

    def record(self,expected,obs,now,fill=None):
        with self.lease():
            actual=self.load()
            require(actual==expected,"stale checkpoint revision")
            cp=confirm(self.task,actual,obs,now,fill)
            self._write(cp)
            return cp
