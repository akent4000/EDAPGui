"""Read-only evidence bridge for Type6 station task gate, no inputs or persistence.
Caller owns exact current game Observation, journal tail and one-shot token dispatch.
Real time receipts never accept saved PNG timestamps or externally supplied OCR.
"""
from dataclasses import dataclass
import copy,math,time
import cv2,numpy as np
from game_hud_diagnostic import validate_window
from station_task_orchestrator import StationTask,Observation,Phase,UNSAFE
from station_service_validation import ORDER,ServiceEvidence,Phase as ServicePhase
from station_service_recognition import VERIFIED_LABELS,already_full,Text
from station_service_runtime import frame_digest
from docking_evidence_adapter import PanelObservation,Cursor
from jump_validation_lab import UNSAFE2
from EDAP_data import FlagsInMainShip,FlagsDocked,FlagsSupercruise,Flags2FsdHyperdriveCharging,Flags2FsdScoActive
from normal_hud_recognition import NormalContext
from type6_normal_hud_recognition import inspect as normal_inspect
from type6_contacts_recognition import inspect as contacts_inspect
from type6_service_recognition import Type6ServiceRecognizer
from trade_snapshot_adapter import Record,Rejected
from contacts_fixture_recognition import REQUEST
import type6_fast_docking_ocr as fast_docking
from docking_validation_lab import normalized

PROFILE='type6_2560x1600_ru'
class Blocked(Rejected):pass

@dataclass(frozen=True)
class Receipt:
    t:float
    window:object
    cursor:Cursor
    result:dict

