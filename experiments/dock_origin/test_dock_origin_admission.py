import json,tempfile,unittest,datetime
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
from elite_task_plan import parse_task,DockOriginTask,Task
from route_task_orchestrator import RouteTask,Resources,Phase
from dock_origin_admission import AdmissionEvidence,admit,validate
from route_single_claim_candidate import Bridge,Context,checkpoint_bytes,digest
from route_registry_candidate import Registry,Migration
from trade_snapshot_adapter import Batch,Cursor,Record,JournalState,Rejected,update_context
from trade_task_orchestrator import Evidence,Preview,Phase as TradePhase
from trade_task_runtime import ScreenshotFixture,DialogProof,ForegroundProof
from game_hud_diagnostic import Window,TITLE,PROCESS
from dedicated_route_fence import Scope
from EDAP_data import FlagsDocked,FlagsInMainShip,Flags2SupercruiseAssistActive
from test_route_registry_candidate import png

FILE='Journal.synthetic.01.log';SYSTEM='Synthetic System';STATION='Synthetic Station';MARKET=123;ADDRESS=456;SHIP=6
def row(t,event,**data):return {'timestamp':datetime.datetime.fromtimestamp(t,datetime.timezone.utc).isoformat(),'event':event,**data}
def task_raw(side='buy'):
    stage=dict(kind=side,system=SYSTEM,station=STATION,market=MARKET,commodity='waterpurifiers',amount=1,unit_price=20)
    if side=='buy':stage['budget']=20
    return {'version':2,'origin':dict(kind='verified_dock',system=SYSTEM,system_address=ADDRESS,station=STATION,market=MARKET,ship_id=SHIP,service_policy='trade_only_no_service_claim'),
            'stages':[stage],'stop':dict(cycles=1,max_seconds=60,max_age=2,min_fuel=1,credit_reserve=100)}
def fixture(side='buy'):
    file=FILE
    records=(Record(file,0,1,row(90,'Fileheader')),
             Record(file,50,2,row(91,'LoadGame',Ship='type6',ShipID=SHIP)),
             Record(file,100,3,row(92,'Loadout',Ship='type6',ShipID=SHIP,CargoCapacity=20,FuelCapacity={'Main':16},Modules=[{'Slot':'FrameShiftDrive','Item':'int_hyperdrive_overcharge_size4_class5'}])),
             Record(file,200,4,row(94,'Docked',StarSystem=SYSTEM,SystemAddress=ADDRESS,StationName=STATION,MarketID=MARKET,Taxi=False,Multicrew=False,StationServices=['commodities'])))
    cursor=Cursor(file,300,4,'a'*64)
    batch=Batch(records,cursor)
    cargo_count=0 if side=='buy' else 1
    cargo=row(95,'Cargo',Vessel='Ship',Count=cargo_count,Inventory=[] if side=='buy' else [{'Name':'waterpurifiers','Count':1,'Stolen':0}])
    status=row(100,'Status',Flags=FlagsDocked|FlagsInMainShip,Flags2=0,GuiFocus=0,Fuel={'FuelMain':10},Balance=2000,Cargo=cargo_count)
    w=Window(12,34,TITLE,PROCESS,True,True,False,(0,0,200,100))
    e=AdmissionEvidence(Scope(records[1].identity,12,34,SHIP),batch,Batch((),cursor),file,file,w,w,
                        (status,100.),(cargo,95.),(dict(status),100.),(dict(cargo),95.),
                        Resources(10,2000,10,SHIP),10,100.,False)
    return e

