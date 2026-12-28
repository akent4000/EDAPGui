"""Synthetic offline tests; no game or network access."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from elite_task_plan import parse_task
from trade_route_planner import parse_inputs, plan, proposal_digest
from trade_validation_lab import Rejected

NOW = 10_000


def quote(item, buy, sell, stock, demand):
    return dict(commodity=item, buy=buy, sell=sell, stock=stock, demand=demand)


def market(mid, system, address, station, dwell, quotes, max_pad="L"):
    return dict(market=mid, system=system, system_address=address, station=station, max_pad=max_pad,
                observed_at=NOW, source="synthetic fixture", dwell_seconds=dwell, quotes=quotes)


def hop(a, aa, b, ba, mly=5000):
    return dict(from_system=a, from_address=aa, to_system=b, to_address=ba, distance_mly=mly)


def route(a, b, hops, travel, expenses, fuel):
    return dict(origin_market=a, destination_market=b, observed_at=NOW, source="synthetic fixture",
                verified=True, hops=hops, travel_seconds=travel,
                expenses_cr_upper=expenses, fuel_milli_tons_upper=fuel)


def fixture():
    # Entirely synthetic, NOT current market prices. All addresses & route estimates are fake.
    return dict(version=1, mode="fixture", as_of=NOW,
        ship=dict(observed_at=NOW, current_market=101, current_system_address=1001,
                  current_station="Dock A", docked=True, pad="L", cargo_capacity=100,
                  occupied=10, credits=1_000_000, reserve=100_000, laden_range_mly=10000,
                  fuel_milli_tons=12000, crew_profit_bps=1200),
        limits=dict(market_max_age=3600, path_max_age=3600, runtime_quote_max_age=15,
                    max_seconds=1200, min_fuel=8),
        markets=[market(101,"System A",1001,"Dock A",60,
                        [quote("waterpurifiers",100,80,100,10),quote("silver",2000,1900,10,60)]),
                 market(202,"System B",1002,"Dock B",90,
                        [quote("waterpurifiers",300,250,10,70),quote("silver",500,400,80,5)])],
        paths=[route(101,202,[hop("System A",1001,"System B",1002)],90,1000,1500),
               route(202,101,[hop("System B",1002,"System A",1001)],120,1500,2000)])


def run(d, top=5):
    return plan(parse_inputs(json.dumps(d)), top=top)


class PlannerTests(unittest.TestCase):
    def test_exact_costs_and_ranked_round_trip(self):
        r = run(fixture())
        self.assertEqual(r["status"],"fixture_proposals")
        self.assertEqual(r["authority"],"advisory_only_never_live_execution")
        one = r["best_one_way"]
        two = r["best_round_trip"]
        self.assertEqual(one["legs"][0]["amount"],70)
        self.assertEqual(one["legs"][0]["gross_profit_cr"],10500)
        self.assertEqual(one["legs"][0]["wages_upper_cr"],1260)
        self.assertEqual(one["estimated_net_profit_cr"],8240)
        self.assertEqual(one["estimated_seconds"],240)
        self.assertEqual(two["legs"][1]["commodity"],"silver")
        self.assertEqual(two["legs"][1]["amount"],60)
        self.assertEqual(two["legs"][1]["net_profit_cr"],72420)
        self.assertEqual(two["estimated_net_profit_cr"],80660)
        self.assertEqual(two["estimated_end_balance_cr"],1080660)
        self.assertEqual(two["estimated_seconds"],420)
        self.assertEqual(two["fuel_upper_milli_tons"],3500)
        self.assertEqual(two["estimated_net_profit_per_hour_cr_floor"],691371)
        self.assertEqual(r["ranked"][0]["kind"],"round_trip")
        for c in r["ranked"]:
            self.assertTrue(c["requires_fresh_local_revalidation"])
            t = parse_task(json.dumps(c["task"]))
            self.assertEqual(t.digest,c["task_digest"])
            self.assertEqual(t.cycles,1)
            self.assertEqual(c["proposal_digest"],proposal_digest(c))
            mutated=deepcopy(c);mutated["system_addresses"]["System B"]=999
            self.assertNotEqual(c["proposal_digest"],proposal_digest(mutated))
            self.assertEqual(c["system_addresses"],{"System A":1001,"System B":1002})
            self.assertEqual(c["market_bindings"]["202"]["system_address"],1002)

    def test_market_stock_demand_cargo_and_budget_cap(self):
        d = fixture()
        d["markets"][0]["quotes"][0]["stock"] = 20
        self.assertEqual(run(d)["best_one_way"]["legs"][0]["amount"],20)
        d = fixture()
        d["markets"][1]["quotes"][0]["demand"] = 15
        self.assertEqual(run(d)["best_one_way"]["legs"][0]["amount"],15)
        d = fixture()
        d["ship"]["occupied"] = 80
        self.assertEqual(run(d)["best_one_way"]["legs"][0]["amount"],20)
        d = fixture()
        d["ship"]["credits"] = 104000  # 100k reserve, 1k expenses => 30 t at 100 Cr.
        self.assertEqual(run(d)["best_one_way"]["legs"][0]["amount"],30)

    def test_round_trip_second_leg_uses_only_predicted_balance_after_wages_fees(self):
        d = fixture()
        d["ship"]["credits"] = 109000
        r = run(d)
        # 70 t cap, first net 8240; second budget 109000+8240-100000-1500=15740, 31 t.
        self.assertEqual(r["best_round_trip"]["legs"][1]["amount"],31)

    def test_missing_return_path_no_reverse_assumption(self):
        d = fixture();d["paths"].pop()
        r = run(d)
        self.assertIsNotNone(r["best_one_way"])
        self.assertIsNone(r["best_round_trip"])
        self.assertEqual(r["rejection_counts"]["return_path_missing"],1)

    def test_no_outbound_path(self):
        d=fixture();d["paths"]=d["paths"][1:]
        self.assertEqual(run(d)["status"],"no_feasible_candidate")

    def test_unverified_path(self):
        d=fixture();d["paths"][0]["verified"]=False
        r=run(d)
        self.assertEqual(r["status"],"no_feasible_candidate")
        self.assertGreater(r["rejection_counts"]["path_unverified"],0)

    def test_laden_range_is_hard_per_hop_not_total(self):
        d=fixture();d["ship"]["laden_range_mly"]=4999
        self.assertEqual(run(d)["status"],"no_feasible_candidate")
        d=fixture();d["paths"][0]["hops"]=[hop("System A",1001,"System X",1003,6000),
                                         hop("System X",1003,"System B",1002,6000)]
        r=run(d)
        p=r["best_one_way"]
        self.assertIn("System X",p["system_addresses"])
        self.assertIn({"kind":"fly_to_system","system":"System X"},p["task"]["stages"])

    def test_incomplete_or_cycle_path_rejected(self):
        for hs in ([hop("System A",1001,"System X",1003)],
                   [hop("System B",1002,"System A",1001)],
                   [hop("System A",1001,"System X",1003),
                    hop("System X",1003,"System A",1001),
                    hop("System A",1001,"System B",1002)]):
            d=fixture();d["paths"][0]["hops"]=hs
            with self.assertRaises(Rejected):
                run(d)

    def test_same_system_route_requires_explicit_empty_path(self):
        d=fixture()
        d["markets"][1].update(system="System A",system_address=1001)
        for p in d["paths"]:
            p["hops"]=[]
        r=run(d)
        self.assertIsNotNone(r["best_round_trip"])
        parse_task(json.dumps(r["best_round_trip"]["task"]))
        self.assertEqual(r["best_one_way"]["system_addresses"],{"System A":1001})

    def test_pad_compatibility(self):
        d=fixture();d["markets"][1]["max_pad"]="M"
        r=run(d)
        self.assertEqual(r["status"],"no_feasible_candidate")
        self.assertGreater(r["rejection_counts"]["destination_pad_incompatible"],0)

    def test_stale_origin_destination_and_path(self):
        d=fixture();d["markets"][0]["observed_at"]=NOW-3600
        self.assertEqual(run(d)["status"],"no_feasible_candidate")
        d=fixture();d["markets"][1]["observed_at"]=NOW-3400
        # Not stale yet, but stale at predicted sale in 240 seconds.
        self.assertEqual(run(d)["status"],"no_feasible_candidate")
        d=fixture();d["paths"][0]["observed_at"]=NOW-3550
        self.assertEqual(run(d)["status"],"no_feasible_candidate")
        d=fixture();d["ship"]["observed_at"]=NOW-16
        with self.assertRaises(Rejected):
            run(d)

    def test_time_budget(self):
        d=fixture();d["limits"]["max_seconds"]=239
        self.assertEqual(run(d)["status"],"no_feasible_candidate")
        d["limits"]["max_seconds"]=300
        r=run(d)
        self.assertIsNotNone(r["best_one_way"])
        self.assertIsNone(r["best_round_trip"])

    def test_fuel_reserve_without_implicit_refuel(self):
        d=fixture();d["ship"]["fuel_milli_tons"]=11000
        r=run(d)
        self.assertIsNotNone(r["best_one_way"])
        self.assertIsNone(r["best_round_trip"])
        d["ship"]["fuel_milli_tons"]=9000
        self.assertEqual(run(d)["status"],"no_feasible_candidate")

    def test_zero_prices_demand_or_negative_net(self):
        for key in ("sell","demand"):
            d=fixture();d["markets"][1]["quotes"][0][key]=0
            self.assertEqual(run(d)["status"],"no_feasible_candidate")
        d=fixture();d["paths"][0]["expenses_cr_upper"]=20000
        self.assertEqual(run(d)["status"],"no_feasible_candidate")
        d=fixture();d["ship"]["crew_profit_bps"]=10000
        self.assertEqual(run(d)["status"],"no_feasible_candidate")

    def test_premature_reserve_breach_prevented(self):
        d=fixture();d["ship"]["credits"]=100999
        self.assertEqual(run(d)["status"],"no_feasible_candidate")

    def test_conflicting_names_ids(self):
        d=fixture();d["markets"][1]["system_address"]=1001
        with self.assertRaises(Rejected):
            run(d)
        d=fixture();d["markets"][1]["market"]=101
        with self.assertRaises(Rejected):
            run(d)
        d=fixture();d["ship"]["current_station"]="wrong"
        with self.assertRaises(Rejected):
            run(d)
        d=fixture();d["paths"][0]["hops"][0]["to_system"]="Wrong B"
        with self.assertRaises(Rejected):
            run(d)
        d=fixture();d["markets"][1]["system"]="system a"
        with self.assertRaises(Rejected):
            run(d)

    def test_manual_dataclass_bypass_is_revalidated(self):
        parsed=parse_inputs(json.dumps(fixture()))
        with self.assertRaises(Rejected):
            plan(replace(parsed,ship=replace(parsed.ship,docked=False)))
        with self.assertRaises(Rejected):
            plan(replace(parsed,ship=replace(parsed.ship,credits=-10)))

    def test_strict_missing_duplicate_bool_future_invalid(self):
        mutations=[
            lambda d:d["ship"].pop("reserve"),
            lambda d:d["ship"].update(credits=True),
            lambda d:d["ship"].update(docked=False),
            lambda d:d["markets"][0].update(observed_at=NOW+1),
            lambda d:d["markets"][0]["quotes"].append(deepcopy(d["markets"][0]["quotes"][0])),
            lambda d:d["markets"][0]["quotes"][0].update(commodity="Silver Name"),
            lambda d:d["paths"][0].update(verified=1),
            lambda d:d["paths"].append(deepcopy(d["paths"][0])),
            lambda d:d["paths"][0].pop("expenses_cr_upper"),
            lambda d:d.update(version=2),
            lambda d:d["ship"].update(occupied=101),
            lambda d:d["ship"].update(credits=99_999),
            lambda d:d["ship"].update(fuel_milli_tons=7999),
        ]
        for change in mutations:
            d=fixture();change(d)
            with self.subTest(d=d), self.assertRaises(Rejected):
                run(d)
        with self.assertRaises(Rejected):
            parse_inputs('{"version":1,"version":1}')
        with self.assertRaises(Rejected):
            parse_inputs('{"version":NaN}')

    def test_order_deterministic(self):
        d=fixture()
        # Same economics of another commodity; lexicographic tie breaker.
        d["markets"][0]["quotes"].append(quote("alpha",100,80,100,10))
        d["markets"][1]["quotes"].append(quote("alpha",300,250,10,70))
        first=run(d)
        d["markets"].reverse();d["paths"].reverse()
        for m in d["markets"]:
            m["quotes"].reverse()
        second=run(d)
        self.assertEqual(first,second)
        self.assertEqual(first["best_one_way"]["legs"][0]["commodity"],"alpha")

    def test_mode_label_and_top(self):
        d=fixture();d["mode"]="snapshot"
        self.assertEqual(run(d,top=1)["status"],"snapshot_proposals")
        self.assertEqual(len(run(d,top=1)["ranked"]),1)
        with self.assertRaises(Rejected):
            run(d,top=0)

    def test_ceil_wages_not_floor(self):
        d=fixture()
        d["markets"][0]["quotes"][0]["stock"]=1
        d["markets"][1]["quotes"][0]["sell"]=111
        d["ship"]["crew_profit_bps"]=100
        d["paths"][0]["expenses_cr_upper"]=0
        c=run(d)["best_one_way"]["legs"][0]
        self.assertEqual(c["gross_profit_cr"],11)
        self.assertEqual(c["wages_upper_cr"],1)

    def test_cli_entry_point(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"snapshot.json"
            p.write_text(json.dumps(fixture()),encoding="utf-8")
            cli=Path(__file__).with_name("trade_route_planner.py")
            result=subprocess.run([sys.executable,"-B",str(cli),"--input",str(p),"--top","1"],
                                  capture_output=True,text=True,check=True)
            data=json.loads(result.stdout)
            self.assertEqual(data["status"],"fixture_proposals")
            self.assertEqual(data["ranked"][0]["estimated_net_profit_cr"],80660)
            p.write_text("not JSON",encoding="utf-8")
            result=subprocess.run([sys.executable,"-B",str(cli),"--input",str(p)],
                                  capture_output=True,text=True)
            self.assertEqual(result.returncode,2)
            self.assertEqual(json.loads(result.stdout)["status"],"rejected")


if __name__=="__main__":
    unittest.main()