class Type6StationRuntime:
    def __init__(self,task:StationTask,*,profile,language,mobile_ocr,ocr,capture,window_reader,context_reader,clock=time.monotonic,fast_model=None):
        if profile!=PROFILE or language!='ru' or mobile_ocr is not True:raise Blocked('explicit calibrated Type6 Russian mobile profile required')
        if not isinstance(task,StationTask) or task.locale.language!='ru' or not task.locale.verified or normalized(task.locale.request_label)!=normalized(REQUEST):raise Blocked('verified Russian docking locale required')
        if fast_model is not None and (task.target.station!='Hennepin Terminal' or task.target.system.address!=5581209342674 or task.target.body!=13 or task.target.market_id!=3226702336):raise Blocked('fast OCR only calibrated for exact Hennepin station identity')
        self.fast_model=fast_model # explicitly injected calibrated candidate; no automatic enable/dispatch
        self.task=task;self.ocr=ocr;self.capture=capture;self.window_reader=window_reader;self.context_reader=context_reader;self.clock=clock
        self.normal=None;self.row=None;self.service=Type6ServiceRecognizer()
    def clear(self):self.normal=self.row=None
    def _fresh(self,t):return math.isfinite(t) and 0<=self.clock()-t<=min(2.,self.task.max_age)
    def _context(self,focus,docked=False):
        o,cur=self.context_reader();w=self.window_reader();validate_window(w)
        if not isinstance(o,Observation) or cur!=self.task.cursor or not isinstance(cur,Cursor) or not self._fresh(o.flight.captured_at):raise Blocked('fresh observation and exact consumed journal tail required')
        s=o.flight.status;ship=o.flight.ship;target=self.task.target;f=s.get('Flags');f2=s.get('Flags2')
        if (o.current!=target.system or ship.get('cur_star_system')!=target.system.name or ship.get('type')!='type6' or o.flight.foreground is not True or s.get('GuiFocus')!=focus or type(f) is not int or type(f2) is not int or not f&FlagsInMainShip or f&UNSAFE or f&FlagsSupercruise or f2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive) or bool(f&FlagsDocked)!=docked or ship.get('status')!=('docked' if docked else 'in_space')):raise Blocked('station flight/focus/ship profile unverified')
        if (s.get('Destination_System'),s.get('Destination_Body'),s.get('Destination_Name'))!=(target.system.address,self.task.body,target.station):raise Blocked('exact station selection changed')
        if type(self.task.body) is not int or self.task.body<=0 or type(self.task.market) is not int or self.task.market<=0:raise Blocked('station BodyID or MarketID unbound')
        return copy.deepcopy(o),cur,w
    def _frame(self,focus,docked,recognize):
        o,cur,w=self._context(focus,docked);frame,t,w2=self.capture();validate_window(w2)
        if w!=w2 or not self._fresh(t):raise Blocked('capture changed or stale')
        if not isinstance(frame,np.ndarray) or frame.dtype!=np.uint8 or frame.shape not in ((1600,2560,3),(1600,2560,4)):raise Blocked('uncalibrated frame geometry')
        img=cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR) if frame.shape[2]==4 else frame
        rec=recognize(img,o,t);digest=rec.get('frame_id',rec.get('frame_sha256'))
        if digest!=frame_digest(img):raise Blocked('frame digest mismatch')
        after,cur2,w3=self._context(focus,docked)
        if cur2!=cur or w3!=w or after.flight.status!=o.flight.status or after.flight.ship!=o.flight.ship or not self._fresh(t):raise Blocked('context changed during recognition')
        return img,after,Receipt(t,w,cur,rec)
    def _record(self,r,kind,event_id):
        if not isinstance(r,Record) or not isinstance(r.data,dict) or r.data.get('event')!=kind or r.file!=self.task.cursor.generation or r.sequence>self.task.cursor.sequence or self.task._event_id(Cursor(r.file,r.sequence),r.data)!=event_id:raise Blocked('actual consumed exact journal record required')
        return r.data
    def sample_normal(self,drop:Record,exit:Record):
        self.clear()
        if self.task.phase!=Phase.DOCK_READY:raise Blocked('station task not ready for docking evidence')
        d=self._record(drop,'SupercruiseDestinationDrop',self.task.drop_event);e=self._record(exit,'SupercruiseExit',self.task.exit_event)
        if exit.sequence<=drop.sequence or e.get('BodyID')!=self.task.body or e.get('Body')!=self.task.target.station or d.get('MarketID')!=self.task.market or not 0<=exit.time-drop.time<=30:raise Blocked('drop/exit identity mismatch')
        def recognize(img,o,t):
            c=NormalContext(self.task.target.system.name,self.task.target.system.address,self.task.target.station,self.task.market,o.flight.status,o.flight.ship,d,e,True,True,t)
            if self.fast_model is not None:return fast_docking.normal(img,self.fast_model,self.task.target.station,c,self.clock())
            return normal_inspect(img,self.ocr,self.task.target.station,c,self.clock())
        _,_,r=self._frame(0,False,recognize)
        if r.result.get('docking_distance_evidence') is not True:raise Blocked('station distance/speed not verified within docking gate')
        self.normal=r;return r
    def _inspect_contacts(self,img):
        if self.fast_model is not None:return fast_docking.contacts(img,self.fast_model,self.task.target.station)
        return contacts_inspect(img,self.ocr,self.task.target.station)
    def sample_contact_row(self):
        self.row=None
        try:
            if self.task.phase!=Phase.DOCK_READY or self.normal is None or not self._fresh(self.normal.t):raise Blocked('fresh stationary normal HUD required')
            _,_,r=self._frame(2,False,lambda img,o,t:self._inspect_contacts(img))
            if r.result.get('classification')!='request_unselected' or r.result.get('exact_target') is not True or r.result.get('contact_highlighted') is not True or r.window!=self.normal.window or r.cursor!=self.normal.cursor or not self._fresh(self.normal.t):raise Blocked('exact contact selection unverified')
            self.row=r;return r
        except Exception:self.clear();raise
    def authorize_docking(self):
        n,row=self.normal,self.row;self.clear() # no repeated proof or retry
        if self.task.phase!=Phase.DOCK_READY or n is None or row is None or not self._fresh(n.t) or not self._fresh(row.t):raise Blocked('fresh normal and contact row receipts required')
        _,o,r=self._frame(2,False,lambda img,o,t:self._inspect_contacts(img))
        if (r.result.get('classification')!='request_selected' or r.result.get('request_evidence') is not True or r.result.get('exact_target') is not True or r.window!=n.window or r.window!=row.window or r.cursor!=n.cursor or r.cursor!=row.cursor or not self._fresh(n.t) or not self._fresh(row.t)):raise Blocked('fresh selected request not verified')
        ev=r.result['evidence'];distance=n.result['evidence']['left_distance']['text'];speed=n.result['speed_mps'];now=self.clock()
        # Original exact normal-space distance, not extrapolated from panel OCR.
        p=PanelObservation([ev['tab']['text']],[ev['row']['text']],[ev['action']['text']],[distance],self.task.target.station,n.t,r.t,o.flight.captured_at,True,True,True,r.window.hwnd,r.window.hwnd,speed,n.t)
        return self.task.authorize_docking(o,p,now)
    def authorize_service(self):
        if self.task.phase!=Phase.SERVICING or self.task.service is None or self.task.service.phase!=ServicePhase.READY or self.task.pending is not None:raise Blocked('station service not ready')
        action=ORDER[self.task.service.index];idx=VERIFIED_LABELS[action][1]
        img,o,r=self._frame(0,True,lambda img,o,t:self.service(img,self.ocr));rec=r.result
        if rec.get('action')!=action or rec.get('highlight')!=idx:raise Blocked('wrong service selection')
        full=rec.get('full_verified') is True
        if full:
            proof=self.service.full_detector(img,action)
            if proof is None or not already_full(action,proof.label,disabled_visual_verified=proof.disabled_visual_verified,hull_pct=proof.hull_pct):raise Blocked('disabled full-state proof missing')
            label=proof.label.text;cost=0
        else:
            q=rec.get('quote_candidate')
            if rec.get('verified') is not True or not isinstance(q,dict) or type(rec.get('cost')) is not int or rec['cost']<=0 or rec['cost']!=q.get('cost') or normalized(q.get('label',''))!=normalized(VERIFIED_LABELS[action][0]):raise Blocked('exact payable service quote missing')
            label=q['label'];cost=rec['cost']
        e=ServiceEvidence(self.task.target.system.name,self.task.target.station,self.task.market,True,True,True,action,label,label,True,True,not full,cost,True,o.flight.status['Balance'],r.t,full)
        return self.task.authorize_service(o,e,self.clock())
