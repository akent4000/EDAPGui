"""Offline-only coordination boundary regression of published RouteTask 620467d.

Uses existing synthetic route fixtures, no real game files/inputs/network.
No new executor, production mutation, restore, or fabricated handoff.
"""
from dataclasses import replace
from datetime import datetime,timezone
import json
from pathlib import Path
import tempfile
import unittest

import test_route_departure_contract as fixture
from route_task_orchestrator import Phase as RoutePhase
from departure_task_runtime import Phase as DeparturePhase,claim,observe,DepartureProof
from trade_snapshot_adapter import Batch,Cursor,Record,Rejected
from EDAP_data import FlagsInMainShip as MAIN,FlagsDocked as DOCK,FlagsLandingGearDown as GEAR,FlagsFsdMassLocked as MASS
from telemetry_replay import Recorder,Replay,SCHEMA,FIXTURE_EPOCH

class Coordination(unittest.TestCase):
    def prepared(self):
        # Reuse the existing published mock milestone/route and trade assertions,
        # not actual gameplay or an already restored checkpoint.
        helper=fixture.DepartureContractTests()
        route,tx,wall=helper.committed()
        self.assertEqual(route.phase,RoutePhase.DEPARTURE_READY)
        ev=helper.evidence(route,tx,wall)
        handoff=route.prepare_departure(*ev,477,wall_time=wall+3)
        self.assertIsNotNone(handoff,route.reason)
        self.assertFalse(handoff.dispatch_available)
        self.assertFalse(handoff.automatic_resume)
        return route,handoff,ev[4],ev[5],wall+3
    def step_view(self,cp,original,t,wall,flags,frame,cursor=None):
        status=dict(original.status,Flags=flags,GuiFocus=0,timestamp=fixture.stamp(wall))
        return replace(original,captured_at=t,frame_id=frame,status=status,cursor=cursor or cp.cursor)
    def evidence(self,v,mode):
        return DepartureProof(v.frame_id,v.captured_at,mode,True,'synthetic independent proof',
                              station_clear=mode=='clear',settled=mode=='clear')
    def undock_batch(self,cp,wall,wrong=False):
        target=cp.baseline.target
        data=dict(event='Undocked',timestamp=fixture.stamp(wall),StationName=target.station,
                  MarketID=target.market_id+(1 if wrong else 0),Taxi=False,Multicrew=False)
        r=Record(cp.cursor.file,cp.cursor.offset,cp.cursor.sequence+1,data)
        return Batch((r,),replace(cp.cursor,offset=cp.cursor.offset+100,sequence=r.sequence))
    def issued(self,route,handoff,v,p,wall):
        # Pure claim only: no dispatch_once, no sender and no fake game call.
        # Fresh mock view/label, same exact checkpoint identity.
        v=self.step_view(handoff.checkpoint,v,477.1,wall+.1,MAIN|DOCK|GEAR|MASS,'synthetic-claim')
        p=replace(p,frame_id=v.frame_id,captured_at=v.captured_at)
        cp=claim(handoff.checkpoint,v,p,477.1,wall_time=wall+.1)
        self.assertEqual(cp.phase,DeparturePhase.ISSUED)
        self.assertEqual(route.phase,RoutePhase.DEPARTURE_PREPARED)
        return cp,v
    def complete_departure(self,cp,v,wall):
        v=self.step_view(cp,v,478,wall+1,MAIN|DOCK|GEAR|MASS,'synthetic-native')
        cp=observe(cp,v,Batch((),cp.cursor),self.evidence(v,'active'),478,wall_time=wall+1)
        self.assertEqual(cp.phase,DeparturePhase.NATIVE_ACTIVE,cp.reason)
        b=self.undock_batch(cp,wall+2)
        v=self.step_view(cp,v,479,wall+2,MAIN|GEAR|MASS,'synthetic-undocked',b.cursor)
        cp=observe(cp,v,b,self.evidence(v,'active'),479,wall_time=wall+2)
        self.assertEqual(cp.phase,DeparturePhase.UNDOCKED,cp.reason)
        for t,frame in ((480,'synthetic-clear-1'),(480.7,'synthetic-clear-2')):
            v=self.step_view(cp,v,t,wall+t-477,MAIN,frame)
            cp=observe(cp,v,Batch((),cp.cursor),self.evidence(v,'clear'),t,wall_time=wall+t-477)
        self.assertEqual(cp.phase,DeparturePhase.COMPLETE,cp.reason)
        self.assertIsNotNone(cp.undocked_event)
        return cp
    def test_route_handoff_standalone_completes_but_route_cannot_continue(self):
        route,handoff,v,p,wall=self.prepared()
        route_snapshot=route.checkpoint()
        cp,v=self.issued(route,handoff,v,p,wall)
        cp=self.complete_departure(cp,v,wall)
        # Exact boundary: standalone completed departure is neither consumed by
        # RouteTask nor authorized to start a new jump. Do NOT mutate or restore.
        self.assertNotEqual(cp.cursor,route.cursor)
        self.assertEqual(route.checkpoint(),route_snapshot)
        self.assertEqual(route.phase,RoutePhase.DEPARTURE_PREPARED)
        self.assertEqual(route.index,4)
        self.assertEqual(route.checkpoint()['pending_stages'][0]['kind'],'fly_to_system')
        self.assertFalse(route.checkpoint()['automatic_resume'])
        self.assertFalse(route.checkpoint()['autonomous_route_verified'])
        self.assertIsNone(route.authorize_jump(None,None,None,481))
        self.assertFalse(route.begin(None,None,481))
        self.assertEqual(route.checkpoint(),route_snapshot)
    def test_wrong_undocked_remains_uncertain_no_route_resume(self):
        route,handoff,v,p,wall=self.prepared()
        before=route.checkpoint()
        cp,v=self.issued(route,handoff,v,p,wall)
        b=self.undock_batch(cp,wall+2,wrong=True)
        v=self.step_view(cp,v,479,wall+2,MAIN|GEAR|MASS,'wrong-dock',b.cursor)
        cp=observe(cp,v,b,self.evidence(v,'active'),479,wall_time=wall+2)
        self.assertEqual(cp.phase,DeparturePhase.UNCERTAIN)
        self.assertEqual(route.checkpoint(),before)
        self.assertIsNone(route.authorize_jump(None,None,None,480))
        with self.assertRaises(Rejected):claim(cp,v,p,480,wall_time=wall+3)

