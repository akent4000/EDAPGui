"""Pure/injected menu-only station driver for Elite Dangerous.
No capture, actual key mapping, input implementation, UI launch or flight.
One token per freshly verified menu transition. Final Select is single-use;
ambiguous acknowledgement, changed target, unknown tab, shaded/cancel state
stop rather than repeat a command. Driver outputs menu intents only.
"""
from dataclasses import dataclass,asdict
import math
from docking_validation_lab import normalized
from nav_fixture_recognition import Text,exact as nav_exact,LABELS
from contacts_fixture_recognition import exact as contacts_exact,CONTACTS
from jump_validation_lab import System,PRE_BLOCK,UNSAFE2,DISRUPTING_EVENTS
from EDAP_data import FlagsInMainShip,FlagsSupercruise,Flags2SupercruiseAssistActive,Flags2FsdHyperdriveCharging,Flags2FsdScoActive
from station_align_evidence import StationProof
from station_task_orchestrator import StationSignal,MenuProof
from docking_evidence_adapter import Cursor

TABS=('navigation','transactions','contacts','target')
TAB_LABELS={'ru':{'navigation':'\u041d\u0430\u0432\u0438\u0433\u0430\u0446\u0438\u044f','transactions':'\u0422\u0440\u0430\u043d\u0437\u0430\u043a\u0446\u0438\u0438','contacts':'\u041a\u043e\u043d\u0442\u0430\u043a\u0442\u044b','target':'\u0426\u0435\u043b\u044c'}}
TERMINAL=('complete','blocked','uncertain')

@dataclass(frozen=True)
class MenuTarget:
    system:System
    station:str
    body:int|None=None

@dataclass(frozen=True)
class TabProof:
    tab:str
    label:Text
    selected:bool
    captured_at:float

@dataclass(frozen=True)
class SCAControl:
    state:str  # not_armed | armed | active | shaded | cancel_visible | unknown
    system:System
    station:str
    body:int
    verified:bool
    captured_at:float
    source:str

@dataclass(frozen=True)
class MenuFrame:
    captured_at:float
    status:dict  # cleaned game Status data, not cached target guesses
    current:System  # exact latest journal system
    game_hwnd:int|None
    foreground_hwnd:int|None
    cursor:Cursor
    journal_complete:bool
    # Records after previous frame, each (sequence, dict), from trusted adapter.
    journal_events:tuple=()
    nav:dict|None=None
    contacts:dict|None=None
    tab:TabProof|None=None
    station_signal:StationSignal|None=None
    station_proof:StationProof|None=None
    sca_control:SCAControl|None=None
    action_enabled:bool=False  # independently verified on this exact UI frame

@dataclass(frozen=True)
class MenuToken:
    id:int
    action:str
    target:MenuTarget
    cursor:Cursor
    captured_at:float
    final_select:bool=False
    menu_proof:MenuProof|None=None

@dataclass(frozen=True)
class Decision:
    status:str
    reason:str=''
    token:MenuToken|None=None


def _text(value):
    if not isinstance(value,dict):return Text('',0.)
    t=value.get('text');c=value.get('confidence')
    if not isinstance(t,str) or type(c) not in (int,float) or not math.isfinite(c) or not 0<=c<=1:return Text('',0.)
    return Text(t,float(c))


def _row_label(text):
    s=normalized(text.text)
    if s.startswith('<') and s.endswith('>'):s=s[1:-1].strip()
    return s if text.confidence>=.75 and s else None


