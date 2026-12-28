"""Offline-testable, bounded Elite Dangerous galaxy map text and route evidence.
No OS calls, input implementation, focus stealing, route clicks, or FSD.
Caller supplies verified same-game observations and only exact injected text
scan-code callbacks. Route reconciliation is read-only and fail closed.
"""
from dataclasses import dataclass,asdict
from enum import Enum
import re,math,hashlib,json
from trade_snapshot_adapter import Batch,Cursor,Rejected,timestamp
from jump_validation_lab import System,UNSAFE2
from multi_jump_sequence import _contiguous
from EDAP_data import (FlagsDocked,FlagsInMainShip,FlagsFsdCharging,FlagsFsdJump,
    FlagsIsInDanger,FlagsOverHeating,FlagsBeingInterdicted,Flags2FsdHyperdriveCharging)

EN_US=0x04090409
SCANS=dict(zip('1234567890',range(2,12)))
SCANS.update(dict(zip('qwertyuiop',range(16,26))))
SCANS.update(dict(zip('asdfghjkl',range(30,39))))
SCANS.update(dict(zip('zxcvbnm',range(44,51))))
SCANS.update({'-':12,"'":40,' ':57,'.':52})
BACKSPACE=14
UNSAFE=FlagsFsdCharging|FlagsFsdJump|FlagsIsInDanger|FlagsOverHeating|FlagsBeingInterdicted

@dataclass(frozen=True)
class MapView:
    captured_at:float
    hwnd:int
    foreground_hwnd:int
    pid:int
    thread:int
    status:dict
    current:System
    ship_id:int
    search_field_focused:bool=False
    field_verified:bool=False
    text:str|None=None
    text_verified:bool=False
    caret_at_end:bool=False
    modifiers_clear:bool=False

@dataclass(frozen=True)
class TextResult:
    status:str
    reason:str
    target:System
    typed:int
    erased:int
    original_layout:int|None
    restored:bool

def _map_context(v,initial,now,*,search=False,allow_closed=False):
    if not isinstance(v,MapView) or not isinstance(v.status,dict):return False
    if (type(v.captured_at) not in (int,float) or not math.isfinite(v.captured_at) or not 0<=now-v.captured_at<=.5
        or type(v.hwnd) is not int or v.hwnd<=0 or v.foreground_hwnd!=v.hwnd or type(v.pid) is not int or v.pid<=0 or type(v.thread) is not int or v.thread<=0
        or (v.hwnd,v.pid,v.thread,v.current,v.ship_id)!=(initial.hwnd,initial.pid,initial.thread,initial.current,initial.ship_id)):return False
    s=v.status;f=s.get('Flags');f2=s.get('Flags2')
    if type(f) is not int or type(f2) is not int or min(f,f2)<0 or not f&FlagsInMainShip or not f&FlagsDocked or f&UNSAFE or f2&(UNSAFE2|Flags2FsdHyperdriveCharging) or type(s.get('GuiFocus')) is not int or s['GuiFocus'] not in ((0,6) if allow_closed and not search else (6,)):return False
    return not search or v.search_field_focused is True and v.field_verified is True and v.modifiers_clear is True

def _same_text(a,b):
    return isinstance(a,str) and isinstance(b,str) and a.casefold()==b.casefold()

