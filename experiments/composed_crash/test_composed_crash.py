"""Synthetic subprocess crash matrix across composed real coordinator modules.
No live game APIs, files, inputs, registry, or production paths.
"""
from pathlib import Path
import sys, json, os, tempfile, subprocess, unittest, datetime, cv2, numpy as np
from dataclasses import replace
from unittest.mock import patch
here=Path(__file__).resolve().parent
public=Path(os.environ['EDAP_PUBLIC_SOURCE']).resolve()
sys.path.append(str(public))
from dock_origin_admission import admit,AdmissionEvidence
from route_registry_candidate import Registry,Owner,Migration
from route_single_claim_candidate import Bridge,Context,checkpoint_bytes,digest
from elite_task_plan import parse_task
from route_task_orchestrator import RouteTask,Resources,Phase as RoutePhase
from trade_task_orchestrator import Evidence,Preview,Phase
from trade_task_runtime import ScreenshotFixture,DialogProof,ForegroundProof
from trade_snapshot_adapter import Record,Cursor,Batch,JournalState,update_context,Rejected
from dedicated_route_fence import DedicatedCoordinator,Fence,Evidence as ScopeEvidence,Quiescence,Scope
from final_observation import FinalObservationGate,FinalCapture,SyntheticProfile,ROLES

from game_hud_diagnostic import Window,TITLE,PROCESS
from EDAP_data import FlagsDocked,FlagsInMainShip

FILE='Journal.synthetic.01.log';SYSTEM='Synthetic System';STATION='Synthetic Station';MARKET=123;ADDRESS=456;SHIP=6

def row(t,event,**data):return {'timestamp':datetime.datetime.fromtimestamp(t,datetime.timezone.utc).isoformat(),'event':event,**data}
def task_raw():
    return {'version':2,'origin':dict(kind='verified_dock',system=SYSTEM,system_address=ADDRESS,station=STATION,market=MARKET,ship_id=SHIP,service_policy='trade_only_no_service_claim'),
            'stages':[dict(kind='buy',system=SYSTEM,station=STATION,market=MARKET,commodity='waterpurifiers',amount=1,unit_price=20,budget=20)],
            'stop':dict(cycles=1,max_seconds=60,max_age=2,min_fuel=1,credit_reserve=100)}
def fixture():
    records=(Record(FILE,0,1,row(90,'Fileheader')),
             Record(FILE,50,2,row(91,'LoadGame',Ship='type6',ShipID=SHIP)),
             Record(FILE,100,3,row(92,'Loadout',Ship='type6',ShipID=SHIP,CargoCapacity=20,FuelCapacity={'Main':16},Modules=[{'Slot':'FrameShiftDrive','Item':'int_hyperdrive_overcharge_size4_class5'}])),
             Record(FILE,200,4,row(94,'Docked',StarSystem=SYSTEM,SystemAddress=ADDRESS,StationName=STATION,MarketID=MARKET,Taxi=False,Multicrew=False,StationServices=['commodities'])))
    cursor=Cursor(FILE,300,4,'a'*64); batch=Batch(records,cursor)
    cargo=row(95,'Cargo',Vessel='Ship',Count=0,Inventory=[])
    status=row(100,'Status',Flags=FlagsDocked|FlagsInMainShip,Flags2=0,GuiFocus=0,Fuel={'FuelMain':10},Balance=2000,Cargo=0)
    w=Window(12,34,TITLE,PROCESS,True,True,False,(0,0,200,100))
    return AdmissionEvidence(Scope(records[1].identity,12,34,SHIP),batch,Batch((),cursor),FILE,FILE,w,w,(status,100.),(cargo,95.),(dict(status),100.),(dict(cargo),95.),Resources(10,2000,10,SHIP),10,100.,False)
def image(outside=0):
    a=np.full((100,200,3),20,np.uint8);a[10:90,10:180]=[30,60,90];a[20:35,20:50]=[120,80,40]
    if outside:a[95,190]=[outside,200,20]
    ok,encoded=cv2.imencode('.png',a);assert ok
    return encoded.tobytes()

CRASH=79