class StationMenuDriver:
    def __init__(self,target:MenuTarget,goal,*,max_rows=24,max_tabs=3,max_actions=32,max_seconds=90,max_age=1.0,direction='down',close_panel=True):
        if not isinstance(target.system,System) or not isinstance(target.station,str) or not target.station or target.station.strip()!=target.station or (target.body is not None and (type(target.body) is not int or target.body<=0)):raise ValueError('exact local station required')
        if goal not in ('select','arm_sca') or direction not in ('up','down') or not 1<=max_rows<=40 or not 0<=max_tabs<=4 or not 1<=max_actions<=48 or not 0<max_seconds<=120 or not 0<max_age<=1.5:raise ValueError('invalid bounded menu options')
        self.target=target;self.goal=goal;self.body=target.body;self.max_rows=max_rows;self.max_tabs=max_tabs;self.max_actions=max_actions;self.max_seconds=max_seconds;self.max_age=max_age;self.direction=direction;self.close_panel=close_panel
        self.started=None;self.last_now=None;self.last_capture=None;self.cursor=None;self.hwnd=None;self.rows_seen=set();self.tabs_seen=set();self.row_steps=0;self.tab_steps=0;self.actions=0
        self.pending=None;self.pending_deadline=None;self.expected=None;self.pending_before=None;self.final_issued=False;self.goal_confirmed=False;self.status='ready';self.reason='';self.history=[]

    def checkpoint(self):
        return {'schema_version':1,'goal':self.goal,'target':asdict(self.target),'bound_body':self.body,'status':self.status,'reason':self.reason,'cursor':asdict(self.cursor) if self.cursor else None,'pending':asdict(self.pending) if self.pending else None,'final_issued':self.final_issued,'actions':self.actions,'row_steps':self.row_steps,'tab_steps':self.tab_steps,'history':list(self.history),'automatic_resume':False}
    def _stop(self,reason,*,uncertain=False):
        if self.status not in TERMINAL:self.status='uncertain' if uncertain or self.pending is not None else 'blocked';self.reason=reason
        return Decision(self.status,self.reason)
    def fail_dispatch(self,reason='menu_dispatch_unconfirmed'):return self._stop(reason,uncertain=True)
    def reject_before_dispatch(self,reason):
        if self.pending is not None:self.history.append({'id':self.pending.id,'not_dispatched':reason})
        self.pending=None
        return self._stop(reason)
    def _fresh(self,stamp,now):return type(stamp) in (int,float) and math.isfinite(stamp) and 0<=now-stamp<=self.max_age
    def _time(self,frame,now):
        if type(now) not in (int,float) or not math.isfinite(now) or (self.last_now is not None and now<self.last_now) or not self._fresh(frame.captured_at,now):return 'stale_or_invalid_menu_clock'
        self.last_now=now
        if self.started is None:self.started=now
        if now-self.started>=self.max_seconds:return 'menu_task_timeout'
        if self.last_capture is not None and frame.captured_at<=self.last_capture:return 'non_new_menu_frame'
        self.last_capture=frame.captured_at
        return None

    def _validate(self,frame,now):
        fault=self._time(frame,now)
        if fault:return fault
        if frame.current!=self.target.system or not frame.game_hwnd or frame.foreground_hwnd!=frame.game_hwnd:return 'wrong_current_system_or_foreground'
        if self.hwnd is None:self.hwnd=frame.game_hwnd
        if self.hwnd!=frame.game_hwnd:return 'game_window_changed'
        if not isinstance(frame.cursor,Cursor) or not frame.cursor.generation or type(frame.cursor.sequence) is not int or frame.cursor.sequence<0 or frame.journal_complete is not True:return 'journal_tail_unverified'
        if self.cursor is not None:
            if frame.cursor.generation!=self.cursor.generation:return 'journal_rotation'
            seq=self.cursor.sequence
            for item in frame.journal_events:
                if not isinstance(item,tuple) or len(item)!=2:return 'invalid_journal_delta'
                n,event=item
                if type(n) is not int or n!=seq+1 or not isinstance(event,dict):return 'journal_sequence_gap'
                seq=n
                if event.get('event') in DISRUPTING_EVENTS or event.get('event') in ('StartJump','SupercruiseExit','SupercruiseDestinationDrop','DockingRequested','DockingGranted','Docked','NavRoute','NavRouteClear','FSDTarget','HeatDamage'):return 'unexpected_journal_event:'+str(event.get('event'))
            if seq!=frame.cursor.sequence:return 'journal_sequence_gap'
        elif frame.journal_events:return 'ambiguous_initial_journal_delta'
        self.cursor=frame.cursor
        s=frame.status
        if not isinstance(s,dict):return 'invalid_status'
        f=s.get('Flags');f2=s.get('Flags2');focus=s.get('GuiFocus')
        if type(f) is not int or type(f2) is not int or type(focus) is not int or min(f,f2,focus)<0 or not f&FlagsInMainShip or not f&FlagsSupercruise or f&PRE_BLOCK or f2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive):return 'unsafe_station_menu_flight_state'
        if focus not in (0,2):return 'wrong_gui_focus'
        signal=frame.station_signal
        if not isinstance(signal,StationSignal) or signal.system!=self.target.system or signal.station!=self.target.station or signal.is_station is not True or not signal.event_identity or type(signal.event_time) is not int or type(signal.location_time) is not int or signal.event_time<signal.location_time or not isinstance(signal.signal_type,str) or not (signal.signal_type.startswith('Station') or signal.signal_type=='Outpost'):return 'station_signal_unverified'
        return None

    def _selected(self,frame):
        s=frame.status;body=s.get('Destination_Body')
        return (s.get('Destination_System')==self.target.system.address and s.get('Destination_Name')==self.target.station and type(body) is int and body>0 and (self.body is None or body==self.body))
    def _selected_proof(self,frame,*,bind=False):
        if not self._selected(frame):return False
        p=frame.station_proof
        if not isinstance(p,StationProof) or p.system!=self.target.system or p.name!=self.target.station or p.body!=frame.status['Destination_Body'] or not p.journal_event or p.journal_time<p.location_time:return False
        if bind:self.body=p.body
        return True
    def _native(self,frame):return bool(frame.status['Flags2']&Flags2SupercruiseAssistActive)
    def _sca(self,frame,now):
        if self._native(frame):return 'active' if self._selected_proof(frame) else 'wrong_active_target'
        c=frame.sca_control
        if not isinstance(c,SCAControl) or c.verified is not True or not self._fresh(c.captured_at,now) or c.system!=self.target.system or c.station!=self.target.station or type(c.body) is not int or c.body!=frame.status.get('Destination_Body') or not isinstance(c.source,str) or not c.source.strip():return 'unknown'
        if c.state=='active':return 'unknown'  # UI claim cannot replace raw bit
        return c.state if c.state in ('not_armed','armed','shaded','cancel_visible') else 'unknown'

    def _nav(self,frame):
        r=frame.nav
        if not isinstance(r,dict) or r.get('target')!=self.target.station:return None,None,None
        e=r.get('evidence')
        if not isinstance(e,dict):return None,None,None
        cl=r.get('classification');ratios=e.get('highlight_ratios',{})
        def ratio_ok(a,b,c):
            try:return float(ratios[a])>.80 and float(ratios[b])<.20 and float(ratios[c])<.20
            except (TypeError,ValueError,KeyError):return False
        if cl in ('navigation_row','selected_target_hud') and ratio_ok('nav','lock','sca'):
            text=_text(e.get('row'));label=_row_label(text)
            if not label:return None,None,None
            exact=bool(r.get('exact_target') is True and nav_exact(text,self.target.station,marked=True))
            return 'row',label,exact
        if cl=='station_dialog':
            text=_text(e.get('dialog_station'));action=r.get('action')
            if not nav_exact(text,self.target.station) or r.get('exact_target') is not True:return 'wrong_dialog',None,False
            if action=='lock' and ratio_ok('lock','nav','sca') and nav_exact(_text(e.get('dialog_action')),LABELS['lock']):return 'dialog','lock',True
            if action=='sca' and ratio_ok('sca','nav','lock') and nav_exact(_text(e.get('dialog_action')),LABELS['sca']):return 'dialog','sca',True
            return 'unselected_dialog',None,True
        return None,None,None

    def _contacts(self,frame):
        r=frame.contacts
        if not isinstance(r,dict) or r.get('classification') not in ('contacts','request_selected','request_unselected','cancel_visible'):return None
        e=r.get('evidence',{});ratios=e.get('ratios',{})
        try:valid=float(ratios['tab'])>=.80 and contacts_exact(_text(e.get('tab')),CONTACTS)
        except (ValueError,TypeError,KeyError):valid=False
        return r.get('classification') if valid else None

    def _tab(self,frame,now):
        kind,_,_=self._nav(frame);contact=self._contacts(frame);found=[]
        if kind=='row':found.append('navigation')
        if contact:found.append('contacts')
        p=frame.tab
        if isinstance(p,TabProof) and p.tab in TABS and p.selected is True and self._fresh(p.captured_at,now) and p.label.confidence>=.82 and nav_exact(p.label,TAB_LABELS['ru'][p.tab]):found.append(p.tab)
        return found[0] if found and len(set(found))==1 else None

    def _issue(self,frame,now,action,expected,*,final=False):
        if self.pending is not None:return self._stop('unconfirmed_prior_menu_action')
        if self.actions>=self.max_actions:return self._stop('menu_action_budget_exceeded')
        if final and self.final_issued:return self._stop('final_select_already_issued',uncertain=True)
        proof=None
        if final:
            proof=MenuProof(frame.captured_at,frame.nav,frame.action_enabled,frame.foreground_hwnd,frame.game_hwnd,self._sca(frame,now))
            self.final_issued=True
        self.actions+=1;self.pending=MenuToken(self.actions,action,MenuTarget(self.target.system,self.target.station,self.body),frame.cursor,frame.captured_at,final,proof)
        self.expected=expected;self.pending_before=(frame.status.get('Destination_System'),frame.status.get('Destination_Body'),frame.status.get('Destination_Name'))
        self.pending_deadline=now+(5. if final else 3.);self.history.append({'id':self.actions,'intent':action,'at':now});self.status='pending'
        return Decision('action',token=self.pending)

    def _ack(self,frame,now,kind,value,exact,tab,sca):
        token=self.pending;action=token.action;focus=frame.status['GuiFocus'];success=False;contradiction=None
        if now>=self.pending_deadline:return self._stop('unconfirmed_'+action,uncertain=True)
        if action=='open_navigation_panel':
            success=focus==2 and tab is not None
        elif action=='previous_tab':
            success=focus==2 and tab==self.expected
            if tab is not None and tab not in (self.expected,self.pending_before_tab):contradiction='unexpected_tab_transition'
        elif action in ('scroll_up','scroll_down'):
            success=kind=='row' and value!=self.expected and value is not None
            if kind in ('dialog','wrong_dialog','unselected_dialog'):contradiction='unexpected_dialog_while_scrolling'
            if success and value in self.rows_seen:contradiction='row_wrap_or_repeat'
        elif action=='open_station_dialog':
            success=kind=='dialog' and exact
            if kind=='wrong_dialog':contradiction='wrong_station_dialog'
        elif action in ('highlight_lock','highlight_sca'):
            success=kind=='dialog' and value==self.expected and exact
            if kind=='wrong_dialog':contradiction='wrong_station_dialog'
        elif action=='confirm_lock_once':
            success=self._selected_proof(frame,bind=True)
            actual=(frame.status.get('Destination_System'),frame.status.get('Destination_Body'),frame.status.get('Destination_Name'))
            if actual!=self.pending_before and not self._selected(frame):contradiction='lock_selected_wrong_target'
        elif action=='confirm_sca_once':
            success=self._selected_proof(frame,bind=True) and sca in ('armed','active')
            if not self._selected(frame):contradiction='target_changed_after_sca_select'
            elif sca in ('shaded','cancel_visible'):contradiction='sca_'+sca+'_after_select'
        elif action=='close_navigation_panel':success=focus==0
        if contradiction:return self._stop(contradiction,uncertain=True)
        if success:
            self.history.append({'id':token.id,'confirmed':action,'at':now});self.pending=None;self.pending_deadline=None;self.status='ready'
            if token.final_select:self.goal_confirmed=True
            if action=='close_navigation_panel':self.status='complete';self.reason='goal_confirmed_cockpit';return Decision(self.status,self.reason)
            return Decision('observed',action+'_confirmed')
        if now>=self.pending_deadline:return self._stop('unconfirmed_'+action,uncertain=True)
        return Decision('waiting','awaiting_'+action)

    def step(self,frame,now):
        """One fresh frame, at most one token. Caller persists before dispatch."""
        if self.status in TERMINAL:return Decision(self.status,self.reason)
        if not isinstance(frame,MenuFrame):return self._stop('invalid_menu_frame')
        fault=self._validate(frame,now)
        if fault=='non_new_menu_frame':return Decision('waiting',fault) if self.pending and now<self.pending_deadline else self._stop(fault)
        if fault:return self._stop(fault)
        focus=frame.status['GuiFocus'];kind,value,exact=self._nav(frame);contact=self._contacts(frame);tab=self._tab(frame,now);sca=self._sca(frame,now)
        if contact=='cancel_visible':return self._stop('docking_cancel_visible_no_menu_action')
        if sca=='wrong_active_target':return self._stop('native_sca_controls_other_target')
        if self.goal=='arm_sca' and not self._selected(frame):return self._stop('select_exact_local_station_first')
        if self.pending:return self._ack(frame,now,kind,value,exact,tab,sca)
        if self.goal=='select' and self._selected(frame):
            if not self._selected_proof(frame,bind=True):return self._stop('selected_station_journal_proof_missing')
            self.goal_confirmed=True
        if self.goal=='arm_sca' and not self._selected_proof(frame,bind=True):return self._stop('selected_station_journal_proof_missing')
        if sca=='active':
            self.status='complete';self.reason='native_sca_already_active';return Decision(self.status,self.reason)
        if self.goal=='arm_sca' and sca=='armed':self.goal_confirmed=True
        if self.goal=='arm_sca' and sca in ('shaded','cancel_visible'):return self._stop('sca_'+sca+'_no_select')
        if self.goal_confirmed:
            if focus==0 or not self.close_panel:
                self.status='complete';self.reason='exact_goal_confirmed';return Decision(self.status,self.reason)
            if kind=='row' and tab=='navigation':return self._issue(frame,now,'close_navigation_panel','cockpit')
            return self._stop('goal_confirmed_but_panel_close_unverified')
        if focus==0:return self._issue(frame,now,'open_navigation_panel','verified_external_tab')
        if tab is not None and tab!='navigation' and kind not in ('dialog','wrong_dialog','unselected_dialog'):
            if self.tab_steps>=self.max_tabs or tab in self.tabs_seen:return self._stop('tab_budget_or_repeat')
            self.tabs_seen.add(tab);self.tab_steps+=1;self.pending_before_tab=tab
            return self._issue(frame,now,'previous_tab',TABS[TABS.index(tab)-1])
        if kind=='row' and tab=='navigation':
            if exact:
                return self._issue(frame,now,'open_station_dialog','exact_station_dialog')
            if self.row_steps>=self.max_rows or value in self.rows_seen:return self._stop('station_row_budget_or_repeat')
            self.rows_seen.add(value);self.row_steps+=1
            return self._issue(frame,now,'scroll_'+self.direction,value)
        if kind=='wrong_dialog':return self._stop('wrong_station_dialog')
        if kind=='unselected_dialog':return self._stop('dialog_action_unselected_or_ambiguous')
        if kind=='dialog' and exact:
            wanted='lock' if self.goal=='select' else 'sca'
            if value!=wanted:return self._issue(frame,now,'highlight_'+wanted,wanted)
            if frame.action_enabled is not True:return self._stop('selected_action_not_enabled_or_shaded')
            if wanted=='sca' and sca!='not_armed':return self._stop('sca_arm_state_unverified_no_toggle')
            return self._issue(frame,now,'confirm_'+wanted+'_once',wanted,final=True)
        return self._stop('unknown_or_unverified_menu_layout')


