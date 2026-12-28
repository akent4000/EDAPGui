"""Standalone guarded Elite Dangerous station-menu preview / selection CLI.
Default is read-only foreground-game capture with NO screenshot persistence.
Explicit --execute supports only verified local station lock/menu actions.
SCA arming is deliberately unavailable: current fixtures do not prove the
arm/unarm/disabled control semantics. No flight/propulsion/route actions.
Do not execute without supervised gameplay validation of the current UI.
"""
from dataclasses import dataclass,asdict
import argparse,hashlib,json,math,os,re,sys,time,uuid,xml.etree.ElementTree as ET
from pathlib import Path
from game_hud_diagnostic import live_frame,windows_reader,validate_window,CaptureError
from jump_runtime_adapter import _latest_session_cursor,_stable_json
from trade_snapshot_adapter import read_events,timestamp,Rejected
from jump_validation_lab import System,PRE_BLOCK,UNSAFE2
from EDAP_data import FlagsInMainShip,FlagsSupercruise,Flags2FsdHyperdriveCharging,Flags2FsdScoActive,Flags2SupercruiseAssistActive
from station_align_evidence import verify_local_station_target,StationProof
from station_task_orchestrator import StationSignal
from docking_evidence_adapter import Cursor
from station_menu_driver import MenuTarget,MenuFrame,StationMenuDriver,run_menu_driver
from nav_fixture_recognition import inspect as inspect_nav,standalone_ocr,Text,exact,LABELS
from contacts_fixture_recognition import contacts as inspect_contacts

ROOT=Path(__file__).resolve().parent
JOURNALS=Path.home()/'Saved Games'/'Frontier Developments'/'Elite Dangerous'
BINDINGS=Path.home()/'AppData'/'Local'/'Frontier Developments'/'Elite Dangerous'/'Options'/'Bindings'
CHECKPOINT_ROOT=ROOT/'runs'/'station-menu'
# Do not expose a generic key or a native-SCA final action.
MENU_BINDINGS={'open_navigation_panel':'FocusLeftPanel','previous_tab':'CyclePreviousPanel','scroll_up':'UI_Up','scroll_down':'UI_Down','open_station_dialog':'UI_Select','highlight_lock':'UI_Left','highlight_sca':'UI_Right','confirm_lock_once':'UI_Select','close_navigation_panel':'UI_Back'}
MAX_BIND_BYTES=256*1024

@dataclass(frozen=True)
class CurrentStation:
    system:System
    session_time:int
    location_time:int
    signal:StationSignal
    body_id:int|None


def current_station_from_records(records,station,expected_address=None):
    """Current-visit FSS station signal, including same-second pre-arrival FSS."""
    session=None;current=None;location=None;signals=[];pending=[]
    for r in records:
        d=r.data;event=d.get('event')
        if event=='LoadGame':session=r.time;current=None;location=None;signals=[];pending=[]
        elif event in ('Shutdown','Died','Resurrect'):
            session=None;current=None;location=None;signals=[];pending=[]
        elif event in ('Location','FSDJump','CarrierJump'):
            if session is None:continue
            if d.get('Taxi') or d.get('Multicrew') or d.get('OnFoot'):
                current=None;location=None;signals=[];pending=[];continue
            try:current=System.from_event(d)
            except ValueError as exc:raise Rejected('invalid current journal system') from exc
            location=r.time;signals=[x for x in pending if x.time==r.time and x.data.get('SystemAddress')==current.address];pending=[]
        elif event=='FSSSignalDiscovered' and session is not None and d.get('IsStation') is True and d.get('SignalName')==station and isinstance(d.get('SignalType'),str) and (d['SignalType'].startswith('Station') or d['SignalType']=='Outpost'):
            if current is not None and d.get('SystemAddress')==current.address and r.time>=location:signals.append(r)
            else:pending=[x for x in pending if x.time==r.time];pending.append(r)
    if session is None or current is None or location is None or not signals:raise Rejected('target lacks exact current-visit journal station signal')
    if expected_address is not None and current.address!=expected_address:raise Rejected('wrong current system address')
    if len({r.data['SignalType'] for r in signals})!=1:raise Rejected('ambiguous station signal type')
    bodies={r.data.get('BodyID') for r in signals if 'BodyID' in r.data}
    if len(bodies)>1 or any(type(b) is not int or b<=0 for b in bodies):raise Rejected('ambiguous station BodyID')
    last=signals[-1];signal=StationSignal(current,station,last.identity,last.time,location,last.data['SignalType'],True)
    return CurrentStation(current,session,location,signal,next(iter(bodies)) if bodies else None)


