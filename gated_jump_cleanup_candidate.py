"""Offline-only one-shot cooperative cancel/zero contract, Elite Dangerous game.
No game input, I/O, focus activation, scheduling, or process control.
"""
from dataclasses import dataclass,replace
from math import isfinite
from jump_validation_lab import Observation, System, UNSAFE, UNSAFE2
from trade_snapshot_adapter import Batch,Cursor,timestamp,Rejected
from EDAP_data import FlagsInMainShip,FlagsFsdJump,FlagsSupercruise,Flags2SupercruiseAssistActive,Flags2FsdScoActive

@dataclass(frozen=True)
class Scope:
    run_id:str
    origin:object
    target:object
    route:tuple
    ship_id:int
    hwnd:int
    pid:int
    baseline:Cursor
    supercruise:bool

@dataclass(frozen=True)
class Owner:
    run_id:str
    hwnd:int
    pid:int
    cooperative_cancel:bool
    manual_takeover:bool
    own_exclusive_control:bool
    other_assists:bool
    foreground:bool

@dataclass(frozen=True)
class Fresh:
    observation:Observation
    ship_id:int
    hwnd:int
    pid:int
    status_event_age:float
    status_mtime_age:float
    captured_mono:float
    batch:Batch
    tail_unchanged:bool
    independently_validated:bool

def finite(v):return type(v) in (float,int) and isfinite(v)
def fresh(v,limit):return finite(v) and 0<=v<=limit

class OneShotZero:
    """Only explicit cooperative cancel from same independently verified owner.

    Manual stop, uncertain context or a stale read never authorizes input.
    Scope ownership must be revocable separately from normal assist active.
    Caller must supply fresh raw journal/Status/window proof from local owner.
    """
    def __init__(self,scope,owner,read_fresh,send_zero,clock):
        if (type(scope) is not Scope or type(scope.run_id) is not str or not scope.run_id
            or not all(type(v) is int and v>0 for v in (scope.ship_id,scope.hwnd,scope.pid))
            or not isinstance(scope.baseline,Cursor) or type(scope.route) is not tuple
            or len(scope.route)<2 or scope.route[:2]!=(scope.origin,scope.target)
            or not all(isinstance(v,System) for v in scope.route) or type(scope.supercruise) is not bool):
            raise ValueError("invalid cleanup scope")
        self.scope=scope;self.owner=owner;self.read_fresh=read_fresh;self.send_zero=send_zero;self.clock=clock
        self.consumed=False;self.outcome="unused"
    def _owner_ok(self,o):
        s=self.scope
        return isinstance(o,Owner) and (o.run_id,o.hwnd,o.pid)==(s.run_id,s.hwnd,s.pid) and o.cooperative_cancel is True and o.manual_takeover is False and o.own_exclusive_control is True and o.other_assists is False and o.foreground is True
    def _journal_ok(self,b):
        if not isinstance(b,Batch) or b.capped or b.pending_line:return False
        c=self.scope.baseline;seq=c.sequence;offset=c.offset
        # No jump start, arrival, route change, ship change, or unknown event
        # after the original arm. Keep this recovery case strictly pre-transit.
        for r in b.records:
            seq+=1
            if r.file!=c.file or r.sequence!=seq or r.offset<offset or r.data.get("event") not in {"Music","ReceiveText","Scanned","Scan","FSSSignalDiscovered"}:return False
            offset=r.offset+1
        return (b.cursor.file==c.file and b.cursor.sequence==seq and b.cursor.offset>=offset
                and (bool(b.records) or b.cursor==c))
    def _valid(self,f,now):
        s=self.scope
        if not isinstance(f,Fresh) or f.independently_validated is not True or f.tail_unchanged is not True:
            return False
        if (f.ship_id,f.hwnd,f.pid)!=(s.ship_id,s.hwnd,s.pid):return False
        if not fresh(now-f.captured_mono,.25) or not fresh(f.status_event_age,2.) or not fresh(f.status_mtime_age,.5):return False
        o=f.observation
        return (isinstance(o,Observation) and o.current==s.origin and o.target==s.target and tuple(o.route)==s.route
                and o.foreground is True and type(o.gui_focus) is int and o.gui_focus==0 and fresh(o.age,.5)
                and type(o.flags) is int and type(o.flags2) is int and min(o.flags,o.flags2)>=0
                and bool(o.flags&FlagsInMainShip) and bool(o.flags&FlagsSupercruise)==s.supercruise
                and not o.flags&(UNSAFE|FlagsFsdJump)
                and not o.flags2&(UNSAFE2|Flags2SupercruiseAssistActive|Flags2FsdScoActive)
                and self._journal_ok(f.batch))
    def __call__(self):
        if self.consumed:return False
        self.consumed=True  # no retry even when observation or input raises
        self.outcome="denied"
        try:
            a=self.owner()
            if not self._owner_ok(a):return False
            f=self.read_fresh()
            if not self._valid(f,self.clock()):return False
            b=self.owner()
            if not self._owner_ok(b) or b!=a or not self._valid(f,self.clock()):return False
            # The actual sink must independently enforce immediate same
            # foreground/window and same still-owned token before key-down.
            # No generic raw input sender may be substituted.
            self.outcome="delivery_uncertain"
            if self.send_zero(b) is not True:return False
            self.outcome="zero_requested"
            return True
        except Exception:
            return False

