"""Synthetic-only multi-cycle simulator. No game files, input, network, or runtime.

The only accepted input is a bounded count and a copy of this harness's own
virtual checkpoint. All observations, timestamps, markets, resources, events
and effects are invented. Pure validators are run only against these fixtures.
"""
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time

from EDAP_data import (FlagsInMainShip as MAIN, FlagsDocked as DOCK,
    FlagsSupercruise as SC, Flags2SupercruiseAssistActive as SCA,
    FlagsFsdCharging as CHARGE, FlagsFsdJump as JUMP, FlagsFsdCooldown as COOL,
    FlagsLandingGearDown as GEAR, FlagsFsdMassLocked as MASS)
from departure_task_runtime import (View, LaunchProof, DepartureProof,
    Phase as DeparturePhase, claim, observe)
from docking_evidence_adapter import LocaleEvidence, PanelObservation
from elite_task_plan import parse_task
from jump_runtime_adapter import Evidence as JumpEvidence, loadout_from_event
from jump_validation_lab import System, Observation as JumpObservation
from map_text_route_adapter import RouteResult, Phase as MapPhase
from multi_jump_sequence import AlignmentProof, ClearanceProof
from route_task_orchestrator import RouteTask, Resources, Phase as RoutePhase
from station_align_evidence import StationProof
from station_approach_sequence import FlightObservation
from station_service_validation import ServiceEvidence, ORDER, EVENT
from station_task_orchestrator import Observation as StationObservation
from synthetic_departure_handoff_review import (SCHEMA, SyntheticLineage,
    SyntheticCurrent, PreparedSample, ClaimedSample, ObservedSample, review_synthetic)
import trade_task_orchestrator as trade
from trade_snapshot_adapter import Batch, Cursor, Record, JournalState, update_context

SCHEMA_SIM = "edap.synthetic-multicycle.v1"
EPOCH = 946684800  # 2000-01-01 UTC, not an actual journal time
FILE = "Journal.synthetic-only.log"
SHIP = 7001
CAPACITY = 16
FUEL_CAPACITY = 16
START_CREDITS = 1000
ITEM = "synthetic_widget"
AMOUNT = 2
SNAPSHOT_MAX = 2_000_000
MAX_CYCLES = 8
FAULTS = ("duplicate_trade_receipt", "wrong_market_receipt", "unexpected_service",
          "wrong_undocked", "missing_trade_receipt")

@dataclass(frozen=True)
class Site:
    system: System
    name: str
    market: int
    body: int

WEST = Site(System("Synthetic West",80001), "Synthetic West Terminal",81001,11)
EAST = Site(System("Synthetic East",80002), "Synthetic East Terminal",81002,12)
SITES=(WEST,EAST)
LOADOUT_EVENT = dict(event="Loadout",Ship="type6",ShipID=SHIP,CargoCapacity=CAPACITY,
    FuelCapacity={"Main":FUEL_CAPACITY},Modules=[
        {"Slot":"FrameShiftDrive","Item":"int_hyperdrive_synthetic","MaxFuelPerJump":3},
        {"Slot":"Slot01","Item":"int_dockingcomputer_advanced","On":True,"Health":1}])
LOADOUT=loadout_from_event(LOADOUT_EVENT)
LOCALE=LocaleEvidence("en","Request Docking",True)

class SimulationStopped(RuntimeError):
    pass

def need(ok,reason):
    if not ok:
        raise SimulationStopped(str(reason))

def stamp(t):
    return datetime.fromtimestamp(EPOCH+t,timezone.utc).isoformat()

def js(v):
    return json.dumps(v,sort_keys=True,separators=(",",":"),allow_nan=False)

def digest(v):
    return hashlib.sha256(js(v).encode()).hexdigest()

def _record_json_fields(record):
    # Synthetic single-threaded journal records are primitive values. Call only
    # immediately inside snapshot/report's synchronous detached JSON boundary.
    return {"file":record.file,"offset":record.offset,"sequence":record.sequence,"data":record.data}


def wire(v):
    # JSON-normalized exact comparison of generated artificial records, no
    # mutable dataclass retained in the public report.
    return json.loads(js(v))

def sys_fields(s):
    return dict(StarSystem=s.name,SystemAddress=s.address)