def safe_raw_status(directory,current,body=None):
    raw,mtime=_stable_json(Path(directory)/'Status.json');wall=time.time()
    if raw.get('event')!='Status':raise Rejected('invalid Status event')
    stamp=timestamp(raw.get('timestamp'))
    if stamp>wall+1 or mtime>wall+1 or stamp<current.session_time or stamp<current.location_time:raise Rejected('Status timestamp/session disagreement')
    f=raw.get('Flags');f2=raw.get('Flags2');focus=raw.get('GuiFocus')
    if type(f) is not int or type(f2) is not int or min(f,f2)<0 or type(focus) is not int or focus not in (0,2) or not f&FlagsInMainShip or not f&FlagsSupercruise or f&PRE_BLOCK or f2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive):raise Rejected('not safe non-docked supercruise/menu state')
    d=raw.get('Destination') or {}
    if not isinstance(d,dict):raise Rejected('invalid Status Destination')
    status={'Flags':f,'Flags2':f2,'GuiFocus':focus,'Destination_System':d.get('System'),'Destination_Body':d.get('Body'),'Destination_Name':d.get('Name')}
    if f2&Flags2SupercruiseAssistActive and (d.get('System')!=current.system.address or d.get('Name')!=current.signal.station or type(d.get('Body')) is not int or d['Body']<=0 or (body is not None and d['Body']!=body)):
        raise Rejected('native SCA controls other target')
    return status,d


class LiveMenuSource:
    """Fresh game-only capture/OCR + contiguous local journal evidence."""
    def __init__(self,directory,station,*,expected_address=None,expected_body=None,capture=live_frame,window_reader=windows_reader,ocr_factory=standalone_ocr,nav_reader=inspect_nav,contacts_reader=inspect_contacts,clock=time.monotonic):
        self.directory=Path(directory);self.station=station;self.address=expected_address;self.body=expected_body
        self.capture=capture;self.window_reader=window_reader;self.ocr_factory=ocr_factory;self.nav_reader=nav_reader;self.contacts_reader=contacts_reader;self.clock=clock
        self.cursor=None;self.records=[];self.ocr=None;self.target=None;self.last_frame=None;self.last_window=None;self.current=None
    def _journal(self):
        initial=self.cursor is None
        cursor=_latest_session_cursor(self.directory) if initial else self.cursor
        batch=read_events(self.directory,cursor,max_records=10000 if initial else 1000)
        if batch.capped or batch.pending_line:raise Rejected('incomplete/capped station journal')
        records=list(batch.records) if initial else self.records+list(batch.records)
        if len(records)>12000:raise Rejected('station journal evidence exceeded bound')
        c=current_station_from_records(records,self.station,self.address)
        if c.signal.event_time>time.time()+1:raise Rejected('station signal timestamp is in future')
        if self.body is not None and c.body_id is not None and self.body!=c.body_id:raise Rejected('journal station BodyID mismatch')
        if self.target is None:self.target=MenuTarget(c.system,self.station,self.body if self.body is not None else c.body_id)
        elif c.system!=self.target.system:raise Rejected('current exact system changed')
        self.records=records;self.cursor=batch.cursor;self.current=c
        return () if initial else tuple((r.sequence,r.data) for r in batch.records)
    def observe(self):
        import cv2
        w0=self.window_reader();validate_window(w0)
        delta=self._journal();status,dest=safe_raw_status(self.directory,self.current,self.target.body)
        # Load the standalone OCR before starting the capture freshness budget.
        if status['GuiFocus']==2 and self.ocr is None:
            self.ocr=self.ocr_factory()
            w0=self.window_reader();validate_window(w0)
            status,dest=safe_raw_status(self.directory,self.current,self.target.body)
        raw,t,w=self.capture();validate_window(w)
        if w!=w0:raise CaptureError('game window changed before capture')
        if raw.shape!=(1600,2560,4):raise CaptureError('unvalidated HUD layout/resolution or pixel format')
        nav=None;contact=None
        # No OCR or extrapolation on cockpit. Unknown intermediate tabs remain unknown.
        if status['GuiFocus']==2:
            if self.ocr is None:raise Rejected('OCR not initialized for menu frame')
            bgr=cv2.cvtColor(raw,cv2.COLOR_BGRA2BGR)
            nav=self.nav_reader(bgr,self.ocr,self.station)
            if not isinstance(nav,dict) or nav.get('classification')=='unknown':contact=self.contacts_reader(bgr,self.ocr,self.station)
        proof=None
        if status['Destination_System']==self.current.system.address and status['Destination_Name']==self.station and type(status['Destination_Body']) is int and status['Destination_Body']>0:
            if status['GuiFocus']==0:
                proof=verify_local_station_target(self.directory,dest,foreground=True)
            else:
                # station_align_evidence's worker proof intentionally requires
                # cockpit. In menu, use the same validated current-visit journal
                # signal plus the exact fresh raw destination tuple instead.
                sig=self.current.signal;body=status['Destination_Body']
                if self.current.body_id is not None and body!=self.current.body_id:raise Rejected('journal station BodyID mismatch')
                proof=StationProof(self.current.system,body,sig.station,sig.signal_type,sig.event_identity,sig.event_time,self.current.session_time,self.current.location_time)
            if self.target.body is not None and proof.body!=self.target.body:raise Rejected('selected station BodyID mismatch')
        after,_=safe_raw_status(self.directory,self.current,self.target.body);w1=self.window_reader();validate_window(w1)
        if w1!=w or after!=status:raise Rejected('game menu/Status changed while reading HUD')
        extra=self._journal()
        if extra:raise Rejected('journal changed during menu capture')
        if self.clock()-t>1.5:raise Rejected('menu capture/OCR evidence expired')
        # Only the calibrated bright selected LOCK tile+exact header+label is
        # considered actionable; SCA enable/disable state is not in fixtures.
        enabled=verified_lock(nav,self.station)
        frame=MenuFrame(t,status,self.current.system,w.hwnd,w.hwnd,Cursor(self.cursor.file,self.cursor.sequence),True,delta,nav,contact,None,self.current.signal,proof,None,enabled)
        self.last_frame=frame;self.last_window=w;return frame


