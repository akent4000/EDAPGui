import unittest,datetime
from dataclasses import replace
from map_text_route_adapter import *
from EDAP_data import FlagsInMainShip as MAIN,FlagsDocked as DOCK
A=System('Pegasi Sector ID-G a12-3',58129697753944);B=System('Anandini',5581209342674);C=System('Pegasi Sector ID-G a12-2',40537511709528)
WALL=1798403644;F='Journal.synthetic.log';BASE=Cursor(F,100,10,'anchor')
RU=0x04190419
def stamp(n):return datetime.datetime.fromtimestamp(WALL+n,datetime.timezone.utc).isoformat()
def system(s):return {'StarSystem':s.name,'SystemAddress':s.address}
def status(t=0,target=B,focus=6):
    return {'timestamp':stamp(t),'Flags':MAIN|DOCK,'Flags2':0,'GuiFocus':focus,'Destination':{'System':target.address,'Body':0,'Name':target.name}}
def view(t=0,text='',**kw):
    return replace(MapView(t,123,123,77,88,status(t),A,12,True,True,text,True,True,True),**kw)
def record(t,kind,**kw):return {'timestamp':stamp(t),'event':kind,**kw}
def batch(cur,*events):
    rs=tuple(Record(cur.file,cur.offset+i*100,cur.sequence+i+1,d) for i,d in enumerate(events))
    return Batch(rs,replace(cur,offset=cur.offset+100*len(rs),sequence=cur.sequence+len(rs),anchor='anchor'))
from trade_snapshot_adapter import Record
def route(t,*systems):return {'timestamp':stamp(t),'event':'NavRoute','Route':[system(s) for s in systems]}
def target(t,s):return record(t,'FSDTarget',Name=s.name,SystemAddress=s.address)
def ui(t,hops=1):return RouteUI(t,B,True,hops,True,True)
def proof(t,action,**kw):return replace(SelectionProof(t,B,True,action,True,True,True,'synthetic exact selection tooltip'),**kw)

class Fake:
    def __init__(self,text='\u0444',layout=RU):
        self.now=0.;self.text=text;self.layout=layout;self.events=[];self.focus=True;self.identity_ok=True;self.installed=True;self.fail_key=False;self.external=False
        self.reverse={v:k for k,v in SCANS.items()}
    def observe(self):
        return view(self.now,self.text,foreground_hwnd=123 if self.focus else 999)
    def identity(self,hwnd):return (77,88) if self.identity_ok else (99,99)
    def get_layout(self,thread):return self.layout
    def installed_layouts(self):return [RU,EN_US] if self.installed else [RU]
    def request_layout(self,hwnd,hkl):
        self.events.append(('layout',hwnd,hkl));self.layout=hkl
    def down(self,key):
        self.events.append(('down',key))
        if self.fail_key:raise RuntimeError('mock press failure')
        if key==BACKSPACE:self.text=self.text[:-1]
        else:self.text+=self.reverse[key]
        if self.external:self.layout=0x04070407
    def up(self,key):self.events.append(('up',key))
    def sleep(self,s):self.now+=s
    def run(self,target=B):
        return type_system_search(self.observe(),target,observe=self.observe,identity=self.identity,get_layout=self.get_layout,installed_layouts=self.installed_layouts,request_layout=self.request_layout,key_down=self.down,key_up=self.up,monotonic=lambda:self.now,sleep=self.sleep)

class TextTests(unittest.TestCase):
    def test_exact_russian_to_english_restore(self):
        f=Fake();r=f.run();self.assertEqual(r.status,'complete',r.reason);self.assertEqual(f.text,'anandini')
        self.assertEqual(f.layout,RU);self.assertTrue(r.restored);self.assertEqual(r.erased,1);self.assertEqual(r.typed,8)
        self.assertEqual(f.events[0],('layout',123,EN_US));self.assertEqual(f.events[-1],('layout',123,RU))
        self.assertNotIn(('down',28),f.events)
    def test_complex_system_allowed_scans(self):
        f=Fake('',EN_US);r=f.run(A);self.assertEqual(r.status,'complete',r.reason);self.assertEqual(f.text,A.name.lower());self.assertFalse(any(x[0]=='layout' for x in f.events))
    def test_no_layout_no_input(self):
        f=Fake();f.installed=False;r=f.run();self.assertEqual(r.status,'blocked');self.assertEqual(f.events,[])
    def test_invalid_unicode_no_input(self):
        f=Fake();r=f.run(System('\u0410\u043d\u0430\u043d\u0434\u0438\u043d\u0438',B.address));self.assertEqual(r.status,'blocked');self.assertEqual(f.events,[])
    def test_failed_key_released_and_restore(self):
        f=Fake();f.fail_key=True;r=f.run();self.assertEqual(r.status,'uncertain');self.assertIn(('up',BACKSPACE),f.events);self.assertTrue(r.restored)
    def test_independent_layout_change_not_overwritten(self):
        f=Fake();f.external=True;r=f.run();self.assertEqual(r.status,'uncertain');self.assertFalse(r.restored);self.assertEqual(f.layout,0x04070407)
        self.assertNotIn(('layout',123,RU),f.events)
    def test_focus_lost_no_input(self):
        f=Fake();f.focus=False;r=f.run();self.assertEqual(r.status,'blocked');self.assertEqual(f.events,[])

