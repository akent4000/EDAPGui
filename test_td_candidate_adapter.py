"""Offline fixture tests against Trade Dangerous's v13.2.4 DTO shape."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from td_candidate_adapter import adapt, parse_td_export, TD_VERSION, TD_EXPORT_FORMAT
from test_trade_route_planner import fixture, NOW, quote
from elite_task_plan import parse_task
from trade_validation_lab import Rejected


def st(id, name, sid, sysname, pad="L"):
    return {"station_id":id,"name":name,"system_id":sid,"system_name":sysname,
            "max_pad_size":pad,"market":"Y"}


def sy(sid,name,x):
    return {"system_id":sid,"name":name,"x":x,"y":0,"z":0}


def line(item_id, item_name, qty, buy, sell, stock, demand, sensitive=False):
    return {"item_id":item_id,"item_name":item_name,"quantity":qty,"buy_price":buy,
            "sell_price":sell,"profit_per_unit":sell-buy,"total_cost":qty*buy,
            "total_profit":qty*(sell-buy),"source_supply_units":stock,
            "destination_demand_units":demand,"bulk_sale_tax_sensitive":sensitive,
            "effective_destination_demand_units":demand//4 if sensitive else demand}


def h(a,b,systems,lines):
    return {"source_station":deepcopy(a),"destination_station":deepcopy(b),
            "cargo":{"lines":lines,"units_loaded":sum(c["quantity"] for c in lines),
                     "total_cost":sum(c["total_cost"] for c in lines),
                     "total_profit":sum(c["total_profit"] for c in lines)},
            "raw_profit":sum(c["total_profit"] for c in lines),
            "jump_path":{"source_system_id":a["system_id"],"destination_system_id":b["system_id"],
                         "systems":systems,"distance_ly":5,"jumps":1,
                         "is_same_system":False,"is_reachable":True}}


def route(hops):
    return {"stations":[deepcopy(hops[0]["source_station"])]+[deepcopy(x["destination_station"]) for x in hops],
            "hops":hops,"total_raw_profit":sum(x["raw_profit"] for x in hops),
            "start_positioning":None,"end_positioning":None,"arrival_hops":None}


def td_fixture(round_trip=True):
    # Synthetic TD IDs not equal to authoritative MarketID / SystemAddress.
    a=st(501,"Dock A",2011,"System A")
    b=st(502,"Dock B",2012,"System B")
    sa=sy(2011,"System A",0); sb=sy(2012,"System B",5)
    out=h(a,b,[sa,sb],[line(301,"Water Purifiers",40,100,250,100,70)])
    back=h(b,a,[sb,sa],[line(302,"Silver",15,500,1900,80,60,True)])
    return {"format":TD_EXPORT_FORMAT,"td_version":TD_VERSION,
            "result":{"routes":[route([out,back] if round_trip else [out])],
                      "diagnostics":{},"warnings":[]}}


def mappings():
    return {"version":1,"stations":[{"td_station_id":501,"market":101},{"td_station_id":502,"market":202}],
            "systems":[{"td_system_id":2011,"system_address":1001,"system_name":"System A"},
                       {"td_system_id":2012,"system_address":1002,"system_name":"System B"}],
            "items":[{"td_item_id":301,"td_item_name":"Water Purifiers","commodity":"waterpurifiers"},
                     {"td_item_id":302,"td_item_name":"Silver","commodity":"silver"}]}


def run(td=None, evidence=None, ids=None):
    td=td_fixture() if td is None else td
    evidence=fixture() if evidence is None else evidence
    ids=mappings() if ids is None else ids
    return adapt(json.dumps(td),json.dumps(evidence),json.dumps(ids))


class TDAdapterTests(unittest.TestCase):
    def test_candidate_only_no_implicit_plan(self):
        r=adapt(json.dumps(td_fixture()))
        self.assertEqual(r["status"],"candidate_only")
        self.assertNotIn("ranked",r)
        self.assertNotIn("task",r)
        self.assertEqual(r["candidates"][0]["hops"][0]["source"]["station_id"],501)

    def test_roundtrip_exact_cap_and_independent_prices(self):
        r=run();self.assertEqual(r["status"],"fixture_proposals")
        c=r["ranked"][0];p=c["proposal"]
        self.assertEqual(p["kind"],"round_trip")
        self.assertEqual([x["amount"] for x in p["legs"]],[40,15])
        self.assertEqual(p["estimated_net_profit_cr"],21260)
        self.assertEqual(p["market_bindings"]["101"]["system_address"],1001)
        self.assertEqual(p["system_addresses"],{"System A":1001,"System B":1002})
        self.assertEqual(c["independent_markets"][0]["quotes"][0]["commodity"],"silver")
        self.assertEqual(p["task_digest"],parse_task(json.dumps(p["task"])).digest)
        self.assertEqual(len(c["adapter_digest"]),64)

    def test_one_way_and_reverse_missing(self):
        r=run(td=td_fixture(False))
        self.assertEqual(r["ranked"][0]["proposal"]["kind"],"one_way")
        d=fixture();d["paths"].pop()
        self.assertEqual(run(evidence=d)["status"],"no_feasible_candidate")

    def test_worse_quote_rejects_better_quote_is_used(self):
        d=fixture();d["markets"][0]["quotes"][0]["buy"]=101
        self.assertEqual(run(evidence=d)["status"],"no_feasible_candidate")
        d=fixture();d["markets"][0]["quotes"][0]["buy"]=99
        p=run(evidence=d)["ranked"][0]["proposal"]
        self.assertEqual(p["legs"][0]["buy_price"],99)

    def test_bulk_demand_recalculated_from_independent_quote(self):
        d=fixture();d["markets"][0]["quotes"][1]["demand"]=23
        p=run(evidence=d)["ranked"][0]["proposal"]
        self.assertEqual(p["legs"][1]["amount"],5)
        self.assertEqual(p["legs"][1]["sale_quote"]["demand"],5)

    def test_td_bulk_cap_cannot_be_ignored(self):
        d=td_fixture();d["result"]["routes"][0]["hops"][1]["cargo"]["lines"][0]["effective_destination_demand_units"]=60
        r=run(td=d);self.assertEqual(r["status"],"no_feasible_candidate")
        self.assertTrue(any("safe cap" in x["reason"] for x in r["excluded"]))

    def test_no_direct_or_unreachable_path(self):
        for v in (None,{"is_reachable":False}):
            d=td_fixture();d["result"]["routes"][0]["hops"][0]["jump_path"]=v
            self.assertEqual(run(td=d)["status"],"no_feasible_candidate")

    def test_no_partial_warning_or_wrong_version(self):
        d=td_fixture();d["td_version"]="12.20.0"
        with self.assertRaises(Rejected):run(td=d)
        d=td_fixture();d["result"]["warnings"]=[{"completed_hops":1}]
        with self.assertRaises(Rejected):run(td=d)
        d=td_fixture();d["result"]["routes"][0]["start_positioning"]={}
        self.assertEqual(run(td=d)["status"],"no_feasible_candidate")

    def test_explicit_id_mapping_required(self):
        m=mappings();m["stations"].pop()
        self.assertEqual(run(ids=m)["status"],"no_feasible_candidate")
        m=mappings();m["stations"][0]["market"],m["stations"][1]["market"]=202,101
        self.assertEqual(run(ids=m)["status"],"no_feasible_candidate")
        m=mappings();m["items"].pop()
        self.assertEqual(run(ids=m)["status"],"no_feasible_candidate")
        m=mappings();m["systems"][0]["system_address"]=1002
        with self.assertRaises(Rejected):run(ids=m)

    def test_route_geometry_and_exact_hop_bound(self):
        d=td_fixture();d["result"]["routes"][0]["hops"][0]["jump_path"]["distance_ly"]=6
        self.assertEqual(run(td=d)["status"],"no_feasible_candidate")
        d=fixture();d["paths"][0]["hops"][0]["distance_mly"]=4999
        self.assertEqual(run(evidence=d)["status"],"no_feasible_candidate")

    def test_price_freshness_still_enforced(self):
        d=fixture();d["markets"][1]["observed_at"]=NOW-3500
        self.assertEqual(run(evidence=d)["status"],"no_feasible_candidate")
        d=fixture();d["paths"][0]["verified"]=False
        self.assertEqual(run(evidence=d)["status"],"no_feasible_candidate")

    def test_mixed_cargo_is_single_commodity_projection(self):
        d=td_fixture(False)
        a,b=d["result"]["routes"][0]["stations"]
        path=d["result"]["routes"][0]["hops"][0]["jump_path"]
        old=d["result"]["routes"][0]["hops"][0]["cargo"]["lines"][0]
        extra=line(303,"Alpha",10,100,400,40,20)
        d["result"]["routes"]=[route([h(a,b,path["systems"],[old,extra])])]
        e=fixture()
        e["markets"][0]["quotes"].append(quote("alpha",100,80,40,0))
        e["markets"][1]["quotes"].append(quote("alpha",500,400,0,20))
        m=mappings()
        m["items"].append({"td_item_id":303,"td_item_name":"Alpha","commodity":"alpha"})
        r=run(td=d,evidence=e,ids=m)
        self.assertEqual(r["projection_count"],2)
        self.assertEqual({x["proposal"]["legs"][0]["commodity"] for x in r["ranked"]},{"waterpurifiers","alpha"})
        self.assertTrue(all(x["single_commodity_projection"] for x in r["ranked"]))
        self.assertTrue(all(len(x["proposal"]["legs"])==1 for x in r["ranked"]))

    def test_only_both_evidence_and_mapping(self):
        with self.assertRaises(Rejected):
            adapt(json.dumps(td_fixture()),json.dumps(fixture()),None)

    def test_tampered_totals_not_trusted(self):
        d=td_fixture();d["result"]["routes"][0]["hops"][0]["cargo"]["lines"][0]["total_profit"]=12345
        self.assertEqual(run(td=d)["status"],"no_feasible_candidate")

    def test_cli_entry_point(self):
        with tempfile.TemporaryDirectory() as td:
            paths=[]
            for name,data in (("td.json",td_fixture()),("evidence.json",fixture()),("map.json",mappings())):
                p=Path(td)/name;p.write_text(json.dumps(data),encoding="utf-8");paths.append(str(p))
            cli=Path(__file__).with_name("td_candidate_adapter.py")
            r=subprocess.run([sys.executable,"-B",str(cli),"--td-result",paths[0],
                              "--evidence",paths[1],"--mapping",paths[2]],capture_output=True,text=True,check=True)
            self.assertEqual(json.loads(r.stdout)["ranked"][0]["proposal"]["estimated_net_profit_cr"],21260)


if __name__=="__main__":
    unittest.main()
