"""Synthetic callbacks/observations carrying the actual station event shape.
No IO, capture, game inputs, controller or automatic recovery in these tests.
"""
import json,unittest
from dataclasses import replace
from jump_validation_lab import System
from EDAP_data import FlagsInMainShip as MAIN,FlagsSupercruise as SC,FlagsDocked,FlagsOverHeating,Flags2SupercruiseAssistActive as SCA
from station_approach_sequence import FlightObservation
from station_align_evidence import StationProof
from occlusion_recovery_lab import Observation as RecoveryObservation
from docking_evidence_adapter import Cursor,LocaleEvidence,PanelObservation
from station_service_validation import ServiceEvidence,EVENT
from station_task_orchestrator import StationTask,TaskTarget,Observation,StationSignal,MenuProof,NativeProof,Phase

SYS=System('Pegasi Sector ID-G a12-3',58129697753944);NAME="Havilland's Inheritance";BODY=21;MARKET=4262249475;BALANCE=215329149;GEN='Journal.synthetic-session';BASE=Cursor(GEN,100)
T=TaskTarget(SYS,NAME,None,MARKET);LOCALE=LocaleEvidence('en','Request Docking',True)
P=StationProof(SYS,BODY,NAME,'StationONeilCylinder','journal:signal:345',1798397296,1798384526,1798397296)
SIG=StationSignal(SYS,NAME,'journal:signal:345',1798397296,1798397296,'StationONeilCylinder',True)

def o(t=0,*,selected=True,sca=False,sc=True,focus=0,docked=False,proof=True,extra_flags=0,current=SYS,balance=BALANCE):
    flags=MAIN|(SC if sc else 0)|(FlagsDocked if docked else 0)|extra_flags
    status={'Flags':flags,'Flags2':SCA if sca else 0,'GuiFocus':focus,'Balance':balance,'Destination_System':SYS.address if selected else 123,'Destination_Name':NAME if selected else 'Other','Destination_Body':BODY if selected else 0}
    ship={'cur_star_system':current.name,'status':'docked' if docked else 'in_supercruise' if sc else 'in_space','has_supercruise_assist':True,'has_adv_dock_comp':True}
    return Observation(FlightObservation(status,ship,t,True),current,P if selected and proof else None,SIG)
def menu(t,action,control='unknown'):
    return MenuProof(t,{'classification':'station_dialog','target':NAME,'exact_target':True,'action':action},True,123,123,control)
def native(t,mode='armed'):return NativeProof(t,SYS,NAME,BODY,mode,True,'mock independently verified menu/Status')
def warning(t,kind='occluded',speed=30.,distance=.68,clear=False,displacement=False):
    return RecoveryObservation(t,SYS.name,SYS.address,NAME,SC|MAIN,0,True,kind,True,distance,speed,True,clear,displacement,31,95,True)
def panel(t=380,d='7.4 km'):
    return PanelObservation(['Contacts'],[NAME],['Request Docking'],[d],NAME,t,t,t,True,True,True,123,123,.2,t)
def drop():return {'timestamp':'2026-12-27T19:16:29Z','event':'SupercruiseDestinationDrop','Type':NAME,'Threat':0,'MarketID':MARKET}
def exit():return {'timestamp':'2026-12-27T19:16:32Z','event':'SupercruiseExit','StarSystem':SYS.name,'SystemAddress':SYS.address,'Body':NAME,'BodyID':BODY,'BodyType':'Station','Taxi':False,'Multicrew':False}
def request():return {'timestamp':'2026-12-27T19:21:11Z','event':'DockingRequested','StationName':NAME,'MarketID':MARKET,'StationType':'Orbis'}
def grant():return dict(request(),event='DockingGranted',LandingPad=2)
def docked():return {'timestamp':'2026-12-27T19:22:37Z','event':'Docked','StarSystem':SYS.name,'SystemAddress':SYS.address,'StationName':NAME,'MarketID':MARKET,'Taxi':False,'Multicrew':False,'StationType':'Orbis','StationServices':['refuel','repair','rearm','commodities']}

def service(t,action,cost,balance=BALANCE,**kw):
    return replace(ServiceEvidence(SYS.name,NAME,MARKET,True,True,True,action,action,action,True,True,True,cost,True,balance,t),**kw)