def run(root,cut):
    root=Path(root);assert root.name.startswith('edap-synthetic-')
    (root/'ledgers').mkdir();(root/'fence').mkdir()
    reg=Registry(root);reg.initialize();reg.reconcile(Migration(reg.current_generation(),reg.inspect(),True,True,True,True))
    task=parse_task(json.dumps(task_raw()));route=RouteTask(task,None,enable_trade=True);e=fixture()
    base=checkpoint_bytes(route,0);p=root/'route-checkpoint.json';p.write_bytes(base)
    owner=reg.open_route('synthetic-composed',task.digest,0,digest(base));time=[10.,100.]
    fence=Fence(root/'fence');fence.mode.write_text('{"version":1,"mode":"legacy"}')
    evidence=lambda:ScopeEvidence(e.scope,time[0],True,True,True,False,False,True)
    co=DedicatedCoordinator.arm(fence,reg,owner,e.scope,Quiescence(True,True,True,True,True),evidence_reader=evidence,clock=lambda:time[0])
    admit(route,reg,owner,0,e,clock=lambda:time[0],wall_clock=lambda:time[1]);assert route.phase==RoutePhase.TRADE_READY
    def stop(name):
        if cut==name:os._exit(CRASH)
    stop('admitted')
    time[:]=[11.,101.];c=route.cursor;d=e.session.records[-1]
    m=Record(FILE,c.offset,c.sequence+1,row(101,'Market',MarketID=MARKET,StarSystem=SYSTEM,StationName=STATION))
    cursor=Cursor(FILE,c.offset+100,c.sequence+1,'next-anchor');before=Batch((m,),cursor)
    ctx=update_context(JournalState(),e.session.records+(m,));market=dict(m.data,Items=[dict(Name='waterpurifiers',BuyPrice=20,SellPrice=0,Stock=10,Demand=0)])
    status=dict(e.status[0],timestamp=row(101,'Status')['timestamp'],GuiFocus=5)
    preview=Preview('fake',101,MARKET,'buy','waterpurifiers',1,20,20,True,True)
    ev=Evidence(market,status,e.cargo[0],ctx,cursor,d,m,preview);post=[None];current=[status]
    class Reader:
        def evidence(self,p):return replace(ev,preview=p)
        def post(self,baseline):return post[0]
    def verify(f):return DialogProof(f.digest,f.window_id,f.captured_at,'EliteDangerous64.exe',True,True,MARKET,STATION,SYSTEM,'buy','waterpurifiers',1,20,20)
    profile=SyntheticProfile('synthetic:composed',200,100,(10,10,180,90),tuple((name,(20+i,20,21+i,21)) for i,name in enumerate(sorted(ROLES))))
    def capture():
        assert bridge.store.inner.load().task.phase==Phase.ISSUED
        stop('issued_before_capture');time[:]=[time[0]+.01,time[1]+.01];a,w=time
        time[:]=[a+.02,w+.02]
        return FinalCapture('c'*32,ScreenshotFixture(image(outside=40),w,12,200,100),e.scope,e.before,e.after,profile.profile_id,a,time[0],w,time[1])
    gate=FinalObservationGate(owner=owner,scope=e.scope,profile=profile,capture_provider=capture,mono=lambda:time[0],wall=lambda:time[1],revoked=co.revoked.is_set)
    bridge=Bridge(route,reg,owner,1,Reader(),read_before_batch=lambda cur:before,context=lambda:Context(Resources(time[0],current[0]['Balance'],10,SHIP),time[0],True),dialog_verifier=verify,foreground_verifier=lambda:ForegroundProof(12,'EliteDangerous64.exe',True,time[1]),clock=lambda:time[1],final_observation=gate)
    shot=ScreenshotFixture(image(),101,12,200,100);co.prepare_fake(bridge,shot);stop('prepared')
    def fake_action():
        # External synthetic effect is persisted independently. Exclusive create
        # is NOT application idempotency; it is a test oracle for duplicate edges.
        with (root/'fake-effect.json').open('x') as fx:
            json.dump({'token':bridge.ledger.task.token,'quantity':1,'cost':20},fx);fx.flush();os.fsync(fx.fileno())
        stop('effect_before_return');return True
    co.submit_fake(bridge,shot,lambda edge,revoked:edge(fake_action));stop('issued_after_return')
    time[:]=[12.,102.]
    rec=Record(FILE,cursor.offset,cursor.sequence+1,row(102,'MarketBuy',MarketID=MARKET,Type='waterpurifiers',Count=1,BuyPrice=20,TotalCost=20))
    after=Batch((rec,),Cursor(FILE,cursor.offset+100,cursor.sequence+1,'after'))
    current[0]=dict(status,timestamp=row(102,'Status')['timestamp'],Balance=1980,Cargo=1)
    post[0]=(after,current[0],row(102,'Cargo',Vessel='Ship',Count=1,Inventory=[{'Name':'waterpurifiers','Count':1,'Stolen':0}]))
    old_commit=bridge._commit
    def commit(l):stop('receipt_before_checkpoint');return old_commit(l)
    bridge._commit=commit
    old_advance=reg.advance_route
    def advance(*a,**kw):
        stop('checkpoint_before_manifest');result=old_advance(*a,**kw);stop('manifest_before_memory');return result
    reg.advance_route=advance
    result=co.observe_fake(bridge);assert result.task.phase==Phase.COMMITTED and route.phase==RoutePhase.COMPLETE
    stop('complete')
    raise AssertionError('unknown crash cut')

