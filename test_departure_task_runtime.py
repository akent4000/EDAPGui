import unittest,json
from dataclasses import replace
from datetime import datetime,timezone
from departure_task_runtime import *
from EDAP_data import FlagsInMainShip as MAIN,FlagsDocked as DOCK,FlagsLandingGearDown as GEAR,FlagsFsdMassLocked as MASS
T=DepartureTarget(System('Pegasi Sector ID-G a12-3',58129697753944),"Havilland's Inheritance",4262249475,12,'type6',System('Pegasi Sector GI-G a12-1',22945325796184),'DEMO-T6')
STAGE=Stage('fly_to_system',T.next_system.name)
F='Journal.synthetic.log';WALL=1798402995
def stamp(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()
def r(t,event,**d):return {'timestamp':stamp(t),'event':event,**d}
def loc(kind='Location'):return r(WALL-100,kind,StarSystem=T.current.name,SystemAddress=T.current.address,StationName=T.station,MarketID=T.market_id,Docked=True,Taxi=False,Multicrew=False)
def loadout(t=WALL-5,**kwargs):return dict(r(t,'Loadout',Ship='type6',ShipID=12,ShipIdent='DEMO-T6',Modules=[{'Item':'int_dockingcomputer_advanced','On':True,'Health':1.0,'Slot':'Slot07_Size2'}]),**kwargs)
def batch(cur,events):
    records=tuple(Record(cur.file,cur.offset+100*i,cur.sequence+i+1,d) for i,d in enumerate(events))
    return Batch(records,replace(cur,offset=cur.offset+100*len(records),sequence=cur.sequence+len(records),anchor='anchor'))
def session():
    return batch(Cursor(F),[r(WALL-101,'LoadGame',Ship='Type9',ShipID=6),loc(),r(WALL-50,'ShipyardBuy',ShipType='type6',MarketID=T.market_id,StoreShipID=6),r(WALL-49,'ShipyardNew',ShipType='type6',NewShipID=12),r(WALL-48,'Loadout',Ship='type6',ShipID=12,ShipIdent='DEMO-T6',Modules=[]),r(WALL-20,'ModuleBuy',ShipID=12,MarketID=T.market_id),loadout()])
def view(b,t=0,flags=MAIN|DOCK|GEAR|MASS,cursor=None,frame=None,**kwargs):
    s={'timestamp':stamp(WALL+t),'Flags':flags,'Flags2':0,'GuiFocus':0}
    return replace(View(t,frame or str(t),123,123,s,T.current,T.ship_id,cursor or b.cursor),**kwargs)
def launch(v,**kw):
    label='\u0410\u0432\u0442\u043e\u0437\u0430\u043f\u0443\u0441\u043a'
    return replace(LaunchProof(v.frame_id,v.captured_at,label,label,'native_auto_launch',True,True,True,True,'mock OCR+highlight'),**kw)
def native(v,mode='active',**kw):return replace(DepartureProof(v.frame_id,v.captured_at,mode,True,'mock independent HUD',mode=='clear',mode=='clear'),**kw)
def undocked(t=2,**kw):return dict(r(WALL+t,'Undocked',StationName=T.station,MarketID=T.market_id,Taxi=False,Multicrew=False),**kw)

class Tests(unittest.TestCase):
    def baseline(self):return read_baseline(T,STAGE,session())
    def issued(self):
        b=self.baseline();v=view(b);cp=prepare(b,v,launch(v),0,wall_time=WALL)
        return b,claim(cp,v,launch(v),0,wall_time=WALL)
    def test_reload_and_dedicated_ship_chain(self):
        b=self.baseline();self.assertEqual(b.location_kind,'Location');self.assertEqual(b.adc_slot,'Slot07_Size2');self.assertEqual(b.ship_id,12)
    def test_wrong_ship_or_stage_rejected(self):
        for t,st in [(replace(T,ship_id=6),STAGE),(replace(T,station='Other'),STAGE),(T,Stage('fly_to_system','Other'))]:
            with self.assertRaises(Rejected):read_baseline(t,st,session())
    def test_module_requires_latest_loadout(self):
        ss=session();last=ss.records[-1]
        for data in (loadout(Modules=[]),loadout(Modules=[{'Item':'int_dockingcomputer_advanced','On':False,'Health':1,'Slot':'A'}])):
            with self.assertRaises(Rejected):read_baseline(T,STAGE,replace(ss,records=ss.records[:-1]+(replace(last,data=data),)))
        b=batch(ss.cursor,[r(WALL-1,'ModuleBuy',ShipID=12,MarketID=T.market_id)])
        with self.assertRaises(Rejected):read_baseline(T,STAGE,replace(b,records=ss.records+b.records))
    def test_auto_launch_selected_proof_exact(self):
        b=self.baseline();v=view(b)
        for p in (launch(v,selected=False),launch(v,enabled=False),launch(v,frame_id='other'),launch(v,label='Launch',expected_label='Launch'),launch(v,native_adc_verified=False)):
            with self.assertRaises(Rejected):prepare(b,v,p,0,wall_time=WALL)
    def test_focus_docked_and_status_freshness(self):
        b=self.baseline()
        for v in (view(b,foreground_hwnd=42),view(b,flags=MAIN),view(b,flags=MAIN|DOCK|FlagsSupercruise),view(b,captured_at=-1)):
            with self.assertRaises(Rejected):prepare(b,v,launch(v),0,wall_time=WALL)
    def test_cas_before_single_callback_no_duplicate(self):
        b=self.baseline();v=view(b);cp=prepare(b,v,launch(v),0,wall_time=WALL);store=[cp];calls=[]
        def cas(expected,new):
            if store[0]!=expected:return False
            store[0]=new;return True
        def emit(token):
            self.assertEqual(store[0].phase,Phase.ISSUED);calls.append(token)
        result=dispatch_once(cp,v,launch(v),0,wall_time=WALL,cas=cas,launch_once=emit)
        self.assertEqual(result.phase,Phase.ISSUED);self.assertEqual(len(calls),1)
        with self.assertRaises(Rejected):dispatch_once(cp,v,launch(v),0,wall_time=WALL,cas=cas,launch_once=emit)
        self.assertEqual(len(calls),1)
    def test_callback_failure_uncertain(self):
        b=self.baseline();v=view(b);cp=prepare(b,v,launch(v),0,wall_time=WALL);store=[cp]
        def cas(e,n):store[0]=n;return True
        def emit(_):raise RuntimeError('mock')
        result=dispatch_once(cp,v,launch(v),0,wall_time=WALL,cas=cas,launch_once=emit)
        self.assertEqual(result.phase,Phase.UNCERTAIN);self.assertEqual(store[0].phase,Phase.UNCERTAIN)
    def test_tampered_checkpoint_cannot_claim(self):
        b=self.baseline();v=view(b);cp=prepare(b,v,launch(v),0,wall_time=WALL)
        with self.assertRaises(Rejected):claim(replace(cp,token='tampered'),v,launch(v),0,wall_time=WALL)
    def test_brief_pending_read_only_then_timeout(self):
        b,cp=self.issued();v=view(b,1)
        cp=observe(cp,v,Batch((),b.cursor),native(v,'pending'),1,wall_time=WALL+1)
        self.assertEqual(cp.phase,Phase.ISSUED)
        v=view(b,11)
        cp=observe(cp,v,Batch((),b.cursor),native(v,'pending'),11,wall_time=WALL+11)
        self.assertEqual(cp.phase,Phase.UNCERTAIN)
    def test_native_launch_exact_event_then_clear_twice(self):
        b,cp=self.issued();v=view(b,1)
        cp=observe(cp,v,Batch((),b.cursor),native(v),1,wall_time=WALL+1);self.assertEqual(cp.phase,Phase.NATIVE_ACTIVE)
        bt=batch(cp.cursor,[undocked()]);v=view(b,2,MAIN|GEAR|MASS,cursor=bt.cursor)
        cp=observe(cp,v,bt,native(v),2,wall_time=WALL+2);self.assertEqual(cp.phase,Phase.UNDOCKED)
        for t in (3,3.7):
            v=view(b,t,MAIN,cursor=cp.cursor)
            cp=observe(cp,v,Batch((),cp.cursor),native(v,'clear'),t,wall_time=WALL+t)
        self.assertEqual(cp.phase,Phase.COMPLETE);self.assertIsNotNone(cp.undocked_event);json.dumps(cp.to_dict())
    def test_raw_undocked_without_event_uncertain(self):
        b,cp=self.issued();v=view(b,1,MAIN)
        self.assertEqual(observe(cp,v,Batch((),cp.cursor),native(v),1,wall_time=WALL+1).phase,Phase.UNCERTAIN)
    def test_wrong_undocked_or_duplicate(self):
        for events in ([undocked(MarketID=10)],[undocked(),undocked()]):
            b,cp=self.issued();bt=batch(cp.cursor,events);v=view(b,2,MAIN,cursor=bt.cursor)
            self.assertEqual(observe(cp,v,bt,native(v),2,wall_time=WALL+2).phase,Phase.UNCERTAIN)
    def test_no_clear_before_active_or_masslock(self):
        for flags in (MAIN,MAIN|MASS):
            b,cp=self.issued();bt=batch(cp.cursor,[undocked()]);v=view(b,2,flags,cursor=bt.cursor)
            result=observe(cp,v,bt,native(v,'clear'),2,wall_time=WALL+2)
            self.assertEqual(result.phase,Phase.UNCERTAIN)
    def test_timeout_and_focus_loss_no_retry(self):
        b,cp=self.issued();v=view(b,121)
        result=observe(cp,v,Batch((),cp.cursor),native(v),121,wall_time=WALL+121)
        self.assertEqual(result.phase,Phase.UNCERTAIN)
        self.assertEqual(observe(result,v,Batch((),cp.cursor),native(v),121,wall_time=WALL+121),result)
        with self.assertRaises(Rejected):claim(result,v,launch(v),121,wall_time=WALL+121)
    def test_journal_gap_or_pending_refused(self):
        b,cp=self.issued();v=view(b,1)
        for bt in (replace(Batch((),cp.cursor),pending_line=True),Batch((),replace(cp.cursor,sequence=cp.cursor.sequence+1))):
            self.assertEqual(observe(cp,v,bt,native(v),1,wall_time=WALL+1).phase,Phase.UNCERTAIN)

if __name__=='__main__':unittest.main()