class VirtualJournal:
    def __init__(self):
        self.cursor=Cursor(FILE)
        self.records=[]
        self.cursors=[self.cursor]
    def add(self,t,event,**fields):
        d=dict(timestamp=stamp(t),event=event,**fields)
        c=self.cursor
        rec=Record(FILE,c.offset,c.sequence+1,d)
        self.records.append(rec)
        # Exact byte-length offsets and deterministic chained synthetic anchor.
        off=c.offset+len((js(d)+"\n").encode())
        self.cursor=Cursor(FILE,off,rec.sequence,digest([c.anchor,d]))
        self.cursors.append(self.cursor)
        return rec
    def tail(self,c):
        need(c.file==FILE and 0<=c.sequence<=self.cursor.sequence,"invalid synthetic cursor")
        need(c==self.cursors[c.sequence],"synthetic journal cursor mismatch")
        return Batch(tuple(self.records[c.sequence:]),self.cursor)
    def full(self):
        return self.tail(Cursor(FILE))

def staged(site,side,price):
    info=dict(system=site.system.name,station=site.name,market=site.market)
    tx=dict(kind=side,**info,commodity=ITEM,amount=AMOUNT,unit_price=price)
    if side=="buy":tx["budget"]=AMOUNT*price
    return [dict(kind="fly_to_system",system=site.system.name),
           dict(kind="fly_to_station",**info),dict(kind="dock",**info),tx]

def segment_task(current_site, next_site, side):
    # Each RouteTask sees one complete segment plus the declared next segment
    # for its prepared-only departure contract. It cannot consume that result.
    price=100 if side=="buy" else 135
    next_side="sell" if side=="buy" else "buy"
    next_price=135 if side=="buy" else 100
    return parse_task(js(dict(version=1,stages=staged(current_site,side,price)+
        staged(next_site,next_side,next_price),
        stop=dict(cycles=1,max_seconds=360,max_age=2,min_fuel=4,credit_reserve=200))))