class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);(self.root/'ledgers').mkdir()
        self.reg=Registry(self.root);self.reg.initialize()
        self.reg.reconcile(Migration(self.reg.current_generation(),self.reg.inspect(),True,True,True,True))
        self.task=parse_task(json.dumps(task_raw()));self.route=RouteTask(self.task,None,enable_trade=True)
        self.e=fixture();self.clock=10.;self.wall=100.
        self.path=self.root/'route-checkpoint.json';self.base=checkpoint_bytes(self.route,0);self.path.write_bytes(self.base)
        self.owner=self.reg.open_route('synthetic-dock',self.task.digest,0,digest(self.base))
    def tearDown(self):self.temp.cleanup()
    def admit(self,**changes):
        args=dict(route=self.route,registry=self.reg,owner=self.owner,revision=0,evidence=self.e,
                  clock=lambda:self.clock,wall_clock=lambda:self.wall)
        args.update(changes);return admit(**args)
    def test_explicit_admission_no_fake_flight_or_service(self):
        self.assertIs(type(self.task),DockOriginTask);self.assertEqual(self.route.phase,Phase.DOCK_ORIGIN_ADMISSION)
        self.assertIsNone(self.route.trade_origin(self.owner));self.assertIsNone(self.route.station)
        p=self.admit()
        self.assertEqual(self.route.phase,Phase.TRADE_READY);self.assertEqual(self.route.index,0)
        self.assertEqual(self.route.arrivals,[]);self.assertIsNone(self.route.station)
        self.assertEqual(p.origin.provenance,'verified_dock_origin_trade_only_no_service_claim')
        self.assertFalse(p.authorizes_input)
        self.assertEqual(self.path.read_bytes(),checkpoint_bytes(self.route,1))
        self.assertEqual(self.reg._read()['route']['checkpoint_revision'],1)
        self.assertEqual(self.reg._read()['route']['last_reserved_revision'],0)
        self.assertEqual(self.route.trade_origin(self.owner),p.origin)
        self.assertIsNone(self.route.trade_origin(replace(self.owner,nonce='wrong')))
        self.assertIsNone(self.route.authorize_trade(None,None,None,10,wall_time=100,foreground=True))
        self.assertFalse(self.route.observe_trade('',None,None,None,None,10,wall_time=100,foreground=True))
        self.assertEqual(self.reg.inspect(),())
        with self.assertRaises(Rejected):self.admit()
    def test_parser_v1_unchanged_and_v2_must_be_explicit(self):
        raw=task_raw();raw['version']=1;raw.pop('origin')
        with self.assertRaises(Rejected):parse_task(json.dumps(raw))
        for mutation in (
            lambda d:d['origin'].update(service_policy='service_complete'),
            lambda d:d['origin'].update(system_address=True),
            lambda d:d['stages'].append(dict(d['stages'][0])),
            lambda d:d['stages'][0].update(station='Other'),
            lambda d:d['stop'].update(cycles=2),
            lambda d:d['stages'][0].update(kind='dock')):
            d=task_raw();mutation(d)
            with self.assertRaises(Rejected):parse_task(json.dumps(d))
        v1=dict(version=1,stages=[dict(kind='fly_to_system',system=SYSTEM),
           dict(kind='fly_to_station',system=SYSTEM,station=STATION,market=MARKET),
           dict(kind='dock',system=SYSTEM,station=STATION,market=MARKET)],stop=task_raw()['stop'])
        a=RouteTask(parse_task(json.dumps(v1)),None)
        self.assertIs(type(a.task),Task);self.assertEqual(a.phase,Phase.JUMP_READY)
        self.assertNotIn('dock_admission',a.checkpoint())
    def test_actual_docked_not_location_required(self):
        b=self.e.session;r=b.records[-1]
        d=dict(r.data,event='Location',Docked=True)
        e=replace(self.e,session=replace(b,records=b.records[:-1]+(replace(r,data=d),)))
        with self.assertRaises(Rejected):self.admit(evidence=e)
        self.assertEqual(self.route.phase,Phase.UNCERTAIN);self.assertIsNone(self.route.dock_admission)
        self.assertEqual(self.reg._read()['route']['last_reserved_revision'],0)
        with self.assertRaises(Rejected):self.reg.begin_review(self.owner)
        fresh=RouteTask(self.task,None,enable_trade=True)
        with self.assertRaises(Rejected):self.admit(route=fresh)
    def test_scope_and_window_mismatch(self):
        for e in (replace(self.e,scope=replace(self.e.scope,session_identity='old')),
                  replace(self.e,after=replace(self.e.after,pid=999)),
                  replace(self.e,before=replace(self.e.before,foreground=False),after=replace(self.e.after,foreground=False)),
                  replace(self.e,other_assists=True)):
            with self.assertRaises((Rejected,RuntimeError)):validate(self.task,e,self.owner,0,10,100)
    def test_torn_session_rollover_unread_rejected(self):
        b=self.e.session
        for e in (replace(self.e,tail=replace(self.e.tail,pending_line=True)),
                  replace(self.e,latest_file_after='Journal.other.01.log'),
                  replace(self.e,session=replace(b,capped=True)),
                  replace(self.e,session=replace(b,records=b.records[:-1]+(replace(b.records[-1],sequence=8),)))):
            with self.assertRaises(Rejected):validate(self.task,e,self.owner,0,10,100)
    def test_intervening_transaction_rejected(self):
        b=self.e.session;r=Record(FILE,300,5,row(99,'MarketBuy',MarketID=MARKET))
        cursor=Cursor(FILE,400,5,'b'*64)
        e=replace(self.e,session=Batch(b.records+(r,),cursor),tail=Batch((),cursor))
        with self.assertRaises(Rejected):self.admit(evidence=e)
    def test_wrong_ship_dock_market_rejected(self):
        b=self.e.session;r=b.records[-1]
        for data in (dict(r.data,MarketID=999),dict(r.data,SystemAddress=999),dict(r.data,Taxi=True),
                     dict(r.data,StationServices=[])):
            e=replace(self.e,session=replace(b,records=b.records[:-1]+(replace(r,data=data),)))
            with self.assertRaises(Rejected):validate(self.task,e,self.owner,0,10,100)
        with self.assertRaises(Rejected):validate(self.task,replace(self.e,scope=replace(self.e.scope,ship_id=999)),self.owner,0,10,100)
    def test_unsafe_stale_and_torn_snapshots_rejected(self):
        status,mtime=self.e.status
        for d in (dict(status,Flags=FlagsDocked),dict(status,Flags2=Flags2SupercruiseAssistActive),
                  dict(status,GuiFocus=2),dict(status,Balance=0),dict(status,Cargo=1),
                  dict(status,Fuel={'FuelMain':0})):
            e=replace(self.e,status=(d,mtime),status_again=(d,mtime))
            with self.assertRaises(Rejected):validate(self.task,e,self.owner,0,10,100)
        for e in (replace(self.e,status_again=(dict(status),99.)),
                  replace(self.e,observed_at=9.),
                  replace(self.e,cargo=(self.e.cargo[0],110.),cargo_again=(self.e.cargo[0],110.))):
            with self.assertRaises(Rejected):validate(self.task,e,self.owner,0,10,100)
    def test_sale_inventory_must_exist(self):
        sale=parse_task(json.dumps(task_raw('sell')))
        with self.assertRaises(Rejected):validate(sale,self.e,self.owner,0,10,100)
        p,_,_=validate(sale,fixture('sell'),self.owner,0,10,100)
        self.assertEqual(p.task_digest,sale.digest)
    def test_owner_and_preexisting_checkpoint_mismatch(self):
        with self.assertRaises(Rejected):self.admit(owner=replace(self.owner,nonce='wrong'))
        self.assertEqual(self.path.read_bytes(),self.base);self.assertEqual(self.reg._read()['route']['last_reserved_revision'],-1)
        self.assertEqual(self.route.phase,Phase.DOCK_ORIGIN_ADMISSION)
    def test_crash_after_admission_reservation_blocks_review(self):
        # Fault injection at route checkpoint write only, after manifest reserve.
        orig=__import__('os').replace
        def fail_route(a,b):
            if Path(b)==self.path:raise RuntimeError('synthetic route publish failure')
            return orig(a,b)
        with patch('dock_origin_admission.os.replace',side_effect=fail_route):
            with self.assertRaises(RuntimeError):self.admit()
        self.assertEqual(self.path.read_bytes(),self.base)
        self.assertEqual(self.reg._read()['route']['last_reserved_revision'],0)
        self.assertEqual(self.route.phase,Phase.UNCERTAIN)
        with self.assertRaises(Rejected):self.reg.begin_review(self.owner)
        with self.assertRaises(Rejected):self.admit()
    def test_crash_after_file_before_manifest_no_restore(self):
        with patch.object(self.reg,'advance_route',side_effect=RuntimeError('synthetic crash')):
            with self.assertRaises(RuntimeError):self.admit()
        self.assertNotEqual(self.path.read_bytes(),self.base)
        self.assertEqual(self.reg._read()['route']['checkpoint_revision'],0)
        self.assertEqual(self.route.phase,Phase.UNCERTAIN)
        with self.assertRaises(Rejected):self.reg.begin_review(self.owner)
        with self.assertRaises(Rejected):self.admit()
    def test_restart_cannot_reconstruct_admitted_route_from_task(self):
        p=self.admit();fresh_route=RouteTask(self.task,None,enable_trade=True)
        self.assertEqual(fresh_route.phase,Phase.DOCK_ORIGIN_ADMISSION)
        with self.assertRaises(Rejected):self.admit(route=fresh_route,registry=Registry(self.root),revision=1)
        self.assertEqual(self.route.dock_admission,p)
    def test_actual_owned_bridge_one_trade_commit_no_service_claim(self):
        self.admit()
        a=self.route;case=self
        self.clock=11.;self.wall=101.
        c=a.cursor;d=self.e.session.records[-1]
        m=Record(FILE,c.offset,c.sequence+1,row(101,'Market',MarketID=MARKET,StarSystem=SYSTEM,StationName=STATION))
        cursor=Cursor(FILE,c.offset+100,c.sequence+1,'next-anchor')
        before=Batch((m,),cursor);ctx=update_context(JournalState(),self.e.session.records+(m,))
        market=dict(m.data,Items=[dict(Name='waterpurifiers',BuyPrice=20,SellPrice=0,Stock=10,Demand=0)])
        status=dict(self.e.status[0],timestamp=row(101,'Status')['timestamp'],GuiFocus=5)
        cargo=self.e.cargo[0];preview=Preview('fake',101,MARKET,'buy','waterpurifiers',1,20,20,True,True)
        e=Evidence(market,status,cargo,ctx,cursor,d,m,preview);post=[None];current=[status]
        class Reader:
            def evidence(self,p):return replace(e,preview=p)
            def post(self,baseline):return post[0]
        def verify(f):return DialogProof(f.digest,f.window_id,f.captured_at,'EliteDangerous64.exe',
                   True,True,MARKET,STATION,SYSTEM,'buy','waterpurifiers',1,20,20)
        bridge=Bridge(a,self.reg,self.owner,1,Reader(),read_before_batch=lambda cur:before,
                context=lambda:Context(Resources(case.clock,current[0]['Balance'],10,SHIP),case.clock,True),
                dialog_verifier=verify,foreground_verifier=lambda:ForegroundProof(12,'EliteDangerous64.exe',True,case.wall),
                clock=lambda:case.wall)
        shot=ScreenshotFixture(png(200,100),101,12,200,100)
        p=bridge.prepare(shot);calls=[]
        bridge.submit_once(shot,lambda permit:calls.append(permit.token))
        self.clock=12.;self.wall=102.
        rec=Record(FILE,cursor.offset,cursor.sequence+1,row(102,'MarketBuy',MarketID=MARKET,Type='waterpurifiers',Count=1,BuyPrice=20,TotalCost=20))
        after=Batch((rec,),Cursor(FILE,cursor.offset+100,cursor.sequence+1,'after'))
        current[0]=dict(status,timestamp=row(102,'Status')['timestamp'],Balance=1980,Cargo=1)
        post[0]=(after,current[0],row(102,'Cargo',Vessel='Ship',Count=1,Inventory=[{'Name':'waterpurifiers','Count':1,'Stolen':0}]))
        l=bridge.observe_once()
        self.assertEqual(l.task.phase,TradePhase.COMMITTED);self.assertEqual(a.phase,Phase.COMPLETE)
        self.assertEqual(calls,[p.task.token]);self.assertEqual(a.arrivals,[]);self.assertIsNone(a.station)
        self.assertEqual(self.reg._read()['route']['checkpoint_revision'],2)
        self.assertEqual(a.trade_commits[0]['task']['event_id'],rec.identity)


    def make_bridge_stub(self):
        return Bridge(self.route,self.reg,self.owner,1,object(),read_before_batch=lambda cur:None,
                      context=lambda:None,dialog_verifier=lambda x:None,foreground_verifier=lambda:None,
                      clock=lambda:self.wall)
    def test_fabricated_admission_without_registry_consumed_generation_refused(self):
        # Even with an otherwise valid pure proof, a caller cannot bypass
        # actual manifest generation consumption using advance_route alone.
        proof,lo,rs=validate(self.task,self.e,self.owner,0,10,100)
        self.assertTrue(self.route._accept_dock_admission(proof,lo,rs,10,100))
        new=checkpoint_bytes(self.route,1);self.path.write_bytes(new)
        self.reg.advance_route(self.owner,0,digest(self.base),1,digest(new))
        with self.assertRaisesRegex(Rejected,'consumed'):self.make_bridge_stub()
    def test_dedicated_mismatched_admission_scope_refused(self):
        from dedicated_route_fence import DedicatedCoordinator,Fence,Evidence as ScopeEvidence,Quiescence
        self.admit();b=self.make_bridge_stub()
        froot=self.root/'fence';froot.mkdir();f=Fence(froot);f.mode.write_text('{"version":1,"mode":"legacy"}')
        wrong=replace(self.e.scope,pid=999)
        co=DedicatedCoordinator.arm(f,self.reg,self.owner,wrong,Quiescence(True,True,True,True,True),
             evidence_reader=lambda:ScopeEvidence(wrong,10,True,True,True,False,False,True),clock=lambda:10)
        with self.assertRaisesRegex(Rejected,'scope mismatch'):co.prepare_fake(b,None)
        self.assertEqual(self.reg.inspect(),())
    def test_post_admission_cargo_change_refused_before_any_ledger(self):
        self.admit();a=self.route;self.clock=11.;self.wall=101.
        c=a.cursor;d=self.e.session.records[-1]
        m=Record(FILE,c.offset,c.sequence+1,row(101,'Market',MarketID=MARKET,StarSystem=SYSTEM,StationName=STATION))
        cursor=Cursor(FILE,c.offset+100,c.sequence+1,'next-anchor')
        before=Batch((m,),cursor);ctx=update_context(JournalState(),self.e.session.records+(m,))
        market=dict(m.data,Items=[dict(Name='waterpurifiers',BuyPrice=20,SellPrice=0,Stock=10,Demand=0)])
        status=dict(self.e.status[0],timestamp=row(101,'Status')['timestamp'],GuiFocus=5,Cargo=1)
        cargo=row(101,'Cargo',Vessel='Ship',Count=1,Inventory=[{'Name':'waterpurifiers','Count':1,'Stolen':0}])
        preview=Preview('fake',101,MARKET,'buy','waterpurifiers',1,20,20,True,True)
        e=Evidence(market,status,cargo,ctx,cursor,d,m,preview)
        b=Bridge(a,self.reg,self.owner,1,object(),read_before_batch=lambda _:before,
                 context=lambda:Context(Resources(11,2000,10,SHIP),11,True),
                 dialog_verifier=lambda _:None,foreground_verifier=lambda:None,clock=lambda:101)
        with self.assertRaisesRegex(Rejected,'cargo/resources changed'):b.preflight(e,101,'prepare')
        self.assertEqual(self.reg.inspect(),())


    def test_actual_complete_line_reader_synthetic_file(self):
        from trade_snapshot_adapter import read_events
        folder=self.root/'synthetic-journal';folder.mkdir()
        (folder/FILE).write_text(''.join(json.dumps(r.data)+'\n' for r in self.e.session.records),encoding='utf-8')
        b=read_events(folder,Cursor(FILE))
        tail=read_events(folder,b.cursor,max_records=1)
        scope=replace(self.e.scope,session_identity=b.records[1].identity)
        e=replace(self.e,session=b,tail=tail,scope=scope)
        p=self.admit(evidence=e)
        self.assertEqual(p.origin.dock_identity,b.records[-1].identity)
        self.assertEqual(p.cursor,b.cursor)

if __name__=='__main__':unittest.main()
