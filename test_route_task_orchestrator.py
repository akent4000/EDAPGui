"""Offline replay of actual gameplay milestone shapes. No live actions."""
import unittest,json,datetime
from dataclasses import replace
from route_task_orchestrator import RouteTask,Resources,Phase
from multi_jump_sequence import AlignmentProof,ClearanceProof
from elite_task_plan import parse_task
from trade_snapshot_adapter import Batch,JournalState,Record,Cursor
import trade_task_orchestrator as trade
from EDAP_data import FlagsInMainShip,FlagsDocked
from test_multi_jump_sequence import (A,B,C,BASE,ROUTE,LOADOUT,WALL,obs,evidence,start,arrival,target)
from test_station_task_orchestrator import (NAME,MARKET,LOCALE,BALANCE,o,menu,native,warning,panel,drop,exit,request,grant,docked,service)
from station_service_validation import EVENT
from EDAP_data import FlagsFsdCharging,FlagsFsdJump,FlagsFsdCooldown

def task(trade=False,**stop):
    stages=[{'kind':'fly_to_system','system':C.name},{'kind':'fly_to_station','system':C.name,'station':NAME,'market':MARKET},{'kind':'dock','system':C.name,'station':NAME,'market':MARKET}]
    if trade:stages.append({'kind':'buy','system':C.name,'station':NAME,'market':MARKET,'commodity':'silver','amount':1,'unit_price':100,'budget':100})
    return parse_task(json.dumps({'version':1,'stages':stages,'stop':dict({'cycles':1,'max_seconds':1800,'max_age':1,'min_fuel':8,'credit_reserve':1_000_000},**stop)}))
def je(t,ob,cursor=BASE,events=()):
    stamp=datetime.datetime.fromtimestamp(WALL+t,datetime.timezone.utc).isoformat()
    return replace(evidence(ob,cursor,tuple(dict(ev,timestamp=stamp) for ev in events)),observed_at=t,wall_time=WALL+t)
def rs(t,fuel=62.46,balance=BALANCE):return Resources(t,balance,fuel,LOADOUT.ship_id)
def so(t,*,fuel=60.075146,balance=BALANCE,**kw):
    ob=o(t,balance=balance,**kw)
    return replace(ob,flight=replace(ob.flight,status=dict(ob.flight.status,FuelMain=fuel)))

