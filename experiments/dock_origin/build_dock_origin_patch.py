"""Read-only patch generator; creates exact isolated candidate modules and diff."""
from pathlib import Path
import difflib,ast,os
ROOT=Path(os.environ.get('EDAP_SOURCE_ROOT',Path.cwd())).resolve()
OUT=Path(__file__).resolve().parent
if OUT==ROOT: raise SystemExit("Refusing to overwrite source checkout")
def replace1(s,old,new):
    assert s.count(old)==1,old
    return s.replace(old,new,1)
def task_source(s):
    anchor='def parse_task(raw):\n    d = obj(strict_loads(raw), ["version","stages","stop"])'
    new='''@dataclass(frozen=True)
class DockOrigin:
    system: str
    system_address: int
    station: str
    market: int
    ship_id: int
    service_policy: str

@dataclass(frozen=True)
class DockOriginTask(Task):
    origin: DockOrigin

def parse_dock_origin_task(raw):
    """Explicit v2 one trade at already verified dock. NO implied flight/service."""
    d=obj(strict_loads(raw),["version","origin","stages","stop"])
    number(d["version"],"version",2,2)
    o=obj(d["origin"],["kind","system","system_address","station","market","ship_id","service_policy"])
    require(o["kind"]=="verified_dock" and o["service_policy"]=="trade_only_no_service_claim",
            "explicit dock-origin policy required")
    origin=DockOrigin(label(o["system"]),number(o["system_address"],"system address",1,2**64-1),
        label(o["station"]),number(o["market"],"market"),number(o["ship_id"],"ship"),o["service_policy"])
    stop=obj(d["stop"],["cycles","max_seconds","max_age","min_fuel","credit_reserve"])
    number(stop["cycles"],"cycles",1,1)
    duration=number(stop["max_seconds"],"max_seconds",1,86400)
    max_age=number(stop["max_age"],"max_age",1,60)
    fuel=number(stop["min_fuel"],"min_fuel",1,1000)
    reserve=number(stop["credit_reserve"],"credit_reserve",0)
    require(type(d["stages"]) is list and len(d["stages"])==1,"one dock-origin trade only")
    v=d["stages"][0];require(type(v) is dict and v.get("kind") in ("buy","sell"),"dock-origin trade only")
    keys=["kind","system","station","market","commodity","amount","unit_price"]+(
        ["budget"] if v["kind"]=="buy" else [])
    obj(v,keys)
    require((label(v["system"]),label(v["station"]),number(v["market"],"market"))==
            (origin.system,origin.station,origin.market),"trade not at explicit dock origin")
    item=v["commodity"];require(type(item) is str and re.fullmatch(r"[a-z0-9_]{1,60}",item),"invalid commodity")
    qty=number(v["amount"],"amount",1,10000);price=number(v["unit_price"],"price")
    budget=number(v["budget"],"budget") if v["kind"]=="buy" else None
    require(budget is None or qty*price<=budget,"buy budget below limit")
    stage=Stage(v["kind"],origin.system,origin.station,origin.market,item,qty,price,budget)
    digest=hashlib.sha256(json.dumps(d,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()
    return DockOriginTask((stage,),1,duration,max_age,fuel,reserve,digest,origin)

def validate_dock_origin_task(task):
    require(type(task) is DockOriginTask and task.total==1 and task.cycles==1
            and type(task.origin) is DockOrigin and type(task.stages[0]) is Stage,"invalid dock-origin task")
    stage=asdict(task.stages[0])
    if stage["kind"]=="sell":require(stage["budget"] is None,"sale budget forbidden");stage.pop("budget")
    raw={"version":2,"origin":{"kind":"verified_dock",**asdict(task.origin)},"stages":[stage],
         "stop":{k:getattr(task,k) for k in ("cycles","max_seconds","max_age","min_fuel","credit_reserve")}}
    require(parse_dock_origin_task(json.dumps(raw))==task,"dock-origin task digest/schema mismatch")
    return task

def parse_task(raw):
    parsed=strict_loads(raw)
    if type(parsed) is dict and type(parsed.get("version")) is int and parsed["version"]==2:
        return parse_dock_origin_task(raw)
    d = obj(parsed, ["version","stages","stop"])'''
    return replace1(s,anchor,new)
