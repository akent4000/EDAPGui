import unittest
from dataclasses import replace
from station_service_validation import *
S=Station("Pegasi Sector ID-G a12-3","Havilland's Inheritance",4262249475); T=Cursor("Journal",10); B=215329149
def e(action="refuel",cost=224,bal=B,t=0):return ServiceEvidence(S.system,S.name,S.market_id,True,True,True,action,action,action,True,True,True,cost,True,bal,t)
class TestService(unittest.TestCase):
    def gate(self):return ServiceGate(S,B,T)
    def start(self,a):self.assertTrue(a.begin(e(),T,0))
    def test_exact_refuel(self):
        a=self.gate();self.start(a);a.event(Cursor(T.generation,11),{"event":"RefuelAll","Cost":224,"Amount":4.47},1);self.assertEqual(a.phase,Phase.WAIT_BALANCE);self.assertFalse(a.balance_observed(B,1,docked=True,foreground=True));self.assertTrue(a.balance_observed(B-224,2,docked=True,foreground=True));self.assertEqual(a.results["refuel"]["cost"],224)
    def test_all_three(self):
        a=self.gate();b=B
        for i,(action,cost) in enumerate([( "refuel",224),("repair",1000),("restock",25)]):
            self.assertTrue(a.begin(e(action,cost,b,i*2),Cursor(T.generation,10+i),i*2));a.event(Cursor(T.generation,11+i),{"event":EVENT[action],"Cost":cost,"Amount":4.47},i*2+1);b-=cost;self.assertTrue(a.balance_observed(b,i*2+1,docked=True,foreground=True))
        self.assertEqual(a.phase,Phase.COMPLETE);self.assertEqual(a.total,1249)
    def test_budget(self):
        a=self.gate();self.assertFalse(a.begin(e(cost=100001),T,0));self.assertEqual(a.reason,"service_budget_exceeded")
    def test_wrong_station(self):
        a=self.gate();self.assertFalse(a.begin(replace(e(),market_id=1),T,0));self.assertEqual(a.reason,"wrong_station_or_focus")
    def test_unknown_cost_or_label(self):
        for obs in (replace(e(),displayed_cost=None),replace(e(),label_verified=False),replace(e(),label="ARX"),replace(e(),selected=False)):
            a=self.gate();self.assertFalse(a.begin(obs,T,0))
    def test_duplicate(self):
        a=self.gate();self.start(a);a.event(Cursor(T.generation,11),{"event":"RefuelAll","Cost":224,"Amount":4},1);a.event(Cursor(T.generation,12),{"event":"RefuelAll","Cost":224,"Amount":4},1);self.assertEqual(a.reason,"unexpected_or_duplicate_service")
    def test_wrong_amount(self):
        a=self.gate();self.start(a);a.event(Cursor(T.generation,11),{"event":"RefuelAll","Cost":999,"Amount":4},1);self.assertEqual(a.reason,"price_mismatch")
    def test_vehicle_purchase_rejected(self):
        a=self.gate();self.start(a);a.event(Cursor(T.generation,11),{"event":"RestockVehicle","Cost":224},1);self.assertEqual(a.reason,"unexpected_transaction")
    def test_balance_mismatch(self):
        a=self.gate();self.start(a);a.event(Cursor(T.generation,11),{"event":"RefuelAll","Cost":224,"Amount":4},1);self.assertFalse(a.balance_observed(B-1,2,docked=True,foreground=True));self.assertEqual(a.reason,"balance_mismatch")
    def test_cancel_if_undocked(self):
        a=self.gate();self.start(a);a.event(Cursor(T.generation,11),{"event":"Undocked"},1);self.assertEqual(a.reason,"dock_session_changed")
    def test_noop_full(self):
        a=self.gate();self.assertFalse(a.begin(replace(e(cost=0),enabled=False,already_full_verified=True),T,0));self.assertTrue(a.results['refuel']['already_full']);self.assertEqual(a.phase,Phase.READY)
    def test_timeout(self):
        a=self.gate();self.start(a);a.balance_observed(B,11,docked=True,foreground=True);self.assertEqual(a.reason,"service_confirmation_timeout")