class TestRoute(unittest.TestCase):
    def make(self,trade=False,**kw):return RouteTask(task(trade),LOCALE,allow_verified_repair_rounding=True,**kw)
    def begin(self,a):self.assertTrue(a.begin(je(0,obs()),rs(0),0),a.reason)
    def jump(self,a,origin,dest,next_dest,t,*,mode='guarded_runtime',fuel=62.46,used=.20846,raw=ROUTE):
        tok=a.authorize_jump(je(t,obs(origin,dest,raw,fuel=fuel),a.cursor),rs(t,fuel),AlignmentProof(dest,t,True,True,'synthetic verified HUD'),t,mode=mode)
        self.assertIsNotNone(tok,a.reason);self.assertEqual(a.checkpoint()['pending_jump']['mode'],mode)
        def feed(t,ob,events=()):
            self.assertTrue(a.observe_jump(tok,je(t,ob,a.cursor,events),rs(t,ob.fuel_main),t),a.reason)
        feed(t+1,obs(origin,dest,raw,FlagsFsdCharging,fuel))
        feed(t+2,obs(origin,dest,raw,FlagsFsdJump,fuel),(start(dest),))
        final=() if next_dest is None else raw
        seq=((target(next_dest),) if next_dest is not None else ({'event':'NavRouteClear'},))+(arrival(dest,used,fuel-used),)
        feed(t+3,obs(dest,next_dest,final,FlagsFsdCooldown,fuel-used),seq)
        feed(t+4,obs(dest,next_dest,final,fuel=fuel-used))
        self.assertEqual(a.phase,Phase.ARRIVAL_CLEARANCE)
        self.assertTrue(a.confirm_clearance(je(t+5,obs(dest,next_dest,final,fuel=fuel-used),a.cursor),rs(t+5,fuel-used),ClearanceProof(dest,t+5,True,False,'mock independent clearance'),t+5),a.reason)
    def jumps(self,a):
        self.begin(a);self.jump(a,A,B,C,1);self.jump(a,B,C,None,10,mode='supervised_operator',fuel=62.25154,used=1.00154)
        self.assertEqual(a.phase,Phase.STATION_READY);self.assertEqual(a.index,1)
    def station(self,a):
        self.jumps(a)
        def here(t,**kw):return so(t,**kw),rs(t,kw.get('fuel',60.075146),kw.get('balance',BALANCE))
        ob,r=here(20,selected=False,proof=False)
        self.assertTrue(a.enter_station(ob,r,Batch((),a.cursor),20),a.reason)
        ob,r=here(21,selected=False,proof=False,focus=2)
        tok=a.authorize_selection(ob,r,menu(21,'lock'),21,batch=Batch((),a.cursor));self.assertIsNotNone(tok,a.reason)
        ob,r=here(22);self.assertTrue(a.confirm_selection(tok,ob,r,22,batch=Batch((),a.cursor)))
        ob,r=here(23,focus=2);tok=a.authorize_sca_arm(ob,r,menu(23,'sca','not_armed'),23,batch=Batch((),a.cursor));self.assertIsNotNone(tok)
        ob,r=here(24);self.assertTrue(a.confirm_sca_armed(tok,ob,r,native(24),24,batch=Batch((),a.cursor)))
        ob,r=here(25);tok=a.authorize_alignment(ob,r,25,batch=Batch((),a.cursor));self.assertIsNotNone(tok)
        ob,r=here(26,sca=True);self.assertTrue(a.confirm_alignment(tok,ob,r,'native_sca_handoff',26,batch=Batch((),a.cursor)))
        ob,r=here(40);self.assertTrue(a.observe_station(ob,r,Batch((),a.cursor),40,warning(40)),a.reason)
        ob,r=here(41);self.assertTrue(a.begin_recovery(ob,r,warning(41),41,batch=Batch((),a.cursor)))
        for t in (50,51,52,53):
            ob,r=here(t);self.assertTrue(a.observe_recovery(ob,r,warning(t,'center_needed',70.8 if t==50 else 30,.25,True,True),t,completed_supervised_step=t==50,batch=Batch((),a.cursor)),a.reason)
        self.assertTrue(a.supervised_recovery)
        ob,r=here(54,focus=2);tok=a.authorize_sca_arm(ob,r,menu(54,'sca','not_armed'),54,batch=Batch((),a.cursor));self.assertIsNotNone(tok,a.reason)
        ob,r=here(55);self.assertTrue(a.confirm_sca_armed(tok,ob,r,native(55),55,batch=Batch((),a.cursor)))
        ob,r=here(56);tok=a.authorize_alignment(ob,r,56,batch=Batch((),a.cursor));self.assertIsNotNone(tok)
        ob,r=here(57,sca=True);self.assertTrue(a.confirm_alignment(tok,ob,r,'native_sca_handoff',57,batch=Batch((),a.cursor)))
        def event(t,ev,**kw):
            ob,r=here(t,**kw)
            batch=evidence(obs(),a.cursor,(ev,)).batch
            self.assertTrue(a.observe_station(ob,r,batch,t),a.reason)
        event(100,drop(),sca=True)
        event(103,exit(),sc=False)
        ob,r=here(104,sc=False);self.assertTrue(a.observe_station(ob,r,Batch((),a.cursor),104),a.reason)
        ob,r=here(380,sc=False,focus=2);tok=a.authorize_docking(ob,r,panel(),380,batch=Batch((),a.cursor));self.assertIsNotNone(tok,a.reason)
        event(381,request(),sc=False);event(381.1,grant(),sc=False)
        event(467,docked(),sc=False,docked=True)
        self.assertEqual(a.index,2)
        return here,event
    def finish(self,a):
        here,event=self.station(a);balance=BALANCE
        for t,action,cost,debit,stamp in [(469,'refuel',224,224,'19:43:36'),(471,'repair',11022,11021,'19:44:03'),(473,'restock',25,25,'19:44:27')]:
            ob,r=here(t,sc=False,docked=True,balance=balance)
            tok=a.authorize_service(ob,r,service(t,action,cost,balance),t,batch=Batch((),a.cursor));self.assertIsNotNone(tok,a.reason)
            data={'event':EVENT[action],'Cost':cost,'timestamp':'2026-12-27T'+stamp+'Z'}
            if action=='refuel':data['Amount']=4.463666
            event(t+.5,data,sc=False,docked=True,balance=balance)
            balance-=debit
            ob,r=here(t+1,sc=False,docked=True,balance=balance)
            self.assertTrue(a.observe_station(ob,r,Batch((),a.cursor),t+1) if action!='restock' or (a.task.total==3 or a.enable_trade) else not a.observe_station(ob,r,Batch((),a.cursor),t+1),a.reason)
    def test_full_milestone_replay(self):
        a=self.make();self.finish(a);cp=a.checkpoint();self.assertEqual(a.phase,Phase.COMPLETE,a.reason)
        self.assertEqual(cp['index'],3);self.assertEqual([x['mode'] for x in cp['arrivals']],['guarded_runtime','supervised_operator'])
        self.assertTrue(cp['supervised_recovery']);self.assertFalse(cp['autonomous_route_verified'])
        self.assertEqual(cp['station']['servicing']['actual_total'],11270)
        self.assertFalse(cp['automatic_resume']);json.dumps(cp)
    def test_next_trade_blocked_not_claimed_complete(self):
        a=self.make(True);self.finish(a);self.assertEqual(a.phase,Phase.BLOCKED)
        self.assertEqual(a.index,3);self.assertEqual(a.checkpoint()['pending_stages'][0]['kind'],'buy')
    def test_failed_attempt_cannot_resume_supervised_retry(self):
        a=self.make();self.begin(a)
        token=a.authorize_jump(je(1,obs(),a.cursor),rs(1),AlignmentProof(B,1,True,True,'mock'),1)
        self.assertIsNotNone(token);a.stop('Status timestamp/session disagreement')
        self.assertEqual(a.phase,Phase.UNCERTAIN)
        self.assertIsNone(a.authorize_jump(je(2,obs(),a.cursor),rs(2),AlignmentProof(B,2,True,True,'mock'),2,mode='supervised_operator'))
        self.assertEqual(a.checkpoint()['pending_jump']['target']['name'],B.name)
    def test_wrong_system_and_stale_or_wrong_resources(self):
        for e,r in [(je(0,obs(raw=(A,B))),rs(0)),(je(0,obs()),rs(-1)),(je(0,obs()),rs(0,balance=1)),(je(0,obs()),rs(0,fuel=61))]:
            a=self.make();self.assertFalse(a.begin(e,r,0));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_wrong_arrival_no_token_retry(self):
        a=self.make();self.begin(a)
        tok=a.authorize_jump(je(1,obs(),a.cursor),rs(1),AlignmentProof(B,1,True,True,'mock'),1)
        self.assertFalse(a.observe_jump(tok,je(2,obs(flags=FlagsFsdJump),a.cursor,(start(C),)),rs(2),2))
        self.assertEqual(a.phase,Phase.UNCERTAIN)
    def trade_fixture(self,a,t=475):
        wall=WALL+20000
        stamp=datetime.datetime.fromtimestamp(wall,datetime.timezone.utc).isoformat()
        d=a.station._docked_record
        dr=Record(a.cursor.file,100,a.station._docked_cursor.sequence,d)
        data={'event':'Market','timestamp':stamp,'MarketID':MARKET,'StationName':NAME,'StarSystem':C.name}
        mr=Record(a.cursor.file,a.cursor.offset,a.cursor.sequence+1,data)
        cur=replace(a.cursor,sequence=mr.sequence,offset=mr.offset+100)
        batch=Batch((mr,),cur)
        context=JournalState(MARKET,True,784,LOADOUT.ship_id,cur.sequence,mr.time)
        mq=dict(data,Items=[{'Name':'$silver_name;','BuyPrice':100,'SellPrice':0,'Stock':10,'Demand':1}])
        status={'event':'Status','timestamp':stamp,'Flags':FlagsInMainShip|FlagsDocked,'Flags2':0,'GuiFocus':5,'Balance':215317879,'Cargo':0,'Fuel':{'FuelMain':60.075146}}
        cargo={'event':'Cargo','timestamp':stamp,'Vessel':'Ship','Inventory':[],'Count':0}
        preview=trade.Preview('mock-frame',wall,MARKET,'buy','silver',1,100,100,True,True)
        return trade.Evidence(mq,status,cargo,context,cur,dr,mr,preview),batch,wall
    def test_opt_in_trade_after_services_exact_commit(self):
        a=self.make(True,enable_trade=True);self.finish(a)
        self.assertEqual(a.phase,Phase.TRADE_READY);self.assertEqual(a.index,3)
        e,batch,wall=self.trade_fixture(a)
        tok=a.authorize_trade(e,rs(475,60.075146,215317879),batch,475,wall_time=wall,foreground=True)
        self.assertIsNotNone(tok,a.reason);self.assertEqual(a.phase,Phase.TRADE_PENDING)
        self.assertEqual(a.index,3);self.assertIsNotNone(a.checkpoint()['pending_trade'])
        self.assertIsNone(a.authorize_trade(e,rs(475,60.075146,215317879),batch,475,wall_time=wall,foreground=True))
        stamp=datetime.datetime.fromtimestamp(wall+1,datetime.timezone.utc).isoformat()
        rec=Record(a.cursor.file,a.cursor.offset,a.cursor.sequence+1,{'event':'MarketBuy','timestamp':stamp,'MarketID':MARKET,'Type':'silver','Count':1,'BuyPrice':100,'TotalCost':100})
        b=Batch((rec,),replace(a.cursor,offset=a.cursor.offset+100,sequence=rec.sequence))
        status=dict(e.status_json,timestamp=stamp,Balance=215317779,Cargo=1)
        cargo=dict(e.cargo_json,timestamp=stamp,Inventory=[{'Name':'silver','Count':1,'Stolen':0}],Count=1)
        self.assertTrue(a.observe_trade(tok.token,rs(476,60.075146,215317779),b,status,cargo,476,wall_time=wall+1,foreground=True),a.reason)
        self.assertEqual(a.phase,Phase.COMPLETE);self.assertEqual(a.index,4)
        self.assertEqual(a.checkpoint()['trade_commits'][0]['task']['actual_quantity'],1)
        json.dumps(a.checkpoint())
    def test_trade_failure_remains_pending_and_uncertain(self):
        a=self.make(True,enable_trade=True);self.finish(a);e,batch,wall=self.trade_fixture(a)
        tok=a.authorize_trade(e,rs(475,60.075146,215317879),batch,475,wall_time=wall,foreground=True)
        self.assertIsNotNone(tok,a.reason)
        self.assertFalse(a.observe_trade(tok.token,rs(476,60.075146,215317879),Batch((),a.cursor),e.status_json,e.cargo_json,476,wall_time=wall+1,foreground=False))
        self.assertEqual(a.phase,Phase.UNCERTAIN);self.assertEqual(a.index,3);self.assertIsNotNone(a.checkpoint()['pending_trade'])
    def test_trade_early_refused_no_action(self):
        a=self.make(True,enable_trade=True);self.station(a);e,batch,wall=self.trade_fixture(a)
        self.assertIsNone(a.authorize_trade(e,rs(475,60.075146,215317879),batch,475,wall_time=wall,foreground=True))
        self.assertEqual(a.index,2);self.assertEqual(a.phase,Phase.STATION)
    def test_station_service_early_trade_block(self):
        a=self.make();here,event=self.station(a)
        ob,r=here(469,sc=False,docked=True)
        self.assertFalse(a.observe_station(ob,r,evidence(obs(),a.cursor,({'event':'MarketBuy'},)).batch,469))
        self.assertNotEqual(a.phase,Phase.COMPLETE);self.assertEqual(a.index,2)
if __name__=='__main__':unittest.main()