class ReducedTraceBoundary(unittest.TestCase):
    def test_trace_replays_order_but_not_critical_gate_evidence(self):
        # Separate entirely artificial trace at the schema's fixed synthetic
        # epoch. No use of private account data, route fixture wall time or
        # rehydration of missing fields into a real planner.
        milestones=[
            ('LoadGame',dict(ShipID=11,Ship='Synthetic ship')),
            ('Loadout',dict(ShipID=11,Ship='Synthetic ship',Modules=[{'Item':'synthetic_adc'}])),
            ('FSDTarget',dict(Name='Synthetic B',SystemAddress=200)),
            ('StartJump',dict(StarSystem='Synthetic B',SystemAddress=200)),
            ('FSDJump',dict(StarSystem='Synthetic B',SystemAddress=200,FuelUsed=1,FuelLevel=9)),
            ('SupercruiseExit',dict(StarSystem='Synthetic B',SystemAddress=200)),
            ('DockingRequested',dict(StationName='Synthetic dock',MarketID=300)),
            ('DockingGranted',dict(StationName='Synthetic dock',MarketID=300,LandingPad=7)),
            ('Docked',dict(StarSystem='Synthetic B',SystemAddress=200,StationName='Synthetic dock',MarketID=300,
                           Taxi=False,Multicrew=False,StationServices=['refuel','repair','rearm'])),
            ('RefuelAll',dict(Cost=10,Amount=1)),
            ('RepairAll',dict(Cost=20)),
            ('BuyAmmo',dict(Cost=5)),
            ('Market',dict(StationName='Synthetic dock',MarketID=300)),
            ('MarketBuy',dict(MarketID=300,Type='synthetic commodity',Count=1,BuyPrice=100,TotalCost=100)),
            ('NavRoute',{}),
            ('FSDTarget',dict(Name='Synthetic C',SystemAddress=400)),
            ('Undocked',dict(StationName='Synthetic dock',MarketID=300,Taxi=False,Multicrew=False)),
        ]
        def stamp(t):
            return datetime.fromtimestamp(FIXTURE_EPOCH+t,timezone.utc).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'.synthetic-fixture').write_text(SCHEMA,encoding='ascii')
            log=root/'Journal.20000101000000.01.log';log.touch()
            tick=[0]
            recorder=Recorder(root,Cursor(log.name),fixture_root=root,clock_ns=lambda:tick[0])
            for i,(name,fields) in enumerate(milestones):
                with log.open('a',encoding='utf-8') as f:f.write(json.dumps(dict(event=name,timestamp=stamp(i),**fields))+'\n')
                snapshots={
                    'Status.json':dict(timestamp=stamp(i),Flags=MAIN|(DOCK if 8<=i<16 else 0),Flags2=0,GuiFocus=5 if 12<=i<=13 else 0,
                         Balance=90000-sum(cost for index,cost in ((9,10),(10,20),(11,5),(13,100)) if i>=index),Fuel={'FuelMain':9 if i<9 else 10},Cargo=int(i>=13)),
                    'NavRoute.json':dict(event='NavRoute',timestamp=stamp(i),
                         Route=[dict(StarSystem='Synthetic B',SystemAddress=200),dict(StarSystem='Synthetic C',SystemAddress=400)]),
                    'Cargo.json':dict(event='Cargo',timestamp=stamp(i),Count=int(i>=13),Inventory=[dict(Name='synthetic commodity',Count=1,Stolen=False)] if i>=13 else []),
                    'Market.json':dict(event='Market',timestamp=stamp(i),MarketID=300,Items=[])
                }
                for file,raw in snapshots.items():(root/file).write_text(json.dumps(raw),encoding='utf-8')
                tick[0]=i*1_000_000_000
                self.assertEqual(recorder.capture()['outcome'],'ok')
            trace=recorder.export()
        a=[];b=[];replay=Replay(trace);replay.run(a.append);replay.run(b.append)
        self.assertEqual(a,b);self.assertEqual(len(a),len(milestones))
        events=[f['payload']['events'][0]['data'] for f in a]
        self.assertEqual([x['event_offset_s'] for x in events],list(range(len(events))))
        self.assertEqual([x['event'] for x in events],[
            'LoadGame','Other','FSDTarget','StartJump','FSDJump','SupercruiseExit',
            'Other','Other','Docked','RefuelAll','RepairAll','Other','Market','MarketBuy',
            'NavRoute','FSDTarget','Undocked'])
        # Concrete irreducible blockers, by design: current Loadout/ADC, exact
        # docking/grant/service receipt fields, account reconciliation, anchored
        # journal identities and independent HUD proof do not survive projection.
        self.assertNotIn('Modules',events[1])
        self.assertNotIn('LandingPad',events[7])
        self.assertNotIn('StationServices',events[8])
        self.assertNotIn('Taxi',events[8])
        self.assertNotIn('Cost',events[9])
        self.assertNotIn('Amount',events[9])
        self.assertNotIn('Balance',a[13]['payload']['snapshots']['Status.json'])
        self.assertNotIn('timestamp',events[13])
        # FSDTarget.Name and NavRoute.StarSystem refer to the same original
        # synthetic system, but reduced v1 aliases Name in the commodity
        # namespace; exact system equality is intentionally not recoverable.
        self.assertNotEqual(events[2]['Name'],a[2]['payload']['snapshots']['NavRoute.json']['Route'][0]['StarSystem'])
        self.assertEqual(set(a[13]['payload']['events'][0]),{'sequence','data'})
        self.assertNotIn(b'Synthetic dock',trace)
        self.assertTrue(all('Balance' not in f['payload']['snapshots']['Status.json'] for f in a))
        # Never construct a fake gate Evidence object from this reduced trace.

if __name__=='__main__':unittest.main()