def _text(value):
    if not isinstance(value,dict):return Text('',0)
    text=value.get('text');conf=value.get('confidence')
    if not isinstance(text,str) or type(conf) not in (int,float) or not math.isfinite(conf) or not 0<=conf<=1:return Text('',0)
    return Text(text,float(conf))


def verified_lock(nav,station):
    if not isinstance(nav,dict) or nav.get('classification')!='station_dialog' or nav.get('target')!=station or nav.get('exact_target') is not True or nav.get('action')!='lock':return False
    e=nav.get('evidence',{});r=e.get('highlight_ratios',{})
    try:bright=float(r['lock'])>.80 and float(r['nav'])<.20 and float(r['sca'])<.20
    except (ValueError,TypeError,KeyError):return False
    return bright and exact(_text(e.get('dialog_station')),station) and exact(_text(e.get('dialog_action')),LABELS['lock'])


def _menu_signature(frame):
    """Compare only verified current menu semantics, not moving background pixels."""
    n=frame.nav or {};e=n.get('evidence',{});c=frame.contacts or {};ce=c.get('evidence',{})
    def label(v):
        t=_text(v);return t.text if t.confidence>=.75 and t.text else None
    if frame.status['GuiFocus']==0:return ('cockpit',)
    if n.get('classification') in ('navigation_row','selected_target_hud') and label(e.get('row')):
        return ('nav',label(e.get('row')),n.get('exact_target'),frame.status['Destination_Name'])
    if n.get('classification')=='station_dialog' and n.get('exact_target') is True and label(e.get('dialog_station')) and label(e.get('dialog_action')):
        return ('dialog',label(e.get('dialog_station')),n.get('action'),label(e.get('dialog_action')),frame.action_enabled)
    if c.get('classification') in ('contacts','request_selected','request_unselected') and label(ce.get('tab')):
        return ('contacts',label(ce.get('tab')),c.get('classification'),label(ce.get('header')))
    return None


