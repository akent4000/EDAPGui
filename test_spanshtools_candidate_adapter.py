import json
import unittest
from spanshtools_candidate_adapter import parse_candidate
from test_trade_route_planner import fixture

def fake():
    return {"status":"ok","state":"completed","parameters":{"algorithm":"optimistic","source":"Alpha","destination":"Beta"},
            "result":{"jumps":[{"id64":1001,"name":"Alpha","distance":0,"must_refuel":True,"fuel_used":0,"fuel_in_tank":32,"has_neutron":False},
             {"id64":"1002","name":"Beta","distance":10,"must_refuel":False,"fuel_used":3,"fuel_in_tank":29,"has_neutron":False}]}}

class TestSpansh(unittest.TestCase):
    def test_candidate(self):
        r=parse_candidate(json.dumps(fake()))
        self.assertEqual(r["status"],"candidate_only")
        self.assertEqual(r["system_path"][1]["system_address"],1002)
        self.assertNotIn("task",r)
    def test_evidence_match_never_promotes_candidate(self):
        d=fake(); d["parameters"].update(source="System A",destination="System B")
        d["result"]["jumps"][0]["name"]="System A"
        d["result"]["jumps"][1].update(name="System B",distance=5)
        r=parse_candidate(json.dumps(d),json.dumps(fixture()))
        self.assertEqual(r["matching_evidence_paths"],[{"origin_market":101,"destination_market":202}])
        self.assertEqual(r["status"],"candidate_only")
        self.assertNotIn("task",r)
    def test_wrong_type(self):
        d=fake();d["parameters"]["efficiency"]=0.7
        with self.assertRaises(ValueError):parse_candidate(json.dumps(d))
    def test_missing_identity(self):
        d=fake();del d["result"]["jumps"][1]["id64"]
        with self.assertRaises(ValueError):parse_candidate(json.dumps(d))
    def test_neutron(self):
        d=fake();d["result"]["jumps"][1]["has_neutron"]=True
        with self.assertRaises(ValueError):parse_candidate(json.dumps(d))
    def test_incomplete(self):
        d=fake();d["state"]="pending"
        with self.assertRaises(ValueError):parse_candidate(json.dumps(d))
    def test_endpoint(self):
        d=fake();d["parameters"]["destination"]="Gamma"
        with self.assertRaises(ValueError):parse_candidate(json.dumps(d))
    def test_huge_number(self):
        d=fake();d["result"]["jumps"][1]["distance"]=10**300
        with self.assertRaises(ValueError):parse_candidate(json.dumps(d))
if __name__=="__main__":unittest.main()