def bind_cleanup(candidate,*,run_id,origin,target,route,ship_id,hwnd,pid,baseline,supercruise):
    """Match a prospective local-owner capability to this exact arm. No input."""
    if type(candidate) is not OneShotZero or candidate.consumed:return None
    expected=Scope(run_id,origin,target,tuple(route),ship_id,hwnd,pid,baseline,supercruise)
    if candidate.scope!=expected:return None
    return candidate

def collect_fresh(scope,directory,*,window_reader,adapter_factory,stable_read,read_events,wall,mono):
    """Injected read-only provider, not a local ownership or send authority.

    Real future owner may supply game's existing windows_reader,
    JumpEvidenceAdapter, _stable_json and read_events. Require exact raw route
    (not silently normalized prefix), exact stable Status and original cursor.
    """
    from pathlib import Path
    from game_hud_diagnostic import validate_window
    def require(ok,message):
        if not ok:raise Rejected(message)
    w=window_reader();validate_window(w)
    require((w.hwnd,w.pid)==(scope.hwnd,scope.pid),"original game window changed")
    a=adapter_factory(directory);a.initialize()
    started=mono()
    e=a.poll(foreground=True)
    status=stable_read(Path(directory)/"Status.json")
    batch=read_events(directory,scope.baseline,max_records=100)
    tail=read_events(directory,batch.cursor,max_records=1)
    require(not batch.capped and not batch.pending_line and not tail.capped and not tail.pending_line
            and not tail.records and tail.cursor==batch.cursor==e.cursor,
            "original journal or fresh snapshot tail changed")
    require(stable_read(Path(directory)/"Status.json")==status,"Status generation changed")
    w2=window_reader();validate_window(w2)
    require(w2==w,"game window changed during evidence collection")
    raw,mtime=status;wall_now=wall();end=mono();o=e.observation
    require(raw.get("event")=="Status" and raw.get("Flags")==o.flags and raw.get("Flags2")==o.flags2
            and raw.get("GuiFocus")==o.gui_focus,"raw Status mismatch")
    d=raw.get("Destination")
    require(isinstance(d,dict) and d.get("Body")==0 and d.get("System")==scope.target.address
            and d.get("Name")==scope.target.name and o.target==scope.target and o.current==scope.origin
            and tuple(o.route)==scope.route and e.loadout.ship_id==scope.ship_id and e.status_matches_journal_target is True and e.status_after_location is True,
            "exact game ship/current/target/raw route evidence changed")
    stamp=timestamp(raw.get("timestamp"))
    require(fresh(wall_now-stamp,2.) and fresh(wall_now-mtime,.5) and fresh(end-started,.25),
            "fresh independent Status evidence unavailable")
    return Fresh(replace(o,age=max(o.age,end-started)),e.loadout.ship_id,w.hwnd,w.pid,
                 wall_now-stamp,wall_now-mtime,started,batch,True,True)