def validate_dispatch(token,old,fresh,now):
    """One current recapture must show the same exact action/context."""
    if token.action not in MENU_BINDINGS or token.cursor!=old.cursor or token.captured_at!=old.captured_at or token.target.system!=old.current or token.target.station!=old.station_signal.station:raise Rejected('unknown/stale menu token')
    if fresh.cursor!=old.cursor or fresh.journal_events or fresh.current!=old.current or fresh.game_hwnd!=old.game_hwnd or fresh.foreground_hwnd!=fresh.game_hwnd or fresh.status!=old.status:raise Rejected('menu context changed before dispatch')
    if not (0<=now-fresh.captured_at<=1.5):raise Rejected('fresh dispatch evidence expired')
    signature=_menu_signature(old)
    if signature is None or signature!=_menu_signature(fresh):raise Rejected('selected menu evidence changed before dispatch')
    if old.status['Flags2']&Flags2SupercruiseAssistActive:raise Rejected('native SCA active; no menu input')
    if token.action=='open_navigation_panel' and signature[0]!='cockpit':raise Rejected('panel token not in cockpit')
    if token.action in ('scroll_up','scroll_down','open_station_dialog','close_navigation_panel') and signature[0]!='nav':raise Rejected('navigation row not verified')
    if token.action=='open_station_dialog' and old.nav.get('exact_target') is not True:raise Rejected('open dialog row mismatch')
    if token.action in ('highlight_lock','highlight_sca') and signature[0]!='dialog':raise Rejected('station dialog not verified')
    if token.action=='previous_tab' and signature[0]!='contacts':raise Rejected('only calibrated Contacts tab transition is supported by live adapter')
    if token.final_select and (token.action!='confirm_lock_once' or not verified_lock(fresh.nav,token.target.station) or fresh.action_enabled is not True):raise Rejected('final lock action not verified; SCA select unavailable')
    return True

@dataclass(frozen=True)
class BindingSet:
    path:Path
    digest:str
    codes:dict


def load_binding_set(directory,scancodes):
    """Read exact active preset, no modification or fallback to newest file."""
    directory=Path(directory);start=directory/'StartPreset.4.start'
    if start.is_symlink() or start.stat().st_size>1024:raise Rejected('unsafe active preset file')
    names=[s.strip() for s in start.read_text(encoding='utf-8-sig').splitlines() if s.strip()]
    if len(names)!=4 or len(set(names))!=1 or not re.fullmatch(r'[A-Za-z0-9 _.-]+',names[0]) or names[0] in ('.','..'):raise Rejected('active game binding presets ambiguous')
    files=list(directory.glob(names[0]+'.*.binds'))
    if len(files)!=1 or files[0].is_symlink() or getattr(files[0].stat(),'st_file_attributes',0)&1024 or files[0].stat().st_size>MAX_BIND_BYTES:raise Rejected('active binding file ambiguous')
    path=files[0];raw=path.read_bytes()
    if len(raw)>MAX_BIND_BYTES:raise Rejected('binding file oversized')
    try:root=ET.fromstring(raw)
    except ET.ParseError as exc:raise Rejected('invalid binding XML') from exc
    if root.tag!='Root' or root.get('PresetName')!=names[0]:raise Rejected('binding preset identity mismatch')
    result={}
    for name in set(MENU_BINDINGS.values()):
        nodes=root.findall(name)
        if len(nodes)!=1:raise Rejected('menu binding missing or ambiguous: '+name)
        candidates=[]
        for side in ('Secondary','Primary'):
            key=nodes[0].find(side)
            if key is not None and key.get('Device')=='Keyboard' and not len(key) and key.get('Key') in scancodes:
                code=scancodes[key.get('Key')]
                if type(code) is int and 0<code<=255:candidates.append(code)
        if not candidates:raise Rejected('no plain calibrated menu binding: '+name)
        result[name]=candidates[0]
    if len(set(result.values()))!=len(result):raise Rejected('menu bindings overlap ambiguously')
    return BindingSet(path,hashlib.sha256(raw).hexdigest(),result)


class GuardedDispatch:
    """Only a verified token, one short menu binding press and key-up.
    Caller must provide actual exclusive idle supervision; no focus stealing.
    """
    def __init__(self,source,bindings,bindings_directory,scancodes,*,press,release,clock=time.monotonic,sleep=time.sleep):
        self.source=source;self.bindings=bindings;self.directory=bindings_directory;self.scancodes=scancodes;self.press=press;self.release=release;self.clock=clock;self.sleep=sleep;self.sent=set()
    def __call__(self,token):
        if token.id in self.sent:raise Rejected('duplicate menu token cannot dispatch')
        old=self.source.last_frame;window=self.source.last_window
        if old is None or window is None:raise Rejected('missing initial verified menu frame')
        fresh=self.source.observe()
        validate_dispatch(token,old,fresh,self.clock())
        if self.source.last_window!=window:raise Rejected('game window changed before menu action')
        current=load_binding_set(self.directory,self.scancodes)
        if current!=self.bindings:raise Rejected('active menu bindings changed')
        before=self.source.window_reader();validate_window(before)
        if before!=window:raise Rejected('foreground window changed before menu action')
        latest,_=safe_raw_status(self.source.directory,self.source.current,token.target.body)
        if latest!=fresh.status:raise Rejected('Status changed immediately before menu action')
        if self.clock()-fresh.captured_at>1.5:raise Rejected('menu proof expired immediately before action')
        code=self.bindings.codes[MENU_BINDINGS[token.action]]
        self.sent.add(token.id)  # never retry even if press/ack uncertain
        try:self.press(code);self.sleep(.06)
        finally:self.release(code)
        after=self.source.window_reader();validate_window(after)
        if after!=before:raise Rejected('game foreground changed during menu action')
        safe_raw_status(self.source.directory,self.source.current,token.target.body)
        return True