class TestActualDockServiceReplay(unittest.TestCase):
    def setUp(self):
        self.docked={"timestamp":"2026-12-27T19:22:37Z","event":"Docked","StationName":S.name,"StarSystem":S.system,
                     "SystemAddress":58129697753944,"MarketID":S.market_id,"Taxi":False,"Multicrew":False,
                     "StationServices":["refuel","repair","rearm","commodities"]}
    def session(self,**kwargs):
        return ServiceGate.after_docked(S,58129697753944,self.docked,T,B,**kwargs)
    def replay_refuel(self,a):
        self.assertTrue(a.begin(e("refuel",224,B,1),T,1))
        a.event(Cursor(T.generation,11),{"timestamp":"2026-12-27T19:43:36Z","event":"RefuelAll","Cost":224,"Amount":4.463666},2)
        self.assertTrue(a.balance_observed(215328925,2,docked=True,foreground=True))
    def replay_repair(self,a,debit=11021):
        self.replay_refuel(a);self.assertTrue(a.begin(e("repair",11022,215328925,3),Cursor(T.generation,11),3))
        a.event(Cursor(T.generation,12),{"timestamp":"2026-12-27T19:44:03Z","event":"RepairAll","Cost":11022},4)
        return a.balance_observed(215328925-debit,4,docked=True,foreground=True)
    def test_exact_live_replay_opt_in_one_credit_rounding(self):
        a=self.session(allow_verified_repair_rounding=True);self.assertTrue(self.replay_repair(a));self.assertEqual(a.balance,215317904)
        self.assertTrue(a.begin(e("restock",25,215317904,5),Cursor(T.generation,12),5))
        a.event(Cursor(T.generation,13),{"timestamp":"2026-12-27T19:44:27Z","event":"BuyAmmo","Cost":25},6)
        self.assertTrue(a.balance_observed(215317879,6,docked=True,foreground=True));self.assertEqual(a.phase,Phase.COMPLETE)
        self.assertEqual(a.total,11271);self.assertEqual(a.actual_total,11270);self.assertEqual(a.results["repair"],[{"cost":11022,"actual_debit":11021,"already_full":False}][0])
    def test_strict_default_rejects_repair_discrepancy(self):
        a=self.session();self.assertFalse(self.replay_repair(a));self.assertEqual(a.reason,"balance_mismatch")
    def test_opt_in_rejects_higher_debit_or_two_credit_delta(self):
        for debit in (11023,11020):
            a=self.session(allow_verified_repair_rounding=True);self.assertFalse(self.replay_repair(a,debit));self.assertEqual(a.reason,"balance_mismatch")
    def test_opt_in_does_not_allow_refuel_discrepancy(self):
        a=self.session(allow_verified_repair_rounding=True);self.assertTrue(a.begin(e(),T,0));a.event(Cursor(T.generation,11),{"event":"RefuelAll","Cost":224,"Amount":4.46},1)
        self.assertFalse(a.balance_observed(B-223,1,docked=True,foreground=True));self.assertEqual(a.reason,"balance_mismatch")
    def test_budget_reserves_full_repair_cost(self):
        a=self.session(allow_verified_repair_rounding=True,budget=11270);self.assertTrue(self.replay_repair(a))
        self.assertFalse(a.begin(e("restock",25,215317904,5),Cursor(T.generation,12),5));self.assertEqual(a.reason,"service_budget_exceeded")
    def test_wrong_checkpoint(self):
        for d in (dict(self.docked,MarketID=1),dict(self.docked,SystemAddress=1),dict(self.docked,Taxi=True),dict(self.docked,StationServices=["refuel"]),dict(self.docked,event="Location")):
            with self.assertRaises(ValueError):ServiceGate.after_docked(S,58129697753944,d,T,B)
if __name__=="__main__":unittest.main()
