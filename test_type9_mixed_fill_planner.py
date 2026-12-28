import itertools,json,random,time,unittest
from datetime import datetime,timezone
from dataclasses import replace
from type9_mixed_fill_planner import *


def row(item,buy,sell,stock,demand):
    return {"Name":f"$"+item+"_name;","Name_Localised":item,
            "BuyPrice":buy,"SellPrice":sell,"Stock":stock,"Demand":demand}
def snapshot(ref,t,rows):
    iso=datetime.fromtimestamp(t,timezone.utc).isoformat()
    d={"event":"Market","timestamp":iso,"MarketID":ref.market,"StationName":ref.station,
       "StarSystem":ref.system,"Items":rows}
    r=Record("Journal.fixture.log",ref.market,1,{k:v for k,v in d.items() if k!="Items"})
    return snapshot_from_bytes(json.dumps(d).encode(),r,ref)


class OptimizerTests(unittest.TestCase):
    def setUp(self):
        # Historical source gold/silver amounts plus synthetic Gallite stock/price.
        # These are NOT fresh market prices. Destination quote values from
        # the recorded Witt snapshot are used with artificial timestamps.
        self.source=snapshot(HAV,1000,[row("gold",5025,0,262,0),row("silver",4194,0,742,0),
                                      row("gallite",2000,0,5000,0)])
        self.dest=snapshot(WITT,990,[row("gold",0,50634,0,1200474),row("silver",0,40208,0,377154),
                                     row("gallite",0,13230,0,1789526)])
        self.ship=State(1000,HAV.market,True,784,243149830,{})
    def plan(self,source=None,dest=None,ship=None,**limits):
        return propose(source or self.source,dest or self.dest,ship or self.ship,1000,
                       reserve=limits.pop("reserve",100_000_000),budget=limits.pop("budget",100_000_000),**limits)

    def test_exact_historical_shape_greedy_no_live_claim(self):
        p=self.plan()
        self.assertEqual(p.status,"projected_mixed_fill_only")
        self.assertEqual(p.algorithm,"margin_greedy_optimal_affordable")
        self.assertEqual([(l.item,l.amount) for l in p.lines],[("gold",262),("silver",522)])
        self.assertEqual((p.total_tons,p.total_cost,p.projected_revenue,p.projected_gross_margin),
                         (784,3505818,34254684,30748866))
        self.assertEqual(p.basket().source,HAV)
        self.assertEqual([o.amount for o in p.purchase_orders()],[262,522])
        self.assertEqual(len({o.order_id for o in p.purchase_orders()}),2)

    def test_gallite_fills_remaining_stock(self):
        s=replace(self.source,rows=tuple(replace(r,stock=0 if r.item=="gold" else 100)
                                         if r.item!="gallite" else r for r in self.source.rows))
        p=self.plan(source=s)
        self.assertEqual([(l.item,l.amount) for l in p.lines],[("silver",100),("gallite",684)])

    def test_destination_demand_cap(self):
        d=replace(self.dest,rows=tuple(replace(r,demand=1 if r.item=="gold" else 0)
                                      if r.item!="gallite" else r for r in self.dest.rows))
        p=self.plan(dest=d)
        self.assertEqual([(l.item,l.amount) for l in p.lines],[("gold",1),("gallite",783)])

    def test_exact_budget_beats_greedy(self):
        c=[Candidate("gold","gold",9,19,1,1,1),
           Candidate("silver","silver",5,14,2,2,2),
           Candidate("gallite","gallite",6,7,2,2,2)]
        algorithm,allocation=optimize(c,2,10)
        self.assertEqual(algorithm,"budget_bound_exact")
        self.assertEqual({a.item:q for a,q in allocation if q},{"silver":2})

    def test_random_small_exact_matches_bruteforce(self):
        rng=random.Random(67)
        for _ in range(120):
            c=[Candidate(item,item,rng.randint(1,20),0,rng.randint(1,5),10,10) for item in ALLOWED]
            c=[replace(x,sell=x.buy+rng.randint(1,25)) for x in c]
            cap=rng.randint(1,10);budget=rng.randint(1,100)
            _,actual=optimize(c,cap,budget)
            profit=sum(x.margin*q for x,q in actual)
            actual_cost=sum(x.buy*q for x,q in actual)
            self.assertLessEqual(actual_cost,budget)
            expected=max(sum(x.margin*q for x,q in zip(c,qs))
                         for qs in itertools.product(*(range(x.cap+1) for x in c))
                         if sum(qs)<=cap and sum(x.buy*q for x,q in zip(c,qs))<=budget)
            self.assertEqual(profit,expected)

    def test_stale_source_destination_and_wrong_current_station(self):
        for kwargs in ({"source":replace(self.source,observed_at=939)},
                       {"dest":replace(self.dest,observed_at=-1000)},
                       {"source":replace(self.source,market=WITT)},
                       {"ship":replace(self.ship,market=WITT)},
                       {"ship":replace(self.ship,time=939)}):
            with self.assertRaises(Rejected):self.plan(**kwargs)

    def test_reserve_and_existing_cargo_blocks(self):
        with self.assertRaises(Rejected):self.plan(reserve=243149830)
        with self.assertRaises(Rejected):self.plan(ship=replace(self.ship,cargo={"silver":1}))
        p=self.plan(budget=100000)
        self.assertLessEqual(p.total_cost,100000)
        self.assertGreaterEqual(p.projected_post_buy_balance,p.reserve)

    def test_identity_matching_and_duplicate_rows(self):
        d={"event":"Market","timestamp":datetime.fromtimestamp(1000,timezone.utc).isoformat(),
           "MarketID":HAV.market,"StationName":"wrong","StarSystem":HAV.system,"Items":[row("gold",1,2,3,4)]}
        r=Record("Journal.fixture.log",0,1,{k:v for k,v in d.items() if k!="Items"})
        with self.assertRaises(Rejected):snapshot_from_bytes(json.dumps(d).encode(),r,HAV)
        with self.assertRaises(Rejected):snapshot(HAV,1000,[row("gold",1,2,3,4),row("gold",1,2,3,4)])

    def test_readonly_current_source_fixture_and_wrong_market(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as td:
            p=Path(td)
            iso=datetime.fromtimestamp(1000,timezone.utc).isoformat()
            market={"event":"Market","timestamp":iso,"MarketID":HAV.market,"StationName":HAV.station,
                    "StarSystem":HAV.system,"Items":[row("gold",5025,0,262,0)]}
            dock={k:v for k,v in market.items() if k!="Items"}
            dock["event"]="Docked"
            events=[{"event":"LoadGame","timestamp":iso,"ShipID":6},
                    {"event":"Loadout","timestamp":iso,"ShipID":6,"CargoCapacity":784},dock,
                    {k:v for k,v in market.items() if k!="Items"}]
            (p/"Journal.fixture.01.log").write_text("".join(json.dumps(x)+"\n" for x in events),encoding="utf-8")
            (p/"Market.json").write_text(json.dumps(market),encoding="utf-8")
            (p/"Status.json").write_text(json.dumps({"event":"Status","timestamp":iso,"Flags":1,"Cargo":0,"Balance":243149830}),encoding="utf-8")
            (p/"Cargo.json").write_text(json.dumps({"event":"Cargo","timestamp":iso,"Vessel":"Ship","Count":0,"Inventory":[]}),encoding="utf-8")
            src,ship=capture_current_source(p,1000)
            self.assertEqual((src.market,ship.capacity,ship.credits),(HAV,784,243149830))
            market["MarketID"]=WITT.market
            (p/"Market.json").write_text(json.dumps(market),encoding="utf-8")
            with self.assertRaises(Rejected):capture_current_source(p,1000)

    def test_large_capacity_budget_bound_finite(self):
        c=[Candidate(item,item,buy,sell,784,784,784)
           for item,buy,sell in (("gold",5025,50634),("silver",4194,40208),("gallite",2000,13230))]
        t=time.perf_counter();a,p=optimize(c,784,2000000);elapsed=time.perf_counter()-t
        self.assertEqual(a,"budget_bound_exact")
        self.assertLessEqual(sum(x.buy*q for x,q in p),2000000)
        self.assertLessEqual(sum(q for _,q in p),784)
        print("bounded exact solve seconds",round(elapsed,4))


if __name__=="__main__":unittest.main()