class CrashMatrix(unittest.TestCase):
    def exercise(self,cut,phase,revision,file_revision,effect):
        with tempfile.TemporaryDirectory(prefix='edap-synthetic-') as name:
            root=Path(name)
            result=subprocess.run([sys.executable,'-B',__file__,'worker',name,cut],capture_output=True,timeout=35,text=True)
            self.assertEqual(result.returncode,CRASH,result.stdout+result.stderr)
            # Parent is a different OS process, new actual registry instance.
            reg=Registry(root);s=reg._read();r=s['route'];entries=reg.inspect();f=Fence(root/'fence')
            checkpoint=(root/'route-checkpoint.json').read_bytes();value=json.loads(checkpoint)
            self.assertEqual(r['checkpoint_revision'],revision);self.assertEqual(value['revision'],file_revision)
            self.assertEqual(digest(checkpoint)==r['checkpoint_digest'],revision==file_revision)
            self.assertEqual(tuple(v.phase for v in entries),() if phase is None else (phase,))
            self.assertEqual((root/'fake-effect.json').exists(),effect)
            if effect:self.assertEqual(json.loads((root/'fake-effect.json').read_text())['token'],entries[0].token)
            if phase==Phase.COMMITTED.value:
                self.assertTrue(entries[0].event_id);self.assertIsNone(s['active'])
                self.assertEqual(len(value['checkpoint']['trade_commits']),int(file_revision==2))
            self.assertFalse(f.status()['legacy_allowed']);self.assertFalse(f.status()['dedicated_authorized'])
            owner=Owner(s['id'],r['route_id'],r['owner_nonce'],r['coordinator_epoch'])
            self.assertNotEqual(reg.instance_epoch,owner.coordinator_epoch)
            with self.assertRaises(Rejected):reg.begin_review(owner)
            with self.assertRaises(Rejected):reg.close_route(owner,worker_idle=True,route_reconciled=True)
            with self.assertRaises(Rejected):reg.open_route('new',r['task_digest'],file_revision,digest(checkpoint))
            with self.assertRaises(Rejected):DedicatedCoordinator()
            with self.assertRaises(Rejected):f.require_legacy()
            # Even fresh synthetic scope/quiescence flags cannot re-arm a persisted fence.
            scope=fixture().scope
            with self.assertRaises(Rejected):
                DedicatedCoordinator.arm(f,reg,owner,scope,Quiescence(True,True,True,True,True),
                    evidence_reader=lambda:ScopeEvidence(scope,99.,True,True,True,False,False,True),clock=lambda:99.)
            if entries:
                with self.assertRaises(Rejected):reg.store(owner,entries[0].filename,revision,r['checkpoint_digest']).load()
            self.assertEqual((root/'route-checkpoint.json').read_bytes(),checkpoint)
    def test_crash_matrix(self):
        for args in [('admitted',None,1,1,False),('prepared',Phase.PREPARED.value,1,1,False),('issued_before_capture',Phase.ISSUED.value,1,1,False),('effect_before_return',Phase.ISSUED.value,1,1,True),('issued_after_return',Phase.ISSUED.value,1,1,True),('receipt_before_checkpoint',Phase.COMMITTED.value,1,1,True),('checkpoint_before_manifest',Phase.COMMITTED.value,1,2,True),('manifest_before_memory',Phase.COMMITTED.value,2,2,True),('complete',Phase.COMMITTED.value,2,2,True)]:
            with self.subTest(cut=args[0]):self.exercise(*args)

if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='worker':run(sys.argv[2],sys.argv[3])
    else:unittest.main()