def type_system_search(initial,target,*,observe,identity,get_layout,installed_layouts,request_layout,key_down,key_up,monotonic,sleep,
                       hold=.10,gap=.09,layout_wait=1.0,max_seconds=30):
    """Only bounded search-field text, no Enter or result clicks.
    API callbacks: observe()->fresh MapView; identity(hwnd)->(pid,thread);
    get_layout(thread)->HKL integer; installed_layouts()->HKLs; request_layout
    (hwnd,hkl) posts only to that window (not global or thread activation);
    key_down/up(scan); monotonic/sleep. Restore original game-thread HKL in
    finally, even if game loses foreground, only if same hwnd/pid/thread and
    the current layout is still the exact HKL we requested. Never overwrite an
    independently changed layout. Caller supplies exclusive UI ownership.
    """
    typed=erased=0;attempted=False;old=None;switched=False;restored=False;reason='';status='blocked'
    if not isinstance(target,System):raise ValueError('exact system required')
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .'-]{0,62}[A-Za-z0-9]|[A-Za-z0-9]",target.name)
        or not .07<=hold<=.15 or not .05<=gap<=.15 or not .1<=layout_wait<=2 or not 5<=max_seconds<=45):
        return TextResult('blocked','unsupported system search text or duration',target,0,0,None,False)
    started=monotonic()
    def same_window():return identity(initial.hwnd)==(initial.pid,initial.thread)
    def fresh():
        if monotonic()-started>=max_seconds:raise Rejected('text_entry_timeout')
        v=observe()
        if not same_window() or not _map_context(v,initial,monotonic(),search=True):raise Rejected('game_map_or_search_focus_lost')
        return v
    def wait_hkl(wanted,*,check_focus):
        until=monotonic()+layout_wait
        for _ in range(50):
            if not same_window():return False
            if check_focus:fresh()
            if get_layout(initial.thread)==wanted:return True
            if monotonic()>=until:return False
            sleep(.025)
        return False
    def stroke(scan):
        nonlocal attempted
        fresh()
        if get_layout(initial.thread)!=EN_US:raise Rejected('game_thread_layout_changed')
        attempted=True
        try:
            key_down(scan)
            sleep(hold)
        finally:
            key_up(scan)
        sleep(gap)
    try:
        if not _map_context(initial,initial,started,search=True) or not initial.text_verified or not isinstance(initial.text,str) or len(initial.text)>64 or any(ord(c)<32 for c in initial.text):
            raise Rejected('initial_search_field_unverified')
        if initial.text and initial.caret_at_end is not True:raise Rejected('existing_search_caret_unverified')
        now_view=fresh()
        if now_view.text_verified is not True or now_view.text!=initial.text or (initial.text and now_view.caret_at_end is not True):raise Rejected('search_field_changed_before_entry')
        if _same_text(initial.text,target.name):
            return TextResult('complete','already exact search text',target,0,0,None,True)
        old=get_layout(initial.thread)
        if type(old) is not int or old<=0:raise Rejected('original_game_layout_unknown')
        if EN_US not in installed_layouts():raise Rejected('English US HKL not installed')
        if old!=EN_US:
            fresh()
            # Mark request before invocation; even throwing PostMessage adapter
            # may have delivered the request, so finally rechecks actual HKL.
            switched=True
            request_layout(initial.hwnd,EN_US)
            if not wait_hkl(EN_US,check_focus=True):raise Rejected('targeted_English_layout_not_confirmed')
        else:restored=True
        for _ in initial.text:
            stroke(BACKSPACE);erased+=1
        if initial.text:
            v=fresh()
            if v.text_verified is not True or v.text!='':raise Rejected('search_clear_not_confirmed')
        for c in target.name.casefold():
            stroke(SCANS[c]);typed+=1
        final=fresh()
        if final.text_verified is not True or not _same_text(final.text,target.name):raise Rejected('final_exact_search_text_not_confirmed')
        status='complete';reason='exact search text independently verified'
    except Exception as exc:
        status='uncertain' if switched or attempted or typed or erased else 'blocked';reason=str(exc)
    finally:
        if switched:
            try:
                if not same_window():raise Rejected('original_game_window_identity_lost')
                actual=get_layout(initial.thread)
                if actual==old:restored=True
                elif actual==EN_US:
                    request_layout(initial.hwnd,old)
                    restored=wait_hkl(old,check_focus=False)
                else:raise Rejected('external_layout_change_not_overwritten')
                if not restored:raise Rejected('original_game_layout_restore_not_confirmed')
            except Exception as exc:
                status='uncertain';reason+='; '+str(exc);restored=False
    return TextResult(status,reason,target,typed,erased,old,restored)

class Phase(str,Enum):
    WAIT='waiting'
    READY='ready'
    BLOCKED='blocked'

@dataclass(frozen=True)
class RouteUI:
    captured_at:float
    target:System
    destination_verified:bool
    jumps:int
    jumps_verified:bool
    fast_mode_verified:bool=False

@dataclass(frozen=True)
class RouteResult:
    phase:Phase
    reason:str
    route:tuple=()
    next_system:System|None=None
    cursor:Cursor|None=None
    route_event:str|None=None
    target_event:str|None=None
    def to_dict(self):return {**asdict(self),'automatic_dispatch':False}