def route_source(s):
    s=replace1(s,'from elite_task_plan import Task','from elite_task_plan import Task,DockOriginTask,validate_dock_origin_task')
    s=replace1(s,"    JUMP_READY='jump_ready'","    DOCK_ORIGIN_ADMISSION='dock_origin_admission'\n    JUMP_READY='jump_ready'")
    a="""        if not isinstance(task,Task) or task.total<3:raise ValueError('parsed route task required')
        first,station,dock=tuple(task.stage(i) for i in range(3))
        if (first.kind,station.kind,dock.kind)!=('fly_to_system','fly_to_station','dock') or not (first.system==station.system==dock.system and station.station==dock.station and station.market==dock.market):
            raise ValueError('supported segment: fly_to_system, fly_to_station, dock')"""
    b="""        self.dock_admission=None
        if type(task) is DockOriginTask:
            validate_dock_origin_task(task)
            if enable_trade is not True or enable_departure is not False:
                raise ValueError('dock-origin is explicit one trade only')
        else:
            if not isinstance(task,Task) or task.total<3:raise ValueError('parsed route task required')
            first,station,dock=tuple(task.stage(i) for i in range(3))
            if (first.kind,station.kind,dock.kind)!=('fly_to_system','fly_to_station','dock') or not (first.system==station.system==dock.system and station.station==dock.station and station.market==dock.market):
                raise ValueError('supported segment: fly_to_system, fly_to_station, dock')"""
    s=replace1(s,a,b)
    s=replace1(s,"        self.phase=Phase.JUMP_READY;self.reason='';", "        self.phase=Phase.DOCK_ORIGIN_ADMISSION if type(task) is DockOriginTask else Phase.JUMP_READY;self.reason='';")
    s=replace1(s,"'automatic_resume':False}\n\n    def stop", """'automatic_resume':False,
            **({'dock_origin':asdict(self.task.origin),'dock_admission':asdict(self.dock_admission) if self.dock_admission else None}
               if type(self.task) is DockOriginTask else {})}

    def trade_origin(self,owner):
        from dock_origin_admission import TradeOrigin,owner_digest
        if type(self.task) is DockOriginTask:
            p=self.dock_admission
            if (p is None or self.phase not in (Phase.TRADE_READY,Phase.TRADE_PENDING)
                    or p.owner_digest!=owner_digest(owner) or self.station is not None
                    or p.task_digest!=self.task.digest or p.stage_index!=self.index):
                return None
            return deepcopy(p.origin)
        if self.station is None or not self.station.ready_for_next_stage:return None
        a=self.station
        return TradeOrigin(a.target.system.name,a.target.system.address,a.target.station,a.market,
                           a._docked_cursor.generation,a._docked_cursor.sequence,deepcopy(a._docked_record),
                           'serviced_flight',None)

    def _accept_dock_admission(self,proof,loadout,resources,now,wall):
        # Called ONLY by the dedicated admission coordinator on an isolated
        # route copy after actual evidence validation and owner CAS preflight.
        from dock_origin_admission import DockAdmission
        if (type(self.task) is not DockOriginTask or self.phase!=Phase.DOCK_ORIGIN_ADMISSION
                or self.dock_admission is not None or type(proof) is not DockAdmission
                or proof.task_digest!=self.task.digest or proof.stage_index!=0
                or self.station is not None or self.started is not None):return False
        self.loadout=loadout
        if not self._time(now) or not self._resources(resources,now):return False
        self.cursor=proof.cursor;self.started=now;self.last_wall=wall
        self.dock_admission=deepcopy(proof);self.phase=Phase.TRADE_READY
        return True

    def stop""")
    s=replace1(s,"    def begin(self,e,r,now):\n", "    def begin(self,e,r,now):\n        if type(self.task) is DockOriginTask:return False\n")
    s=replace1(s,"        if self.phase!=Phase.TRADE_READY or not self._time(now):return None", "        if type(self.task) is DockOriginTask:return None # Registry/Bridge only\n        if self.phase!=Phase.TRADE_READY or not self._time(now):return None")
    s=replace1(s,"        if self.phase!=Phase.TRADE_PENDING or not self._time(now):return False", "        if type(self.task) is DockOriginTask:return False # Registry/Bridge only\n        if self.phase!=Phase.TRADE_PENDING or not self._time(now):return False")
    return s
