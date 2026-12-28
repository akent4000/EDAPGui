"""Offline route audit regression; all fixture values are fabricated."""
import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from datetime import datetime,timezone
from historical_route_audit import audit,Identity,read_jump_trace,System,Rejected
from elite_task_plan import parse_task
from trade_snapshot_adapter import Record

A=System('A',1);B=System('B',2);IDENT=Identity(A,'Origin',11,B,13,6)
BASE=int(datetime(2026,1,1,tzinfo=timezone.utc).timestamp())
def ts(t):return datetime.fromtimestamp(BASE+t,timezone.utc).isoformat()
def sys(s):return {'StarSystem':s.name,'SystemAddress':s.address}
def fixture():
    # Key order deliberately models the actual historical sequence.
    data=[(0,'Fileheader',{}),(1,'LoadGame',{'ShipID':6}),(2,'Location',sys(A)),
       (3,'Loadout',{'Ship':'type9','ShipID':6,'FuelCapacity':{'Main':64},'Modules':[{'Slot':'FrameShiftDrive','Item':'int_hyperdrive_overcharge_size6_class5','Value':19415437}]}),
       (10,'NavRoute',{}),(11,'FSDTarget',{'Name':'B','SystemAddress':2,'RemainingJumpsInRoute':1}),
       (30,'NavRouteClear',{}),(31,'NavRoute',{}),(40,'Undocked',{'StationName':'Origin','MarketID':11}),
       (50,'FSDTarget',{'Name':'B','SystemAddress':2,'RemainingJumpsInRoute':1}),
       (120,'StartJump',{'JumpType':'Hyperspace',**sys(B)}),(125,'NavRouteClear',{}),
       (140,'FSDJump',{'FuelUsed':1.5,'FuelLevel':62.5,**sys(B)}),
       (150,'SupercruiseDestinationDrop',{'Type':'Dest','MarketID':22,'Threat':0}),
       (152,'SupercruiseExit',{'Body':'Dest','BodyID':13,'BodyType':'Station',**sys(B)}),
       (160,'DockingRequested',{'StationName':'Dest','MarketID':22}),
       (160,'DockingGranted',{'StationName':'Dest','MarketID':22,'LandingPad':20}),
       (165,'Docked',{'StationName':'Dest','MarketID':22,**sys(B)}),
       (170,'RefuelAll',{'Cost':60,'Amount':1.5}),
       (180,'Market',{'StarSystem':'B','StationName':'Dest','MarketID':22}),
       (185,'MarketBuy',{'MarketID':22,'Type':'basicmedicines','Count':1,'BuyPrice':199,'TotalCost':199}),
       (186,'Cargo',{'Vessel':'Ship','Count':1}),
       (190,'MarketSell',{'MarketID':22,'Type':'basicmedicines','Count':1,'SellPrice':180,'TotalSale':180}),
       (191,'Cargo',{'Vessel':'Ship','Count':0})]
    return [Record('Journal.test.log',i*100,i+1,{'event':event,'timestamp':ts(t),**d}) for i,(t,event,d) in enumerate(data)]
def task():
    s={'system':'B','station':'Dest','market':22}
    return parse_task(json.dumps({'version':1,'stages':[{'kind':'fly_to_system','system':'B'},{'kind':'fly_to_station',**s},{'kind':'dock',**s},{'kind':'buy',**s,'commodity':'basicmedicines','amount':1,'unit_price':199,'budget':199},{'kind':'sell',**s,'commodity':'basicmedicines','amount':1,'unit_price':180}], 'stop':{'cycles':1,'max_seconds':300,'max_age':1,'min_fuel':8,'credit_reserve':1000000}}))
def run(records=None,trace=None):
    return audit(records or fixture(),task(),IDENT,BASE+20,BASE+195,trace=trace)
def altered(event_name,**fields):
    records=fixture(); i=next(i for i,r in enumerate(records) if r.data['event']==event_name)
    records[i]=dataclasses.replace(records[i],data={**records[i].data,**fields});return records

class AuditTests(unittest.TestCase):
    def test_journal_only_match_never_autonomous(self):
        r=run();self.assertEqual(r['status'],'historical_journal_outcome_matches_task')
        self.assertFalse(r['runtime_route_completion']);self.assertFalse(r['automatic_resume'])
        self.assertFalse(r['autonomous_route_verified'])
        self.assertEqual(r['realized_trade_delta_cr'],-19);self.assertEqual(r['net_after_observed_refuel_cr'],-79)
        self.assertTrue(all(x['classification']=='journal_only_supervised_or_unknown' for x in r['chronological_milestones']))
    def test_exact_control_trace(self):
        j=next(r for r in fixture() if r.data['event']=='StartJump')
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'control.log'
            p.write_text('00:01:40.000 INFO Gated jump preflight: A -> B, fuel=64.00/64.00, max=8.30\n00:01:41.000 INFO Gated jump authorized once: B\n00:01:42.000 INFO Gated jump: charging confirmed; throttle set\n00:01:50.000 DEBUG FSD Assist trapped generic:Gated jump stopped: unsafe_game_state\n',encoding='utf-8')
            proof=read_jump_trace(p,local_date='2026-01-01',utc_offset_hours=0,origin=A,target=B,jump_record=j)
            self.assertIsNotNone(proof)
            r=run(trace=proof)
            self.assertEqual(sum(m['classification']=='guarded_runtime_issued_safety_stopped' for m in r['chronological_milestones']),2)
            self.assertFalse(r['automatic_resume'])
            with self.assertRaises(Rejected):run(trace=dict(proof,start_identity='wrong'))
            with self.assertRaises(Rejected):run(trace=dict(proof,initial_fuel_tons=65))
            p.write_text(p.read_text(encoding='utf-8').replace('authorized once: B','authorized once: X'),encoding='utf-8')
            self.assertIsNone(read_jump_trace(p,local_date='2026-01-01',utc_offset_hours=0,origin=A,target=B,jump_record=j))
    def test_wrong_market(self):
        with self.assertRaises(Rejected):run(altered('Docked',MarketID=23))
    def test_wrong_body(self):
        with self.assertRaises(Rejected):run(altered('SupercruiseExit',BodyID=15))
    def test_wrong_target(self):
        with self.assertRaises(Rejected):run(altered('StartJump',SystemAddress=3))
    def test_buy_price_above_cap(self):
        with self.assertRaises(Rejected):run(altered('MarketBuy',BuyPrice=200,TotalCost=200))
    def test_wrong_quantity(self):
        with self.assertRaises(Rejected):run(altered('MarketSell',Count=2,TotalSale=360))
    def test_missing_refuel_incomplete(self):
        with self.assertRaises(Rejected):run(altered('RefuelAll',event='Music'))
    def test_fuel_above_bound(self):
        with self.assertRaises(Rejected):run(altered('FSDJump',FuelUsed=9))
    def test_hidden_session_change(self):
        with self.assertRaises(Rejected):run(altered('Cargo',event='LoadGame'))
    def test_incomplete(self):
        with self.assertRaises(Rejected):run(fixture()[:-1])
    def test_missing_direct_target(self):
        with self.assertRaises(Rejected):run(altered('FSDTarget',RemainingJumpsInRoute=2))

if __name__=='__main__':unittest.main()