class MapRouteGate:
    """Observe journal/file/Status agreement after one caller-owned plot.
    Fresh NavRoute event in the post-plot batch is mandatory. UI hop count
    mismatch remains WAIT (never authorizes a stale multi-hop route).
    Each poll re-reads complete suffix from original cursor, no mutable resume.
    """
    def __init__(self,initial,origin,target,tail,now,wall_time,*,expected_hops,max_wait=30,require_fast=False):
        if not isinstance(origin,System) or not isinstance(target,System) or origin==target or initial.current!=origin or not _map_context(initial,initial,now) or not isinstance(tail,Cursor) or not tail.file or tail.sequence<0 or type(expected_hops) is not int or not 1<=expected_hops<=16 or not 1<=max_wait<=60 or not math.isfinite(wall_time):raise ValueError('invalid map route baseline')
        self.initial=initial;self.origin=origin;self.target=target;self.tail=tail;self.started=now;self.arm_wall=math.floor(wall_time);self.deadline=now+max_wait
        self.expected_hops=expected_hops;self.require_fast=require_fast is True;self.last_now=now;self.last_wall=wall_time
        self.result=RouteResult(Phase.WAIT,'await fresh route evidence',cursor=tail);self._prefix=();self._last_cursor=tail
        self._latest_target_record=None;self._retained_direct_target=None
    def _block(self,reason):
        self.result=RouteResult(Phase.BLOCKED,str(reason),cursor=self._last_cursor);return self.result
    def _wait(self,reason):
        self.result=RouteResult(Phase.WAIT,str(reason),cursor=self._last_cursor);return self.result
    def observe(self,v,batch,route_json,ui,now,*,wall_time,allow_closed=False):
        if self.result.phase!=Phase.WAIT:return self.result
        try:
            if not math.isfinite(now) or not self.last_now<=now<self.deadline or not math.isfinite(wall_time) or wall_time<self.last_wall:raise Rejected('route_evidence_timeout_or_clock')
            self.last_now=now;self.last_wall=wall_time
            if not _map_context(v,self.initial,now,allow_closed=allow_closed):raise Rejected('map_foreground_or_ship_changed')
            _contiguous(self.tail,batch)
            if batch.cursor.file!=self.tail.file or batch.capped:raise Rejected('route_journal_discontinuity')
            prefix=tuple(hashlib.sha256(json.dumps({'id':r.identity,'data':r.data},sort_keys=True,separators=(',',':')).encode()).hexdigest() for r in batch.records)
            if prefix[:len(self._prefix)]!=self._prefix or batch.cursor.sequence<self._last_cursor.sequence:raise Rejected('route_journal_changed')
            self._prefix=prefix;self._last_cursor=batch.cursor
            route_event=None;target_event=None;last=self.arm_wall
            for r in batch.records:
                kind=r.data.get('event')
                if not last<=r.time<=math.floor(wall_time)+1:raise Rejected('route_journal_time_disagreement')
                last=r.time
                if kind in ('LoadGame','Shutdown','Died','Resurrect','Undocked','Docked','Location','StartJump','FSDJump','SupercruiseEntry','SupercruiseExit','ShipyardBuy','ShipyardSwap','ShipyardNew','Loadout','MarketBuy','MarketSell','HeatDamage'):raise Rejected('unexpected_map_event:'+kind)
                if kind=='NavRouteClear':route_event=None;target_event=None
                elif kind=='NavRoute':route_event=r
                elif kind=='FSDTarget':target_event=r
            self._latest_target_record=target_event
            if batch.pending_line:return self._wait('incomplete_journal_line')
            if not isinstance(ui,RouteUI) or type(ui.captured_at) not in (int,float) or not 0<=now-ui.captured_at<=(2.0 if allow_closed and v.status['GuiFocus']==0 else .5) or ui.target!=self.target or ui.destination_verified is not True or ui.jumps_verified is not True or type(ui.jumps) is not int or ui.jumps!=self.expected_hops or self.require_fast and ui.fast_mode_verified is not True:return self._wait('exact_UI_target_or_hop_count_unverified')
            if route_event is None:return self._wait('fresh_NavRoute_journal_event_missing')
            if not isinstance(route_json,dict) or route_json.get('event')!='NavRoute' or not isinstance(route_json.get('Route'),list):return self._wait('NavRoute_file_unavailable')
            route_stamp=timestamp(route_json.get('timestamp'))
            if route_stamp<route_event.time or route_stamp<self.arm_wall:return self._wait('NavRoute_file_predates_plot')
            if route_stamp>math.floor(wall_time)+1:raise Rejected('NavRoute_file_future')
            systems=tuple(System.from_event(x) for x in route_json['Route'])
            if len(systems)<2 or len({x.address for x in systems})!=len(systems):raise Rejected('invalid_route_systems')
            if systems[0]!=self.origin or systems[-1]!=self.target:return self._wait('NavRoute_endpoints_disagree')
            if len(systems)-1!=self.expected_hops:return self._wait('UI_and_NavRoute_hop_count_disagree')
            expected=systems[1]
            if target_event is None and self.expected_hops==1 and self._retained_direct_target is not None:
                target_event=self._retained_direct_target
            if target_event is None:return self._wait('fresh_FSDTarget_journal_event_missing')
            if System.from_event(target_event.data,'Name')!=expected:return self._wait('journal_target_not_first_hop')
            s=v.status;d=s.get('Destination')
            if not isinstance(d,dict) or type(d.get('Body')) is not int or d['Body']!=0 or d.get('System')!=expected.address or d.get('Name')!=expected.name:return self._wait('Status_destination_not_first_hop')
            status_stamp=timestamp(s.get('timestamp'))
            if status_stamp<max(route_event.time,target_event.time) or status_stamp>math.floor(wall_time)+1:return self._wait('Status_route_timestamp_disagreement')
            self.result=RouteResult(Phase.READY,'exact route + first-hop Status and journal confirmed',systems,expected,batch.cursor,route_event.identity,target_event.identity)
            return self.result
        except (Rejected,ValueError,TypeError,AttributeError,KeyError) as exc:return self._block(exc)