class Simulator:
    def __init__(self,cycles):
        need(type(cycles) is int and 1<=cycles<=MAX_CYCLES,"invalid cycle count")
        self.cycles=cycles
        self.t=0.0
        self.site=WEST
        self.credits=START_CREDITS
        self.fuel=FUEL_CAPACITY
        self.cargo=0
        self.journal=VirtualJournal()
        self.ledger=[]
        self.effects=[]
        self.completed_legs=0
        self.tokens=set()
        self.receipts=set()
        self.stage_seconds={}
        self.last_boundary=None
        self.stopped=None
        self.journal.add(0,"LoadGame",Ship="type6",ShipID=SHIP)
        self.journal.add(1,**LOADOUT_EVENT)
        self.journal.add(2,"Location",**sys_fields(WEST.system),Docked=False,Taxi=False,Multicrew=False)
        self.t=3.0
        route,target,raw=self.plot(WEST,EAST)
        self.next_boundary=self.boundary(WEST,EAST,route,target,raw)
        self.last_boundary=self.snapshot()
    @property
    def wall(self):
        return EPOCH+self.t
    def tick(self,n=1):
        need(0<n<=120,"invalid synthetic duration")
        self.t=round(self.t+n,4)
        return self.t
    def event(self,kind,**data):
        return self.journal.add(self.t,kind,**data)
    def plot(self,origin,dest):
        self.tick()
        route=self.event("NavRoute")
        self.tick()
        target=self.event("FSDTarget",Name=dest.system.name,SystemAddress=dest.system.address)
        return route,target,dict(event="NavRoute",timestamp=route.data["timestamp"],
             Route=[sys_fields(origin.system),sys_fields(dest.system)])
    def boundary(self,origin,dest,route,target,raw):
        return wire(dict(origin=sys_fields(origin.system),destination=sys_fields(dest.system),
            route_event=route.identity,target_event=target.identity,raw_route=raw,
            cursor=asdict(self.journal.cursor),time=self.t,credits=self.credits,
            cargo=self.cargo,fuel=self.fuel,ship=SHIP))
    def boundary_route(self,origin,dest):
        b=self.next_boundary
        need(b["origin"]==sys_fields(origin.system) and b["destination"]==sys_fields(dest.system)
            and b["cursor"]==asdict(self.journal.cursor) and b["time"]==self.t
            and b["credits"]==self.credits and b["cargo"]==self.cargo and b["fuel"]==self.fuel
            and b["ship"]==SHIP,"synthetic segment boundary state mismatch")
        route=tuple(System.from_event(x) for x in b["raw_route"]["Route"])
        need(route==(origin.system,dest.system),"synthetic route mismatch")
        recs={r.identity:r.data for r in self.journal.records}
        need(recs[b["route_event"]]["event"]=="NavRoute" and
            recs[b["route_event"]]["timestamp"]==b["raw_route"]["timestamp"] and
            recs[b["target_event"]]["event"]=="FSDTarget" and
            System.from_event(recs[b["target_event"]],"Name")==dest.system,
            "synthetic segment route receipt mismatch")
        return route
    def r(self,fuel=None):
        return Resources(self.t,self.credits,self.fuel if fuel is None else fuel,SHIP)
    def batch(self,a):
        return self.journal.tail(a.cursor)
    def note(self,stage,t0,receipt_ids=(),**extra):
        for rec in receipt_ids:
            need(any(r.identity==rec for r in self.journal.records),"unknown receipt")
        secs=round(self.t-t0,4)
        self.stage_seconds[stage]=round(self.stage_seconds.get(stage,0)+secs,4)
        payload=dict(leg=self.completed_legs+1,stage=stage,start=t0,end=self.t,
                     elapsed=secs,receipts=list(receipt_ids),
                     credits=self.credits,cargo=self.cargo,fuel=self.fuel,**extra)
        prev=self.ledger[-1]["hash"] if self.ledger else ""
        self.ledger.append(dict(payload=payload,previous=prev,hash=digest([prev,payload])))
    def jump_e(self,a,origin,dest,raw,flags=0):
        o=JumpObservation(origin,dest,raw,MAIN|flags,0,0,True,0.0,self.fuel,FUEL_CAPACITY)
        batch=self.journal.tail(a.cursor) if a.cursor else Batch((),self.journal.cursor)
        return JumpEvidence(o,batch,LOADOUT,0.,0.,0.,0.,True,dest is not None,self.wall,self.t)
    def navigation(self,a,dest):
        t0=self.t
        origin=self.site
        raw=self.boundary_route(origin,dest)
        e=self.jump_e(a,*raw,raw)
        need(a.begin(e,self.r(),self.t),a.reason)
        self.tick()
        tok=a.authorize_jump(self.jump_e(a,*raw,raw),self.r(),
            AlignmentProof(dest.system,self.t,True,True,"synthetic alignment"),self.t,
            mode="supervised_operator")
        need(tok is not None,a.reason)
        self.tick()
        need(a.observe_jump(tok,self.jump_e(a,*raw,raw,CHARGE),self.r(),self.t),a.reason)
        self.tick()
        self.event("StartJump",JumpType="Hyperspace",**sys_fields(dest.system),Taxi=False)
        need(a.observe_jump(tok,self.jump_e(a,*raw,raw,JUMP),self.r(),self.t),a.reason)
        self.tick()
        self.fuel-=1
        self.event("NavRouteClear")
        arrived=self.event("FSDJump",**sys_fields(dest.system),Taxi=False,Multicrew=False,
                           FuelUsed=1,FuelLevel=self.fuel)
        need(a.observe_jump(tok,self.jump_e(a,dest.system,None,(),COOL),self.r(),self.t),a.reason)
        self.tick()
        need(a.observe_jump(tok,self.jump_e(a,dest.system,None,()),self.r(),self.t),a.reason)
        self.tick()
        need(a.confirm_clearance(self.jump_e(a,dest.system,None,()),self.r(),
                 ClearanceProof(dest.system,self.t,True,False,"synthetic clearance"),self.t),a.reason)
        need(a.phase==RoutePhase.STATION_READY,"navigation not complete")
        self.site=dest
        self.note("navigation",t0,(arrived.identity,),route_index=a.index)
        return arrived
    def station_obs(self,signal,location,*,sc=True,sca=False,focus=0,docked=False):
        site=self.site
        flags=MAIN|(SC if sc else 0)|(DOCK if docked else 0)
        s=dict(Flags=flags,Flags2=SCA if sca else 0,GuiFocus=focus,Balance=self.credits,
            FuelMain=self.fuel,Destination_System=site.system.address,
            Destination_Name=site.name,Destination_Body=site.body)
        ship=dict(cur_star_system=site.system.name,status="docked" if docked else
            "in_supercruise" if sc else "in_space",has_supercruise_assist=True,
            has_adv_dock_comp=True)
        proof=StationProof(site.system,site.body,site.name,"StationONeilCylinder",
            signal.identity,signal.time,EPOCH,location.time)
        return StationObservation(FlightObservation(s,ship,self.t,True),site.system,proof,None)
    def station(self,a,arrived):
        t0=self.t
        self.tick()
        site=self.site
        signal=self.event("FSSSignalDiscovered",SignalName=site.name,IsStation=True)
        def ob(**kw):return self.station_obs(signal,arrived,**kw)
        def feed(**kw):
            need(a.observe_station(ob(**kw),self.r(),self.batch(a),self.t),a.reason)
        # Synthetic world supplies already active native SCA, never a UI command.
        need(a.enter_station(ob(sca=True),self.r(),self.batch(a),self.t),a.reason)
        self.tick(30)
        self.event("SupercruiseDestinationDrop",Type=site.name,Threat=0,MarketID=site.market)
        feed(sca=True)
        self.tick(3)
        self.event("SupercruiseExit",**sys_fields(site.system),Body=site.name,BodyID=site.body,
                   BodyType="Station",Taxi=False,Multicrew=False)
        feed(sc=False)
        self.tick()
        feed(sc=False)
        self.tick()
        panel=PanelObservation(["Contacts"],[site.name],["Request Docking"],["7.4 km"],
            site.name,self.t,self.t,self.t,True,True,True,1,1,.2,self.t)
        tok=a.authorize_docking(ob(sc=False,focus=2),self.r(),panel,self.t,batch=self.batch(a))
        need(tok is not None,a.reason)
        self.tick()
        self.event("DockingRequested",StationName=site.name,MarketID=site.market,StationType="Orbis")
        feed(sc=False)
        self.tick()
        self.event("DockingGranted",StationName=site.name,MarketID=site.market,StationType="Orbis",LandingPad=2)
        feed(sc=False)
        self.tick(20)
        dock=self.event("Docked",**sys_fields(site.system),StationName=site.name,MarketID=site.market,
            Taxi=False,Multicrew=False,StationType="Orbis",StationServices=["refuel","repair","rearm","commodities"])
        feed(sc=False,docked=True)
        self.note("station_and_dock",t0,(dock.identity,),route_index=a.index)
        return dock,ob,feed
    def service(self,a,ob,feed,fault):
        t0=self.t;site=self.site;receipts=[]
        for action,cost in zip(ORDER,(2,3,1)):
            self.tick()
            evidence=ServiceEvidence(site.system.name,site.name,site.market,True,True,True,
                action,action,action,True,True,True,cost,True,self.credits,self.t)
            token=a.authorize_service(ob(sc=False,docked=True),self.r(),evidence,self.t,batch=self.batch(a))
            need(token is not None,a.reason)
            self.tick()
            fields=dict(Cost=cost)
            if action=="refuel":fields["Amount"]=FUEL_CAPACITY-self.fuel
            if fault=="unexpected_service" and action=="refuel":
                self.event("BuyDrones",Cost=1)
            rec=self.event(EVENT[action],**fields);receipts.append(rec.identity)
            feed(sc=False,docked=True)
            self.credits-=cost
            if action=="refuel":self.fuel=FUEL_CAPACITY
            self.tick()
            feed(sc=False,docked=True)
        need(a.phase==RoutePhase.TRADE_READY and a.station.ready_for_next_stage,a.reason)
        self.note("services",t0,receipts,route_index=a.index)
    def status(self,focus=5,flags=MAIN|DOCK,*,target=None):
        d=dict(event="Status",timestamp=stamp(self.t),Flags=flags,Flags2=0,GuiFocus=focus,
               Balance=self.credits,Cargo=self.cargo,Fuel={"FuelMain":self.fuel})
        if target is not None:d["Destination"]=dict(Body=0,System=target.system.address,Name=target.system.name)
        return d
    def cargo_json(self):
        return dict(event="Cargo",timestamp=stamp(self.t),Vessel="Ship",Count=self.cargo,
           Inventory=[] if not self.cargo else [dict(Name=ITEM,Count=self.cargo,Stolen=0)])
    def market(self,a,dock,side,price,fault):
        t0=self.t;site=self.site
        self.tick()
        market=self.event("Market",MarketID=site.market,StationName=site.name,StarSystem=site.system.name)
        ctx=update_context(JournalState(),self.journal.records)
        mq=dict(market.data,Items=[dict(Name=ITEM,BuyPrice=price,SellPrice=price,Stock=100,Demand=100)])
        e=trade.Evidence(mq,self.status(),self.cargo_json(),ctx,self.journal.cursor,dock,market,
           trade.Preview("virtual-market-"+str(self.completed_legs),self.wall,site.market,side,ITEM,AMOUNT,price,price*AMOUNT,True,True))
        tok=a.authorize_trade(e,self.r(),self.batch(a),self.t,wall_time=self.wall,foreground=True)
        need(tok is not None,a.reason)
        need(tok.token not in self.tokens,"duplicate synthetic trade claim")
        self.tokens.add(tok.token)
        # One synthetic effect; never invoked again, even if its simulated
        # receipt is missing/contradictory. No external effect or callback.
        self.tick()
        self.credits+=(-1 if side=="buy" else 1)*price*AMOUNT
        self.cargo+=(1 if side=="buy" else -1)*AMOUNT
        self.effects.append(dict(leg=self.completed_legs+1,token=tok.token,
              side=side,amount=AMOUNT,credits=self.credits,cargo=self.cargo))
        fields=dict(MarketID=site.market+(1 if fault=="wrong_market_receipt" else 0),Type=ITEM,Count=AMOUNT)
        fields.update(BuyPrice=price,TotalCost=price*AMOUNT) if side=="buy" else fields.update(SellPrice=price,TotalSale=price*AMOUNT)
        kind="MarketBuy" if side=="buy" else "MarketSell"
        if fault!="missing_trade_receipt":
            rec=self.event(kind,**fields)
            if fault=="duplicate_trade_receipt":self.event(kind,**fields)
        else:
            # Expire the original claim; do not retry an uncertain effect.
            self.tick(21)
            rec=None
        verdict=a.observe_trade(tok.token,self.r(),self.batch(a),self.status(),self.cargo_json(),
                              self.t,wall_time=self.wall,foreground=True)
        need(verdict and a.phase==RoutePhase.DEPARTURE_READY,a.reason or "trade not committed")
        need(rec and a.trade_commits[-1]["task"]["event_id"]==rec.identity and rec.identity not in self.receipts,
             "duplicate/missing confirmed receipt")
        self.receipts.add(rec.identity)
        self.note("trade",t0,(rec.identity,),side=side,route_index=a.index)
    def departure(self,a,next_site,fault):
        t0=self.t
        route,target,raw=self.plot(self.site,next_site)
        rb,session=self.batch(a),self.journal.full()
        m=RouteResult(MapPhase.READY,"synthetic route",(self.site.system,next_site.system),
                      next_site.system,self.journal.cursor,route.identity,target.identity)
        def view(frame,flags):
            return View(self.t,frame,1,1,self.status(0,flags,target=next_site),self.site.system,SHIP,self.journal.cursor)
        v=view("virtual-prepared-"+str(self.completed_legs),MAIN|DOCK|GEAR|MASS)
        p=LaunchProof(v.frame_id,self.t,"Auto Launch","Auto Launch","native_auto_launch",
             True,True,True,True,"synthetic label")
        hand=a.prepare_departure(session,rb,m,raw,v,p,self.r(),self.t,wall_time=self.wall)
        need(hand is not None,a.reason)
        snapshot=a.checkpoint()
        prepared=PreparedSample(v,p,self.t,self.wall,hand.checkpoint)
        self.tick()
        v=view("virtual-claim-"+str(self.completed_legs),MAIN|DOCK|GEAR|MASS)
        p=replace(p,frame_id=v.frame_id,captured_at=self.t)
        cp=claim(hand.checkpoint,v,p,self.t,wall_time=self.wall)
        issued=ClaimedSample(v,p,self.t,self.wall,cp)
        observations=[]
        def sample(flags,mode,suffix,dt=1,undock=False):
            nonlocal cp,v
            self.tick(dt)
            if undock:
                self.event("Undocked",StationName=self.site.name,
                    MarketID=self.site.market+(1 if fault=="wrong_undocked" else 0),
                    Taxi=False,Multicrew=False)
            v=view("virtual-"+suffix+"-"+str(self.completed_legs),flags)
            b=self.journal.tail(cp.cursor)
            proof=DepartureProof(v.frame_id,self.t,mode,True,"synthetic proof",
                                  mode=="clear",mode=="clear")
            cp=observe(cp,v,b,proof,self.t,wall_time=self.wall)
            observations.append(ObservedSample(v,b,proof,self.t,self.wall,cp))
            need(cp.phase not in (DeparturePhase.UNCERTAIN,DeparturePhase.BLOCKED),cp.reason)
        sample(MAIN|DOCK|GEAR|MASS,"active","active")
        sample(MAIN|GEAR|MASS,"active","undocked",undock=True)
        sample(MAIN,"clear","clear1")
        sample(MAIN,"clear","clear2")
        need(cp.phase==DeparturePhase.COMPLETE,cp.reason)
        self.tick()
        current=SyntheticCurrent(view("virtual-current-"+str(self.completed_legs),MAIN),
             self.journal.full(),raw,self.r(),self.t,self.wall)
        lineage=SyntheticLineage(SCHEMA,session,prepared,issued,tuple(observations))
        review=review_synthetic(snapshot,a.task,hand,lineage,current)
        need(review.synthetic_completion_verified and review.synthetic_current_context_verified,review.reason)
        need(not any((review.durable_lineage_verified,review.live_context_verified,
                     review.authorization,review.automatic_resume,review.dispatch_available)),
                     "unexpected authority flag")
        need(a.checkpoint()==snapshot and a.phase==RoutePhase.DEPARTURE_PREPARED,
             "production route checkpoint unexpectedly changed")
        # Explicit simulator-only bridge. The observed terminal state is the
        # next segment's boundary, rather than resetting its resources/journal.
        self.next_boundary=self.boundary(self.site,next_site,route,target,raw)
        self.note("departure",t0,(cp.undocked_event,),route_index=a.index,
                   boundary="synthetic_only_new_route_instance")
    def leg(self,fault=None):
        need(self.stopped is None,"stopped simulation cannot be continued")
        need(self.completed_legs<2*self.cycles,"all synthetic legs complete")
        side="buy" if self.site==WEST else "sell"
        dest=EAST if self.site==WEST else WEST
        price=100 if side=="buy" else 135
        a=RouteTask(segment_task(dest,self.site,side),LOCALE,enable_trade=True,enable_departure=True)
        try:
            arrived=self.navigation(a,dest)
            dock,ob,feed=self.station(a,arrived)
            self.service(a,ob,feed,fault)
            self.market(a,dock,side,price,fault)
            self.departure(a,WEST if self.site==EAST else EAST,fault)
        except SimulationStopped as exc:
            self.stopped=dict(leg=self.completed_legs+1,phase=a.phase.value,
                reason=str(exc),unknown_requires_review=True)
            return False
        self.completed_legs+=1
        self.last_boundary=self.snapshot()
        return True
    def snapshot(self):
        """Canonical virtual completed-leg boundary, never a RouteTask restore."""
        payload=dict(schema=SCHEMA_SIM,cycles=self.cycles,completed_legs=self.completed_legs,
            state=dict(time=self.t,site=self.site.system.name,credits=self.credits,
                 cargo=self.cargo,fuel=self.fuel,ship=SHIP),
            journal=[_record_json_fields(x) for x in self.journal.records],cursor=asdict(self.journal.cursor),
            ledger=self.ledger,effects=self.effects,stage_seconds=self.stage_seconds,
            next_boundary=self.next_boundary,
            synthetic_only=True,authorizes_input=False,automatic_resume=False)
        return wire(dict(payload=payload,sha256=digest(payload)))
    def report(self):
        return wire(dict(schema=SCHEMA_SIM,synthetic_only=True,authorizes_input=False,
            automatic_resume=False,completed_legs=self.completed_legs,
            completed_cycles=self.completed_legs//2,requested_cycles=self.cycles,
            credits=self.credits,cargo=self.cargo,fuel=self.fuel,
            simulated_seconds=self.t,stage_seconds=self.stage_seconds,
            unique_effects=len({x["token"] for x in self.effects}),effect_count=len(self.effects),
            journal_records=self.journal.cursor.sequence,confirmed_trades=len(self.receipts),
            stopped=self.stopped,last_completed_boundary=None if self.stopped else self.last_boundary,
            current_journal=[_record_json_fields(x) for x in self.journal.records],current_effects=self.effects))

