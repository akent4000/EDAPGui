import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from dataclasses import replace
from elite_task_plan import *


H=("Anandini","Hennepin Terminal",3226702336)
V=("Pegasi Sector ID-G a12-3","Havilland's Inheritance",4262249475)


def fly(where):
    s,n,m=where
    return [{"kind":"fly_to_system","system":s},
            {"kind":"fly_to_station","system":s,"station":n,"market":m},
            {"kind":"dock","system":s,"station":n,"market":m}]


def trade(where,kind,item,price):
    s,n,m=where
    d={"kind":kind,"system":s,"station":n,"market":m,"commodity":item,"amount":784,"unit_price":price}
    if kind=="buy": d["budget"]=784*price
    return d


def fixture(cycles=1):
    return {"version":1,"stop":{"cycles":cycles,"max_seconds":1200,"max_age":15,
                                "min_fuel":8,"credit_reserve":1_000_000},
            "stages": fly(H)+[trade(H,"buy","waterpurifiers",212)] +
                      fly(V)+[trade(V,"sell","waterpurifiers",811),trade(V,"buy","silver",4194)] +
                      fly(H)+[trade(H,"sell","silver",47646)]}


def simulate(task,store):
    """Synthetic dry run only. No live game or market APIs."""
    cp=store.create(100)
    t=100; balance=184940864; cargo={}; sys,station,market=H; docked=True
    for index in range(task.total):
        stage=task.stage(index)
        state=State(t,market,docked,784,balance,dict(cargo))
        obs=Observation(state,sys,station,50)
        quote=None
        if stage.kind in ("buy","sell"):
            side=stage.kind
            quote=Quote(stage.market,stage.commodity,t,
                        buy=stage.unit_price if side=="buy" else 0,
                        sell=stage.unit_price if side=="sell" else 0,
                        stock=784,demand=1)
        cp=store.issue(cp,obs,t,quote)
        t+=2
        fill=None
        if stage.kind=="fly_to_system":
            sys=stage.system; station=None; market=0; docked=False
        elif stage.kind=="fly_to_station":
            station=stage.station; market=stage.market
        elif stage.kind=="dock":
            docked=True
        else:
            total=stage.amount*stage.unit_price
            sign=1 if stage.kind=="buy" else -1
            cargo[stage.commodity]=cargo.get(stage.commodity,0)+sign*stage.amount
            price_cost=212 if stage.commodity=="waterpurifiers" else 4194
            wage=stage.amount*(stage.unit_price-price_cost)*12//100 if sign==-1 else 0
            balance-=sign*total+wage
            fill=Fill("sim-"+str(index),t-1,stage.kind,stage.market,stage.commodity,
                      stage.amount,stage.unit_price,total,wage)
        obs=Observation(State(t,market,docked,784,balance,dict(cargo)),sys,station,50)
        cp=store.record(cp,obs,t,fill)
        assert cp.status in ("ready","completed"),cp
    return cp,balance