@dataclass(frozen=True)
class SelectionProof:
    captured_at:float
    target:System
    selected_exact:bool
    action:str # cancel_route | plot_route, independent visual tooltip
    action_verified:bool
    enabled:bool
    fast_mode_verified:bool
    source:str

@dataclass(frozen=True)
class RouteAction:
    token:str
    action:str
    target:System
    cursor:Cursor
    issued_at:float
    issued_wall:int

class ClearReplot:
    """Single bounded explicit recovery after a failed/stale route recalculation.
    This is planning/verification only, no menu input. Persist each returned
    token before the caller-owned native hold action. No restore/retry.
    """
    def __init__(self,gate):
        if not isinstance(gate,MapRouteGate) or gate.result.phase!=Phase.WAIT:raise ValueError('recovery requires unresolved route gate')
        self.original=gate;self.phase='clear_ready';self.cursor=gate._last_cursor
        self.pending=None;self.reason='';self.clear_event=None;self.clear_time=None
        self.replot_gate=None;self.last_now=gate.last_now;self.last_wall=gate.last_wall;self.deadline=gate.last_now+45
        self.retained_target=gate._latest_target_record
    def checkpoint(self):
        return {'phase':self.phase,'reason':self.reason,'cursor':asdict(self.cursor),
                'target':asdict(self.original.target),'pending':asdict(self.pending) if self.pending else None,
                'clear_event':self.clear_event,'replot':self.replot_gate.result.to_dict() if self.replot_gate else None,'automatic_resume':False}
    def _fail(self,reason):
        if self.phase not in ('complete','blocked','uncertain'):
            self.phase='uncertain' if self.pending else 'blocked';self.reason=str(reason)
        return False
    def _context(self,v,p,now,wall_time,action):
        if (not math.isfinite(now) or not self.last_now<=now<self.deadline or not math.isfinite(wall_time) or wall_time<self.last_wall or not _map_context(v,self.original.initial,now)
            or not isinstance(p,SelectionProof) or not 0<=now-p.captured_at<=.5 or p.target!=self.original.target or p.selected_exact is not True
            or p.action!=action or p.action_verified is not True or p.enabled is not True or not p.source or self.original.require_fast and p.fast_mode_verified is not True):
            return self._fail('selected_system_or_native_route_action_unverified')
        self.last_now=now;self.last_wall=wall_time
        return True
    def _batch(self,batch,*,allow_clear=False):
        _contiguous(self.cursor,batch)
        if batch.cursor.file!=self.cursor.file or batch.pending_line or batch.capped:raise Rejected('recovery_journal_incomplete')
        clear=None;last=math.floor(self.last_wall)-60
        for r in batch.records:
            k=r.data.get('event')
            if not last<=r.time<=math.floor(self.last_wall)+1:raise Rejected('recovery_journal_time_disagreement')
            last=r.time
            if k=='NavRouteClear' and allow_clear:
                if clear is not None:raise Rejected('duplicate_clear_event')
                clear=r
            elif k=='FSDTarget':
                if System.from_event(r.data,'Name')!=self.original.target:raise Rejected('recovery_selected_target_changed')
                self.retained_target=r
            elif k in ('NavRoute','NavRouteClear','LoadGame','Shutdown','Died','Undocked','Docked','Location','StartJump','FSDJump','SupercruiseEntry','ShipyardBuy','ShipyardNew','ShipyardSwap','MarketBuy','MarketSell','HeatDamage'):
                raise Rejected('unexpected_recovery_event:'+str(k))
        self.cursor=batch.cursor
        return clear
    def _issue(self,action,now):
        payload=json.dumps({'action':action,'target':asdict(self.original.target),'cursor':asdict(self.cursor),'at':now},sort_keys=True)
        self.pending=RouteAction(hashlib.sha256(payload.encode()).hexdigest(),action,self.original.target,self.cursor,now,math.floor(self.last_wall))
        return self.pending
    def authorize_clear(self,v,p,batch,route_json,now,*,wall_time):
        if self.phase!='clear_ready' or not self._context(v,p,now,wall_time,'cancel_route'):return None
        try:
            self._batch(batch)
            if not isinstance(route_json,dict) or route_json.get('event')!='NavRoute' or not isinstance(route_json.get('Route'),list):raise Rejected('existing_route_unverified')
            systems=tuple(System.from_event(x) for x in route_json['Route'])
            if len(systems)<2 or systems[0]!=self.original.origin or systems[-1]!=self.original.target or len(systems)-1==self.original.expected_hops:raise Rejected('existing_route_not_exact_stale_same_destination')
            self.phase='clear_pending'
            return self._issue('cancel_route_once',now)
        except (Rejected,ValueError,TypeError,AttributeError) as exc:self._fail(exc);return None
    def confirm_clear(self,token,v,p,batch,now,*,wall_time):
        if self.phase!='clear_pending':return False
        if token!=self.pending:return self._fail('clear_token_mismatch')
        if not self._context(v,p,now,wall_time,'plot_route'):return False
        try:
            clear=self._batch(batch,allow_clear=True)
            if clear is None or clear.time<token.issued_wall:raise Rejected('fresh_NavRouteClear_event_missing')
            self.clear_event=clear.identity;self.clear_time=clear.time;self.pending=None;self.phase='plot_ready'
            return True
        except (Rejected,ValueError,TypeError,AttributeError) as exc:return self._fail(exc)
    def authorize_plot(self,v,p,batch,now,*,wall_time):
        if self.phase!='plot_ready' or not self._context(v,p,now,wall_time,'plot_route'):return None
        try:
            self._batch(batch)
            self.replot_gate=MapRouteGate(v,self.original.origin,self.original.target,self.cursor,now,wall_time,
                                        expected_hops=self.original.expected_hops,max_wait=min(30,self.deadline-now),
                                        require_fast=self.original.require_fast)
            if self.original.expected_hops==1 and self.retained_target is not None and System.from_event(self.retained_target.data,'Name')==self.original.target:
                self.replot_gate._retained_direct_target=self.retained_target
            self.phase='plot_pending'
            return self._issue('plot_route_once',now)
        except (Rejected,ValueError,TypeError,AttributeError) as exc:self._fail(exc);return None
    def observe_plot(self,token,v,batch,route_json,ui,now,*,wall_time,allow_closed=False):
        if self.phase!='plot_pending':return None
        if token!=self.pending:
            self._fail('plot_token_mismatch');return None
        if now>=self.deadline:
            self._fail('replot_deadline');return None
        out=self.replot_gate.observe(v,batch,route_json,ui,now,wall_time=wall_time,allow_closed=allow_closed)
        if out.phase==Phase.BLOCKED:self._fail(out.reason)
        elif out.phase==Phase.READY:
            self.cursor=out.cursor;self.pending=None;self.phase='complete'
        return out