def resume_from_checkpoint(raw):
    """Only deterministic replay of this synthetic fixture's completed prefix.

    No restore of a real owner, task, camera or trade state. A malformed or
    internally changed boundary is refused even if its hash is recomputed.
    """
    need(type(raw) is str and len(raw)<=SNAPSHOT_MAX,"snapshot size invalid")
    try:
        def unique(pairs):
            obj={}
            for key,val in pairs:
                need(key not in obj,"duplicate checkpoint JSON key")
                obj[key]=val
            return obj
        def nonfinite(_):
            raise SimulationStopped("non-finite checkpoint JSON")
        v=json.loads(raw,object_pairs_hook=unique,parse_constant=nonfinite)
        need(type(v) is dict and set(v)=={"payload","sha256"},"snapshot envelope mismatch")
        p=v["payload"]
        need(type(p) is dict and p.get("schema")==SCHEMA_SIM and digest(p)==v["sha256"],
             "snapshot hash/schema mismatch")
        n=p.get("completed_legs")
        s=Simulator(p.get("cycles"))
        need(type(n) is int and 0<=n<=2*s.cycles,"invalid checkpoint leg")
        for _ in range(n):
            need(s.leg(),"verified synthetic prefix replay failed")
        need(s.snapshot()==v,"checkpoint is not exact completed synthetic prefix")
        return s
    except (ValueError,TypeError,KeyError,AttributeError) as exc:
        raise SimulationStopped("invalid checkpoint") from exc