def run_menu_driver(driver,*,observe,dispatch,monotonic,sleep,checkpoint,authorize_final):
    """Injected bounded driver. No implementation of game operations here.

    `observe()` returns MenuFrame. `dispatch(token)` is caller-owned exactly
    once; final select requires `authorize_final(token, frame) is True` (e.g.
    a StationTask token). Persist checkpoint BEFORE dispatch. No retry on
    exception or ambiguous outcome. Caller must release menu keys itself.
    """
    for _ in range(600):
        try:
            frame=observe();decision=driver.step(frame,monotonic())
            checkpoint(driver.checkpoint())
            if decision.status in TERMINAL:return decision
            if decision.status=='action':
                if decision.token.final_select and authorize_final(decision.token,frame) is not True:
                    final=driver.reject_before_dispatch('final_select_not_authorized');checkpoint(driver.checkpoint());return final
                if not driver._fresh(decision.token.captured_at,monotonic()):
                    final=driver.reject_before_dispatch('menu_action_evidence_expired_before_dispatch');checkpoint(driver.checkpoint());return final
                if dispatch(decision.token) is not True:
                    final=driver.fail_dispatch();checkpoint(driver.checkpoint());return final
            sleep(.08)
        except Exception as exc:
            decision=driver.fail_dispatch(str(exc)) if driver.pending else driver._stop(str(exc))
            try:checkpoint(driver.checkpoint())
            except Exception:pass
            return decision
    result=driver.fail_dispatch('menu_poll_budget_exceeded') if driver.pending else driver._stop('menu_poll_budget_exceeded')
    checkpoint(driver.checkpoint());return result