def _checkpoint_writer(path):
    def write(value):
        raw=json.dumps(value,ensure_ascii=True,allow_nan=False,indent=2).encode('utf-8')
        tmp=path.with_name('.'+path.name+'.'+uuid.uuid4().hex+'.tmp')
        try:
            with tmp.open('xb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
            os.replace(tmp,path)
        finally:
            try:tmp.unlink()
            except FileNotFoundError:pass
    return write


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--station',required=True);p.add_argument('--system-address',type=int);p.add_argument('--body-id',type=int);p.add_argument('--goal',choices=('select','arm_sca'),default='select');p.add_argument('--execute',action='store_true');p.add_argument('--confirm-idle',action='store_true',help='explicitly confirm no other game assist is running and supervise every menu step');a=p.parse_args(argv)
    if a.execute and not a.confirm_idle:p.error('--execute requires --confirm-idle')
    if a.system_address is not None and a.system_address<=0 or a.body_id is not None and a.body_id<=0:p.error('invalid exact system/body identity')
    mode='execute' if a.execute else 'preview'
    try:
        source=LiveMenuSource(JOURNALS,a.station,expected_address=a.system_address,expected_body=a.body_id);first=source.observe()
        driver=StationMenuDriver(source.target,a.goal,max_age=1.5)
        if not a.execute:
            decision=driver.step(first,time.monotonic());print(json.dumps({'mode':'preview','executed':False,'target':asdict(source.target),'status':first.status,'nav':first.nav,'contacts':first.contacts,'next':asdict(decision),'limitations':'SCA arming and uncalibrated tabs are not executable; no screenshot saved'},ensure_ascii=True));return 0
        if a.goal=='arm_sca':
            if first.status['Flags2']&Flags2SupercruiseAssistActive and first.station_proof is not None:
                print(json.dumps({'mode':mode,'result':'native_sca_already_active','executed':False}));return 0
            raise Rejected('SCA armed/shaded/disabled UI semantics are not yet independently verified; execute refused')
        # Actual input library is imported only after explicit execute and safe context.
        from directinput import SCANCODE,PressKey,ReleaseKey
        bindings=load_binding_set(BINDINGS,SCANCODE)
        if not CHECKPOINT_ROOT.resolve().is_relative_to(ROOT.resolve()):raise Rejected('checkpoint path escaped project')
        CHECKPOINT_ROOT.mkdir(parents=True,exist_ok=True)
        if CHECKPOINT_ROOT.is_symlink() or getattr(CHECKPOINT_ROOT.stat(),'st_file_attributes',0)&1024:raise Rejected('unsafe checkpoint directory')
        lock=CHECKPOINT_ROOT/'active.lock'
        with lock.open('x') as f:f.write(str(os.getpid()))
        try:
            path=CHECKPOINT_ROOT/('task-'+uuid.uuid4().hex+'.json');write=_checkpoint_writer(path)
            # First frame already captured: do not skip it or generate a hidden input.
            used=False
            def observe():
                nonlocal used
                if not used:used=True;return first
                return source.observe()
            dispatch=GuardedDispatch(source,bindings,BINDINGS,SCANCODE,press=PressKey,release=ReleaseKey)
            result=run_menu_driver(driver,observe=observe,dispatch=dispatch,monotonic=time.monotonic,sleep=time.sleep,checkpoint=write,authorize_final=lambda token,frame:token.action=='confirm_lock_once' and verified_lock(frame.nav,source.station))
            print(json.dumps({'mode':mode,'result':asdict(result),'checkpoint':str(path)},ensure_ascii=True));return 0 if result.status=='complete' else 1
        finally:lock.unlink(missing_ok=True)
    except (Rejected,CaptureError,OSError,ValueError,RuntimeError) as exc:
        print(json.dumps({'mode':mode,'error':str(exc),'no_retry':True},ensure_ascii=True));return 2

if __name__=='__main__':raise SystemExit(main())