class RouteTests(unittest.TestCase):
    def gate(self):return MapRouteGate(view(),A,B,BASE,0,WALL,expected_hops=1,require_fast=True)
    def test_exact_new_journal_route(self):
        g=self.gate();bt=batch(BASE,record(1,'NavRoute'),target(1,B))
        r=g.observe(view(2),bt,route(1,A,B),ui(2),2,wall_time=WALL+2)
        self.assertEqual(r.phase,Phase.READY,r.reason);self.assertEqual(r.route,(A,B));self.assertEqual(r.next_system,B)
    def test_recalc_UI_one_raw_route_still_many_wait(self):
        g=self.gate();bt=batch(BASE,record(1,'NavRoute'),target(2,B))
        r=g.observe(view(2),bt,route(1,A,C,B),ui(2),2,wall_time=WALL+2)
        self.assertEqual(r.phase,Phase.WAIT);self.assertEqual(r.reason,'UI_and_NavRoute_hop_count_disagree')
        r=g.observe(view(31),bt,route(1,A,C,B),ui(31),31,wall_time=WALL+31)
        self.assertEqual(r.phase,Phase.BLOCKED)
    def test_no_new_route_event_wait_even_status_matches(self):
        g=self.gate();bt=batch(BASE,target(1,B))
        self.assertEqual(g.observe(view(2),bt,route(1,A,B),ui(2),2,wall_time=WALL+2).phase,Phase.WAIT)
    def test_stale_status_wait_then_close_map_refresh(self):
        g=self.gate();bt=batch(BASE,record(2,'NavRoute'),target(2,B))
        r=g.observe(view(3,status=status(1)),bt,route(2,A,B),ui(3),3,wall_time=WALL+3)
        self.assertEqual(r.reason,'Status_route_timestamp_disagreement')
        r=g.observe(view(4,status=status(4,focus=0)),bt,route(2,A,B),ui(3),4,wall_time=WALL+4,allow_closed=True)
        self.assertEqual(r.phase,Phase.READY)
    def test_wrong_status_first_hop_and_journal_gap(self):
        g=self.gate();bt=batch(BASE,record(1,'NavRoute'),target(1,B))
        self.assertEqual(g.observe(view(2,status=status(2,C)),bt,route(1,A,B),ui(2),2,wall_time=WALL+2).phase,Phase.WAIT)
        self.assertEqual(g.observe(view(3),replace(bt,cursor=replace(bt.cursor,sequence=99)),route(1,A,B),ui(3),3,wall_time=WALL+3).phase,Phase.BLOCKED)
    def stale_gate(self):
        g=self.gate();bt=batch(BASE,record(1,'NavRoute'),target(2,B))
        self.assertEqual(g.observe(view(2),bt,route(1,A,C,B),ui(2),2,wall_time=WALL+2).phase,Phase.WAIT);return g
    def test_actual_shape_clear_replot_retained_target_and_fresh_status(self):
        rec=ClearReplot(self.stale_gate())
        t=rec.authorize_clear(view(3),proof(3,'cancel_route'),Batch((),rec.cursor),route(1,A,C,B),3,wall_time=WALL+3)
        self.assertIsNotNone(t,rec.reason)
        self.assertIsNone(rec.authorize_clear(view(3),proof(3,'cancel_route'),Batch((),rec.cursor),route(1,A,C,B),3,wall_time=WALL+3))
        self.assertTrue(rec.confirm_clear(t,view(4),proof(4,'plot_route'),batch(rec.cursor,record(4,'NavRouteClear')),4,wall_time=WALL+4),rec.reason)
        t=rec.authorize_plot(view(5),proof(5,'plot_route'),Batch((),rec.cursor),5,wall_time=WALL+5);self.assertIsNotNone(t,rec.reason)
        bt=batch(rec.cursor,record(6,'NavRoute'))
        r=rec.observe_plot(t,view(7,status=status(5)),bt,route(6,A,B),ui(7),7,wall_time=WALL+7)
        self.assertEqual(r.phase,Phase.WAIT);self.assertEqual(r.reason,'Status_route_timestamp_disagreement')
        r=rec.observe_plot(t,view(8,status=status(8,focus=0)),bt,route(6,A,B),ui(7),8,wall_time=WALL+8,allow_closed=True)
        self.assertEqual(r.phase,Phase.READY,r.reason);self.assertEqual(rec.phase,'complete');self.assertIsNone(rec.pending)
        self.assertFalse(rec.checkpoint()['automatic_resume'])
    def test_clear_wrong_selected_action_no_token(self):
        rec=ClearReplot(self.stale_gate())
        self.assertIsNone(rec.authorize_clear(view(3),proof(3,'cancel_route',selected_exact=False),Batch((),rec.cursor),route(1,A,C,B),3,wall_time=WALL+3))
        self.assertEqual(rec.phase,'blocked')
    def test_clear_no_exact_event_uncertain_no_replot(self):
        rec=ClearReplot(self.stale_gate())
        t=rec.authorize_clear(view(3),proof(3,'cancel_route'),Batch((),rec.cursor),route(1,A,C,B),3,wall_time=WALL+3)
        self.assertFalse(rec.confirm_clear(t,view(4),proof(4,'plot_route'),Batch((),rec.cursor),4,wall_time=WALL+4))
        self.assertEqual(rec.phase,'uncertain');self.assertIsNone(rec.authorize_plot(view(5),proof(5,'plot_route'),Batch((),rec.cursor),5,wall_time=WALL+5))
    def test_unrelated_existing_route_cannot_clear(self):
        rec=ClearReplot(self.stale_gate())
        self.assertIsNone(rec.authorize_clear(view(3),proof(3,'cancel_route'),Batch((),rec.cursor),route(1,A,B,C),3,wall_time=WALL+3))

if __name__=='__main__':unittest.main()