class TaskTests(unittest.TestCase):
    def task(self): return parse_task(json.dumps(fixture()))

    def test_strict_schema(self):
        cases=[]
        for key,value in (("x",1),("stages",[]),("version",True)):
            d=fixture(); d[key]=value; cases.append(d)
        d=fixture(); d["stages"][3]["amount"]=True; cases.append(d)
        d=fixture(); d["stages"][3]["budget"]=1; cases.append(d)
        d=fixture(); d["stages"][3]["commodity"]="Silver?"; cases.append(d)
        for d in cases:
            with self.assertRaises(Rejected): parse_task(json.dumps(d))
        with self.assertRaises(Rejected): parse_task('{"version":1,"version":1}')
        with self.assertRaises(Rejected): parse_task('{"version":NaN}')

    def test_ambiguous_route_and_bounds(self):
        d=fixture(); d["stages"][2]["market"]=123
        with self.assertRaises(Rejected): parse_task(json.dumps(d))
        d=fixture(2); del d["stages"][-4:]
        with self.assertRaises(Rejected): parse_task(json.dumps(d))
        with self.assertRaises(Rejected): parse_task(json.dumps(fixture(100)))

    def test_dry_run_2_cycles(self):
        with TemporaryDirectory() as td:
            task=parse_task(json.dumps(fixture(2)))
            cp,balance=simulate(task,CheckpointStore(Path(td)/"cp.json",task))
            self.assertEqual(cp.status,"completed")
            self.assertEqual(cp.index,26)
            # Expenses omitted in synthetic dry run; 12% NPC wages included.
            self.assertEqual(balance,184940864+2*(34535984-4144317))
            self.assertEqual(len(cp.seen),8)

    def test_crash_after_issue_no_reissue(self):
        with TemporaryDirectory() as td:
            task=self.task()
            store=CheckpointStore(Path(td)/"cp.json",task)
            cp=store.create(100)
            obs=Observation(State(100,H[2],True,784,10000000,{}),H[0],H[1],50)
            issued=store.issue(cp,obs,100)
            restarted=CheckpointStore(store.path,task)
            self.assertEqual(restarted.load(),issued)
            with self.assertRaises(Rejected): restarted.issue(issued,obs,100)
            with self.assertRaises(Rejected): restarted.issue(cp,obs,100)

    def test_synthetic_stale_and_fuel_stop(self):
        task=self.task(); cp=new_checkpoint(task,100)
        obs=Observation(State(100,H[2],True,784,10000000,{}),H[0],H[1],50)
        with self.assertRaises(Rejected): begin(task,cp,obs,116)
        with self.assertRaises(Rejected): begin(task,cp,replace(obs,fuel=1),100)

    def test_exact_quantity_and_market_quote_required(self):
        task=self.task(); cp=replace(new_checkpoint(task,100),index=3)
        obs=Observation(State(100,H[2],True,784,10000000,{}),H[0],H[1],50)
        q=Quote(H[2],"waterpurifiers",100,buy=212,stock=784)
        for bad in (replace(q,stock=783),replace(q,source="inara"),replace(q,time=50),replace(q,market=1)):
            with self.assertRaises(Rejected): begin(task,cp,obs,100,bad)
        self.assertEqual(begin(task,cp,obs,100,q).status,"issued")

    def test_credit_reserve_and_duplicate_event_blocks(self):
        task=self.task(); cp=replace(new_checkpoint(task,100),index=3,seen=("sim",))
        obs=Observation(State(100,H[2],True,784,10000000,{}),H[0],H[1],50)
        q=Quote(H[2],"waterpurifiers",100,buy=212,stock=784)
        with self.assertRaises(Rejected):
            begin(task,cp,replace(obs,state=replace(obs.state,credits=1000001)),100,q)
        cp=begin(task,cp,obs,100,q)
        after=replace(obs,state=State(102,H[2],True,784,10000000-784*212,{"waterpurifiers":784}))
        fill=Fill("sim",101,"buy",H[2],"waterpurifiers",784,212,784*212)
        blocked=confirm(task,cp,after,102,fill)
        self.assertEqual(blocked.status,"blocked")
        self.assertIn("duplicate",blocked.detail)

    def test_partial_fill_blocks(self):
        task=self.task(); cp=replace(new_checkpoint(task,100),index=3)
        obs=Observation(State(100,H[2],True,784,10000000,{}),H[0],H[1],50)
        q=Quote(H[2],"waterpurifiers",100,buy=212,stock=784)
        cp=begin(task,cp,obs,100,q)
        after=replace(obs,state=State(102,H[2],True,784,10000000-212,{"waterpurifiers":1}))
        fill=Fill("sim",101,"buy",H[2],"waterpurifiers",1,212,212)
        blocked=confirm(task,cp,after,102,fill)
        self.assertEqual(blocked.status,"blocked")
        with self.assertRaises(Rejected): begin(task,blocked,after,102,q)


if __name__=="__main__":
    unittest.main()
