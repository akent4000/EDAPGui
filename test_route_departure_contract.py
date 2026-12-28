"""Offline RouteTask exact trade->departure prepare-only contract tests."""
import json,unittest,datetime
from dataclasses import replace
import test_route_task_orchestrator as f
from route_task_orchestrator import RouteTask,Resources,Phase
from test_multi_jump_sequence import D,LOADOUT
from elite_task_plan import parse_task
from trade_snapshot_adapter import Record,Batch,timestamp
from departure_task_runtime import View,LaunchProof
from map_text_route_adapter import RouteResult,Phase as MapPhase
from EDAP_data import FlagsInMainShip,FlagsDocked

def stamp(t):return datetime.datetime.fromtimestamp(t,datetime.timezone.utc).isoformat()
def ms(s):return {'StarSystem':s.name,'SystemAddress':s.address}
def plan():
    first={'system':f.C.name,'station':f.NAME,'market':f.MARKET}
    second={'system':D.name,'station':'Next Dock','market':123456}
    return parse_task(json.dumps({'version':1,'stages':[
        {'kind':'fly_to_system','system':f.C.name},{'kind':'fly_to_station',**first},{'kind':'dock',**first},
        {'kind':'buy',**first,'commodity':'silver','amount':1,'unit_price':100,'budget':100},
        {'kind':'fly_to_system','system':D.name},{'kind':'fly_to_station',**second},{'kind':'dock',**second},
        {'kind':'sell',**second,'commodity':'silver','amount':1,'unit_price':100}],
        'stop':{'cycles':1,'max_seconds':1800,'max_age':1,'min_fuel':8,'credit_reserve':1_000_000}}))

class DepartureContractTests(unittest.TestCase):
    def committed(self,enabled=True):
        a=RouteTask(plan(),f.LOCALE,allow_verified_repair_rounding=True,enable_trade=True,enable_departure=enabled)
        h=f.TestRoute();h.finish(a)
        e,batch,wall=h.trade_fixture(a)
        tok=a.authorize_trade(e,f.rs(475,60.075146,215317879),batch,475,wall_time=wall,foreground=True)
        self.assertIsNotNone(tok,a.reason)
        tx=Record(a.cursor.file,a.cursor.offset,a.cursor.sequence+1,{'event':'MarketBuy','timestamp':stamp(wall+1),'MarketID':f.MARKET,'Type':'silver','Count':1,'BuyPrice':100,'TotalCost':100})
        b=Batch((tx,),replace(a.cursor,offset=a.cursor.offset+100,sequence=tx.sequence))
        status=dict(e.status_json,timestamp=stamp(wall+1),Balance=215317779,Cargo=1)
        cargo=dict(e.cargo_json,timestamp=stamp(wall+1),Inventory=[{'Name':'silver','Count':1,'Stolen':0}],Count=1)
        ok=a.observe_trade(tok.token,f.rs(476,60.075146,215317779),b,status,cargo,476,wall_time=wall+1,foreground=True)
        self.assertEqual(ok,enabled)
        return a,tx,wall
    def evidence(self,a,tx,wall):
        # Complete synthetic journal prefix with the EXACT Docked/commit IDs
        # from the real state machine, never a restored production checkpoint.
        ds=a.station._docked_cursor.sequence;dd=a.station._docked_record;dt=timestamp(dd['timestamp'])
        records=[]
        for seq in range(1,tx.sequence):
            d={'timestamp':stamp(dt-10 if seq<ds else dt),'event':'Music'}
            if seq==1:d.update(event='LoadGame',Ship='type9',ShipID=6)
            if seq==2:d.update(event='Loadout',Ship='type9',ShipID=6,Modules=[{'Item':'int_dockingcomputer_advanced','On':True,'Health':1,'Slot':'Slot07_Size2'}])
            if seq==ds:d=dd
            records.append(Record(tx.file,seq-1,seq,d))
        records.append(tx)
        route_ev=Record(a.cursor.file,a.cursor.offset,a.cursor.sequence+1,dict(event='NavRoute',timestamp=stamp(wall+2)))
        target_ev=Record(a.cursor.file,a.cursor.offset+100,a.cursor.sequence+2,dict(event='FSDTarget',Name=D.name,SystemAddress=D.address,timestamp=stamp(wall+3)))
        cur=replace(a.cursor,sequence=target_ev.sequence,offset=target_ev.offset+100)
        tail=Batch((route_ev,target_ev),cur)
        session=Batch(tuple(records)+tail.records,cur)
        map_result=RouteResult(MapPhase.READY,'exact',(f.C,D),D,cur,route_ev.identity,target_ev.identity)
        raw={'event':'NavRoute','timestamp':stamp(wall+2),'Route':[ms(f.C),ms(D)]}
        st={'timestamp':stamp(wall+3),'Flags':FlagsInMainShip|FlagsDocked,'Flags2':0,'GuiFocus':0,
            'Destination':{'Body':0,'System':D.address,'Name':D.name},'Balance':215317779,'Fuel':{'FuelMain':60.075146}}
        view=View(477,'frame',1,1,st,f.C,6,cur)
        proof=LaunchProof('frame',477,'Auto Launch','Auto Launch','native_auto_launch',True,True,True,True,'mock exact UI')
        r=f.rs(477,60.075146,215317779)
        return session,tail,map_result,raw,view,proof,r
    def test_default_preserves_explicit_block(self):
        a,tx,wall=self.committed(False);self.assertEqual(a.phase,Phase.BLOCKED)
    def test_optin_prepared_only(self):
        a,tx,wall=self.committed()
        self.assertEqual(a.phase,Phase.DEPARTURE_READY);self.assertEqual(a.index,4)
        handoff=a.prepare_departure(*self.evidence(a,tx,wall),477,wall_time=wall+3)
        self.assertIsNotNone(handoff,a.reason);self.assertEqual(a.phase,Phase.DEPARTURE_PREPARED)
        self.assertEqual(handoff.checkpoint.phase.value,'prepared');self.assertFalse(handoff.dispatch_available)
        self.assertFalse(handoff.automatic_resume);self.assertEqual(a.index,4)
        self.assertEqual(a.checkpoint()['phase'],'departure_prepared')
        self.assertFalse(a.checkpoint()['autonomous_route_verified'])
        self.assertIsNone(a.prepare_departure(*self.evidence(a,tx,wall),477,wall_time=wall+3))
        json.dumps(a.checkpoint())
    def test_wrong_map_identity(self):
        a,tx,wall=self.committed();ev=list(self.evidence(a,tx,wall));ev[2]=replace(ev[2],next_system=f.C)
        self.assertIsNone(a.prepare_departure(*ev,477,wall_time=wall+3));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_changed_resources(self):
        a,tx,wall=self.committed();ev=list(self.evidence(a,tx,wall));ev[6]=replace(ev[6],balance=215317777)
        self.assertIsNone(a.prepare_departure(*ev,477,wall_time=wall+3));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_missing_exact_launch_proof(self):
        a,tx,wall=self.committed();ev=list(self.evidence(a,tx,wall));ev[5]=replace(ev[5],exact_label_verified=False)
        self.assertIsNone(a.prepare_departure(*ev,477,wall_time=wall+3));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_wrong_raw_route(self):
        a,tx,wall=self.committed();ev=list(self.evidence(a,tx,wall));ev[3]=dict(ev[3],Route=[ms(f.C),ms(f.C)])
        self.assertIsNone(a.prepare_departure(*ev,477,wall_time=wall+3));self.assertEqual(a.phase,Phase.BLOCKED)

if __name__=='__main__':unittest.main()