class TaskTests(unittest.TestCase):
    def make(self,**kw):return StationTask(T,LOCALE,**kw)
    def select_arm(self,a):
        self.assertTrue(a.begin(o(selected=False,proof=False),BASE,0,baseline_complete=True))
        token=a.authorize_selection(o(1,selected=False,focus=2,proof=False),menu(1,'lock'),1);self.assertEqual(token.action,'select_station_once');self.assertEqual(a.phase,Phase.SELECT_PENDING)
        self.assertTrue(a.confirm_selection(token,o(2),2));self.assertEqual(a.body,BODY);self.assertEqual(a.phase,Phase.SELECTED)
        token=a.authorize_sca_arm(o(3,focus=2),menu(3,'sca','not_armed'),3);self.assertIsNotNone(token);self.assertEqual(a.phase,Phase.ARM_PENDING)
        self.assertTrue(a.confirm_sca_armed(token,o(4),native(4),4));self.assertEqual(a.phase,Phase.SCA_ARMED)
    def active(self,a):
        self.select_arm(a);token=a.authorize_alignment(o(5),5);self.assertIsNotNone(token)
        self.assertTrue(a.confirm_alignment(token,o(6,sca=True),'native_sca_handoff',6));self.assertEqual(a.phase,Phase.SCA_ACTIVE)
    def recover(self,a):
        self.assertTrue(a.observe(o(20),20,warning(20)));self.assertEqual(a.phase,Phase.SCA_SHADED)
        self.assertTrue(a.begin_recovery(o(21),warning(21),21));self.assertEqual(a.phase,Phase.RECOVERY_SUPERVISED)
        self.assertTrue(a.observe_recovery(o(30),warning(30,'center_needed',70.8,.25,True,True),30,completed_supervised_step=True))
        self.assertEqual(a.phase,Phase.RECOVERY_SUPERVISED)
        for t in (31,32,33):self.assertTrue(a.observe_recovery(o(t),warning(t,'center_needed',30,.25,True,True),t))
        self.assertEqual(a.phase,Phase.RECOVERY_CLEAR);self.assertEqual(a.recovery_steps,1)
        token=a.authorize_sca_arm(o(34,focus=2),menu(34,'sca','not_armed'),34);self.assertTrue(a.confirm_sca_armed(token,o(35),native(35),35))
        token=a.authorize_alignment(o(36),36);self.assertTrue(a.confirm_alignment(token,o(37,sca=True),'native_sca_handoff',37))
    def arrival(self,a,t=100):
        self.assertTrue(a.event(Cursor(GEN,101),drop(),t));self.assertEqual(a.phase,Phase.WAIT_EXIT)
        self.assertTrue(a.event(Cursor(GEN,102),exit(),t+3));self.assertEqual(a.phase,Phase.WAIT_NORMAL)
        self.assertTrue(a.observe(o(t+4,sc=False),t+4));self.assertEqual(a.phase,Phase.DOCK_READY)
    def test_full_real_shape_with_occlusion_and_native_dock(self):
        a=self.make();self.active(a);self.recover(a);self.arrival(a)
        token=a.authorize_docking(o(380,sc=False,focus=2),panel(),380);self.assertIsNotNone(token);self.assertEqual(a.phase,Phase.DOCK_REQUESTED)
        self.assertTrue(a.event(Cursor(GEN,103),request(),381));self.assertTrue(a.event(Cursor(GEN,104),grant(),381));self.assertEqual(a.phase,Phase.DOCK_GRANTED);self.assertEqual(a.approach.dock.gate.landing_pad,2)
        self.assertTrue(a.event(Cursor(GEN,105),docked(),467));self.assertEqual(a.phase,Phase.DOCKED_EVENT)
        self.assertTrue(a.observe(o(468,sc=False,docked=True),468));self.assertEqual(a.phase,Phase.SERVICING)
        self.assertFalse(a.ready_for_next_stage)
        for action,t in zip(EVENT,(469,470,471)):
            self.assertIsNone(a.authorize_service(o(t,sc=False,docked=True),service(t,action,0,enabled=False,already_full_verified=True),t))
        self.assertEqual(a.phase,Phase.COMPLETE);self.assertTrue(a.ready_for_next_stage)
        cp=a.checkpoint();self.assertEqual(cp['market_id'],MARKET);self.assertIn('Docked:2026',cp['docked']);self.assertFalse(cp['automatic_resume']);json.dumps(cp)
    def servicing(self,**kwargs):
        a=self.make(**kwargs);self.active(a);self.arrival(a)
        a.authorize_docking(o(380,sc=False,focus=2),panel(),380)
        a.event(Cursor(GEN,103),request(),381);a.event(Cursor(GEN,104),grant(),381)
        a.event(Cursor(GEN,105),docked(),467)
        self.assertTrue(a.observe(o(468,sc=False,docked=True),468));self.assertEqual(a.phase,Phase.SERVICING)
        return a
    def test_paid_services_actual_replay(self):
        a=self.servicing(allow_verified_repair_rounding=True);balance=BALANCE
        for seq,t,action,cost,debit,stamp in [(106,469,'refuel',224,224,'19:43:36'),(107,471,'repair',11022,11021,'19:44:03'),(108,473,'restock',25,25,'19:44:27')]:
            self.assertFalse(a.ready_for_next_stage)
            e=service(t,action,cost,balance);token=a.authorize_service(o(t,sc=False,docked=True,balance=balance),e,t)
            self.assertEqual(token.action,'service_'+action+'_once');self.assertEqual(token.cost,cost)
            self.assertEqual(a.checkpoint()['pending']['cost'],cost)
            self.assertIsNone(a.authorize_service(o(t,sc=False,docked=True,balance=balance),e,t))
            data={'event':EVENT[action],'timestamp':'2026-12-27T'+stamp+'Z','Cost':cost}
            if action=='refuel':data['Amount']=4.463666
            self.assertTrue(a.event(Cursor(GEN,seq),data,t+.5))
            self.assertFalse(a.ready_for_next_stage)
            self.assertTrue(a.observe(o(t+.7,sc=False,docked=True,balance=balance),t+.7))
            balance-=debit
            self.assertTrue(a.observe(o(t+1,sc=False,docked=True,balance=balance),t+1))
        self.assertEqual(a.phase,Phase.COMPLETE);self.assertTrue(a.ready_for_next_stage)
        cp=a.checkpoint();self.assertEqual(cp['servicing']['quoted_total'],11271);self.assertEqual(cp['servicing']['actual_total'],11270)
        self.assertEqual(cp['servicing']['balance'],215317879);self.assertEqual(len(cp['servicing']['journal_events']),3)
        json.dumps(cp)
    def test_trade_departure_or_manual_service_before_complete_blocks(self):
        for kind in ('MarketBuy','MarketSell','Undocked','RefuelAll','StartJump','BuyDrones','LoadGame'):
            a=self.servicing()
            self.assertFalse(a.event(Cursor(GEN,106),{'event':kind},469),kind)
            self.assertFalse(a.ready_for_next_stage)
            self.assertIn(a.phase,(Phase.BLOCKED,Phase.UNCERTAIN))
    def test_noop_unverified_and_wrong_station_rejected(self):
        for e in (service(469,'refuel',0,enabled=False),service(469,'refuel',224,market_id=1),service(469,'repair',224)):
            a=self.servicing()
            self.assertIsNone(a.authorize_service(o(469,sc=False,docked=True),e,469));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_paid_service_timeout_uncertain_no_retry(self):
        a=self.servicing();e=service(469,'refuel',224)
        self.assertIsNotNone(a.authorize_service(o(469,sc=False,docked=True),e,469))
        self.assertFalse(a.observe(o(480,sc=False,docked=True),480));self.assertEqual(a.phase,Phase.UNCERTAIN)
        self.assertIsNone(a.authorize_service(o(481,sc=False,docked=True),service(481,'refuel',224),481))
    def test_service_no_event_no_balance_confirmation(self):
        a=self.servicing();a.authorize_service(o(469,sc=False,docked=True),service(469,'refuel',224),469)
        self.assertTrue(a.observe(o(470,sc=False,docked=True,balance=BALANCE-224),470));self.assertIsNotNone(a.pending)
        self.assertFalse(a.ready_for_next_stage)
    def test_post_dock_transaction_before_fresh_balance_blocks(self):
        a=self.make();self.active(a);self.arrival(a);a.authorize_docking(o(380,sc=False,focus=2),panel(),380)
        a.event(Cursor(GEN,103),request(),381);a.event(Cursor(GEN,104),grant(),381);a.event(Cursor(GEN,105),docked(),467)
        self.assertFalse(a.event(Cursor(GEN,106),{'event':'MarketBuy'},467.5));self.assertFalse(a.ready_for_next_stage)
    def test_post_dock_benign_records_preserve_cursor(self):
        a=self.make();self.active(a);self.arrival(a);a.authorize_docking(o(380,sc=False,focus=2),panel(),380)
        a.event(Cursor(GEN,103),request(),381);a.event(Cursor(GEN,104),grant(),381);a.event(Cursor(GEN,105),docked(),467)
        self.assertTrue(a.event(Cursor(GEN,106),{'event':'Music'},467.5))
        self.assertTrue(a.observe(o(468,sc=False,docked=True),468));self.assertEqual(a.service.cursor,Cursor(GEN,106))
    def test_missing_dock_services_block(self):
        a=self.make();self.active(a);self.arrival(a);a.authorize_docking(o(380,sc=False,focus=2),panel(),380)
        a.event(Cursor(GEN,103),request(),381);a.event(Cursor(GEN,104),grant(),381);a.event(Cursor(GEN,105),dict(docked(),StationServices=['refuel']),467)
        self.assertFalse(a.observe(o(468,sc=False,docked=True),468));self.assertFalse(a.ready_for_next_stage)
    def test_native_armed_not_active_cannot_drop(self):
        a=self.make();self.select_arm(a);self.assertFalse(a.event(Cursor(GEN,101),drop(),5));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_alignment_result_handoff_without_raw_sca_rejected_uncertain(self):
        a=self.make();self.select_arm(a);t=a.authorize_alignment(o(5),5);self.assertFalse(a.confirm_alignment(t,o(6),'native_sca_handoff',6));self.assertEqual(a.phase,Phase.UNCERTAIN);self.assertEqual(a.checkpoint()['pending']['action'],'align_station_test_only')
    def test_native_already_active_has_no_action_token(self):
        a=self.make();self.assertTrue(a.begin(o(sca=True),BASE,0,baseline_complete=True));self.assertEqual(a.phase,Phase.SCA_ACTIVE);self.assertIsNone(a.pending)
    def test_adopt_existing_armed_without_retoggle(self):
        a=self.make();self.assertTrue(a.begin(o(),BASE,0,baseline_complete=True));self.assertTrue(a.adopt_existing_armed(o(1),native(1),1));self.assertEqual(a.phase,Phase.SCA_ARMED);self.assertIsNone(a.pending)
    def test_sca_shaded_no_blind_recovery_if_native_still_controls(self):
        a=self.make();self.active(a);self.assertTrue(a.observe(o(20,sca=True),20,warning(20)));self.assertEqual(a.phase,Phase.SCA_SHADED)
        self.assertFalse(a.begin_recovery(o(21,sca=True),warning(21),21));self.assertIsNone(a.pending)
    def test_warning_alone_cannot_clear_occlusion(self):
        a=self.make();self.active(a);a.observe(o(20),20,warning(20));a.begin_recovery(o(21),warning(21),21)
        self.assertFalse(a.observe_recovery(o(22),warning(22,'center_needed',30,.25,False,True),22,completed_supervised_step=True));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_recovery_hull_loss_blocks(self):
        a=self.make();self.active(a);a.observe(o(20),20,warning(20));a.begin_recovery(o(21),warning(21),21)
        self.assertFalse(a.observe_recovery(o(22),replace(warning(22),hull_pct=94),22));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_unsafe_flags_or_wrong_body_reject(self):
        for ob in (o(extra_flags=FlagsOverHeating),replace(o(),flight=replace(o().flight,status=dict(o().flight.status,Destination_Body=22))),o(current=System('Other',1))):
            a=self.make();self.assertFalse(a.begin(ob,BASE,0,baseline_complete=True));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_unverified_menu_no_token(self):
        a=self.make();a.begin(o(selected=False,proof=False),BASE,0,baseline_complete=True)
        m=replace(menu(1,'lock'),recognition={'classification':'station_dialog','target':'Other','exact_target':True,'action':'lock'})
        self.assertIsNone(a.authorize_selection(o(1,selected=False,focus=2,proof=False),m,1));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_pending_selection_timeout_uncertain_no_retry(self):
        a=self.make();a.begin(o(selected=False,proof=False),BASE,0,baseline_complete=True);a.authorize_selection(o(1,selected=False,focus=2,proof=False),menu(1,'lock'),1)
        self.assertFalse(a.observe(o(16,selected=False,proof=False),16));self.assertEqual(a.phase,Phase.UNCERTAIN);self.assertFalse(a.checkpoint()['automatic_resume']);self.assertIsNone(a.authorize_selection(o(17,selected=False,proof=False),menu(17,'lock'),17))
    def test_journal_gap_and_rotation(self):
        for cur in (Cursor(GEN,102),Cursor('other',101),Cursor(GEN,100)):
            a=self.make();self.active(a);self.assertFalse(a.event(cur,drop(),20));self.assertEqual(a.phase,Phase.UNCERTAIN)
    def test_bad_drop_exit_and_dock_identity(self):
        a=self.make();self.active(a);self.assertFalse(a.event(Cursor(GEN,101),dict(drop(),MarketID=42),20))
        a=self.make();self.active(a);a.event(Cursor(GEN,101),drop(),20);self.assertFalse(a.event(Cursor(GEN,102),dict(exit(),BodyID=22),23))
        a=self.make();self.active(a);self.arrival(a);a.authorize_docking(o(380,sc=False,focus=2),panel(),380);a.event(Cursor(GEN,103),request(),381);a.event(Cursor(GEN,104),grant(),381)
        self.assertFalse(a.event(Cursor(GEN,105),dict(docked(),SystemAddress=42),467));self.assertNotEqual(a.phase,Phase.COMPLETE)
    def test_dock_far_or_ambiguous_never_authorized(self):
        a=self.make();self.active(a);self.arrival(a);self.assertIsNone(a.authorize_docking(o(380,sc=False,focus=2),panel(d='8 km'),380));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_dock_grant_before_request_rejected(self):
        a=self.make();self.active(a);self.arrival(a);a.authorize_docking(o(380,sc=False,focus=2),panel(),380);self.assertFalse(a.event(Cursor(GEN,103),grant(),381));self.assertEqual(a.phase,Phase.UNCERTAIN)
    def test_no_docked_raw_confirmation_no_complete(self):
        a=self.make();self.active(a);self.arrival(a);a.authorize_docking(o(380,sc=False,focus=2),panel(),380);a.event(Cursor(GEN,103),request(),381);a.event(Cursor(GEN,104),grant(),381);a.event(Cursor(GEN,105),docked(),467)
        self.assertTrue(a.observe(o(468,sc=False),468));self.assertEqual(a.phase,Phase.DOCKED_EVENT);self.assertFalse(a.observe(o(482,sc=False),482));self.assertNotEqual(a.phase,Phase.COMPLETE)
    def test_no_token_without_begin(self):
        a=self.make();self.assertIsNone(a.authorize_selection(o(1,selected=False,focus=2,proof=False),menu(1,'lock'),1));self.assertEqual(a.phase,Phase.BLOCKED)
    def test_native_flight_evidence_loss_is_uncertain_not_stopped(self):
        a=self.make();self.active(a);bad=replace(o(7,sca=True),flight=replace(o(7,sca=True).flight,foreground=False))
        self.assertFalse(a.observe(bad,7));self.assertEqual(a.phase,Phase.UNCERTAIN);self.assertIsNone(a.pending);self.assertFalse(a.checkpoint()['automatic_resume'])
    def test_baseline_pending_rejected(self):
        a=self.make();self.assertFalse(a.begin(o(),BASE,0,baseline_complete=False));self.assertEqual(a.phase,Phase.BLOCKED)

if __name__=='__main__':unittest.main()