def bridge_source(s):
    s=replace1(s,"and route.station is not None and route.station.ready_for_next_stage", "and route.trade_origin(owner) is not None")
    s=replace1(s,"""        require((self.order.system,self.order.station,self.order.market)==
                (route.station.target.system.name,route.station.target.station,route.station.market),
                'route trade stage is not exact completed station')""","""        origin=route.trade_origin(owner)
        require((self.order.system,self.order.station,self.order.market)==
                (origin.system,origin.station,origin.market),'route trade stage is not exact admitted station')
        self.trade_origin=origin
        if route.dock_admission is not None:
            require(route.dock_admission.admitted_revision==revision,'dock admission route revision mismatch')""")
    s=replace1(s,"and a.station.ready_for_next_stage and initial_order(a)==self.order,", "and a.trade_origin(self.owner)==self.trade_origin and initial_order(a)==self.order,")
    s=replace1(s,"(d.file,d.sequence)==(a.station._docked_cursor.generation,a.station._docked_cursor.sequence)\n                and d.data==a.station._docked_record", "(d.file,d.sequence)==(self.trade_origin.dock_file,self.trade_origin.dock_sequence)\n                and d.data==self.trade_origin.dock_record\n                and (self.trade_origin.dock_identity is None or d.identity==self.trade_origin.dock_identity)")
    s=replace1(s,"        d=e.dock_record\n", """        if a.dock_admission is not None:
            from dock_origin_admission import ALLOWED_AFTER_DOCK
            from trade_snapshot_adapter import state_from_snapshots
            p=a.dock_admission
            state=state_from_snapshots(e.status_json,e.cargo_json,e.context,wall,a.task.max_age)
            require((state.capacity,tuple(sorted(state.cargo.items())),state.credits,c.resources.fuel)==
                    (p.capacity,p.cargo_inventory,p.balance,p.fuel)
                    and all(rec.data.get('event') in ALLOWED_AFTER_DOCK for rec in batch.records),
                    'dock-origin admitted cargo/resources changed')
        d=e.dock_record
""")
    s=replace1(s,'''            if initial or self.ledger is None:
                require(s['active'] is None and r['last_reserved_revision']<self.revision,
                        'previous transaction unresolved or generation consumed')''','''            if initial or self.ledger is None:
                require(s['active'] is None and r['last_reserved_revision']<self.revision,
                        'previous transaction unresolved or generation consumed')
                if self.route.dock_admission is not None:
                    require(r['last_reserved_revision']==self.revision-1,
                            'verified dock admission generation not consumed')''')
    return s
def fence_source(s):
    anchor='''        if first:
            require(self.bridge is None,'one bridge per dedicated stage harness')'''
    replacement='''        admission=getattr(bridge.route,'dock_admission',None)
        if admission is not None:
            from dock_origin_admission import owner_digest
            require(admission.scope==self.scope and admission.owner_digest==owner_digest(self.owner),
                    'dock-origin admission owner/session/window scope mismatch')
        if first:
            require(self.bridge is None,'one bridge per dedicated stage harness')'''
    return replace1(s,anchor,replacement)
if __name__=='__main__':
    diffs=[]
    for name,fn in [('elite_task_plan.py',task_source),('route_task_orchestrator.py',route_source),
                    ('route_single_claim_candidate.py',bridge_source),('dedicated_route_fence.py',fence_source)]:
        src=(ROOT/name).read_text(encoding='utf-8-sig');new=fn(src);ast.parse(new)
        (OUT/name).write_text(new,encoding='utf-8',newline='\n')
        diffs.extend(difflib.unified_diff(src.splitlines(keepends=True),new.splitlines(keepends=True),'a/'+name,'b/'+name))
    (OUT/'dock_origin.patch').write_text(''.join(diffs),encoding='utf-8',newline='\n')