def simulate(cycles=3,*,fault=None,fault_leg=1,stop_after=None,checkpoint_text=None):
    need(fault is None or fault in FAULTS,"invalid fault")
    s=Simulator(cycles) if checkpoint_text is None else resume_from_checkpoint(checkpoint_text)
    need(s.cycles==cycles,"cycle count differs from checkpoint")
    need(type(fault_leg) is int and 1<=fault_leg<=2*cycles,"invalid fault leg")
    stop=2*cycles if stop_after is None else stop_after
    need(type(stop) is int and s.completed_legs<=stop<=2*cycles,"invalid stopping boundary")
    need(fault is None or s.completed_legs<fault_leg<=stop,"fault leg not in this run")
    while s.completed_legs<stop:
        if not s.leg(fault if s.completed_legs+1==fault_leg else None):
            break
    return s.report()

def write_checkpoint(path,report):
    """Write exactly one new completed virtual boundary. Never overwrite.

    Flush/fsync the file before returning, but no claim of atomic filesystem
    commit/power-loss durability. A partial write is rejected by exact replay.
    """
    need(report["stopped"] is None and report["last_completed_boundary"] is not None,
         "cannot save a partial/uncertain run as a resume checkpoint")
    with Path(path).open("x",encoding="utf-8") as f:
        f.write(js(report["last_completed_boundary"])+"\n")
        f.flush()
        os.fsync(f.fileno())

def main():
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles",type=int,default=3)
    parser.add_argument("--stop-after-legs",type=int)
    parser.add_argument("--fault",choices=FAULTS)
    parser.add_argument("--fault-leg",type=int,default=1)
    parser.add_argument("--checkpoint",type=Path,help="new synthetic completed-boundary JSON file; never overwritten")
    parser.add_argument("--resume",type=Path,help="explicit synthetic checkpoint produced by this harness")
    args=parser.parse_args()
    start=time.perf_counter()
    try:
        raw=None
        if args.resume is not None:
            need(args.resume.stat().st_size<=SNAPSHOT_MAX,"snapshot too large")
            raw=args.resume.read_text(encoding="utf-8")
        r=simulate(args.cycles,fault=args.fault,fault_leg=args.fault_leg,
             stop_after=args.stop_after_legs,checkpoint_text=raw)
        # A stopped mid-leg run is not exportable as resumable.
        if args.checkpoint is not None:
            write_checkpoint(args.checkpoint,r)
        r.pop("last_completed_boundary");r.pop("current_journal");r.pop("current_effects")
        r["actual_harness_seconds"]=round(time.perf_counter()-start,6)
        print(js(r))
        return 2 if r["stopped"] else 0
    except (SimulationStopped,OSError) as exc:
        print(js(dict(error=str(exc),synthetic_only=True,authorizes_input=False,automatic_resume=False)))
        return 2

if __name__=="__main__":
    raise SystemExit(main())
