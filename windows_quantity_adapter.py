"""Isolated Windows read-only adapters for quantity_reviewer.

No execution CLI and no automatic capture. A future caller must provide an
authoritative complete durable checkpoint universe and exclusive review lease
from its own coordinator; the existing per-order TradeStore is not a registry.
All actual Windows calls are explicitly injected/default-callable, never invoked
at import time. This module has no game inputs, writes or permit generation.
"""
from __future__ import annotations
from dataclasses import dataclass,replace
import hashlib,math,time,uuid
from pathlib import Path
import cv2,numpy as np
from game_hud_diagnostic import Window,validate_window,live_frame,windows_reader
from live_hud_profile import resolve_profile
from type9_service_review_cli import Scope,dock_context,journal_unchanged,UNSAFE_FLAGS,UNSAFE_FLAGS2,DOCKED,MAIN
from jump_runtime_adapter import _stable_json
from trade_snapshot_adapter import timestamp,quote_from_market,state_from_snapshots
from trade_task_runtime import SnapshotReader,TradeStore,ScreenshotFixture,ForegroundProof
from trade_task_orchestrator import Phase,validate_order
from quantity_reviewer import Capture,BoundEvidence,Result,review

MAX_LEDGER_FILES=256
MAX_LEDGER_BYTES=1_000_000
CLOCK_READ_LIMIT=.05
CLOCK_DRIFT_LIMIT=.05
SHAPE=(1600,2560)

class AdapterBlocked(RuntimeError):pass

def require(c,reason):
    if not c:raise AdapterBlocked(reason)

@dataclass(frozen=True)
class LedgerUniverse:
    """Independent coordinator attestation, NOT constructible from guessed paths.

    The authority reader must be owned by the sole route coordinator and know
    that all active/uncertain trade checkpoints are in this exact dedicated
    directory. It must attest a current exclusive read-only review lease.
    This adapter independently validates every file, matching the complete
    inventory; it cannot establish global completeness from a directory alone.
    """
    generation:str
    lease_id:str
    directory:Path
    checkpoints:tuple[str,...]
    complete:bool
    exclusive_review:bool

def ledger_identity(path):
    require(not path.is_symlink() and path.is_file(),'ledger_file_missing_or_untrusted')
    a=path.stat()
    require(1<=a.st_size<=MAX_LEDGER_BYTES,'ledger_file_oversized_or_empty')
    with path.open('rb') as f:raw=f.read(MAX_LEDGER_BYTES+1)
    b=path.stat()
    ident=lambda s:(s.st_ino,s.st_size,s.st_mtime_ns)
    require(ident(a)==ident(b) and len(raw)==a.st_size,'ledger_changed_while_reading')
    return ident(a),hashlib.sha256(raw).digest()

class PendingGuard:
    """Read-only verification; never acquire TradeStore lease/write/delete."""
    def __init__(self,directory,authority_reader):
        self.original_directory=Path(directory).absolute()
        self.directory=self.original_directory.resolve()
        self.authority_reader=authority_reader

    def _authority(self):
        require(callable(self.authority_reader),'authoritative_trade_registry_unavailable')
        s=self.authority_reader()
        require(type(s) is LedgerUniverse and s.complete is True and s.exclusive_review is True
                and type(s.generation) is str and bool(s.generation)
                and type(s.lease_id) is str and bool(s.lease_id)
                and isinstance(s.directory,Path) and s.directory.resolve()==self.directory,
                'authoritative_complete_registry_or_exclusive_lease_missing')
        names=s.checkpoints
        require(type(names) is tuple and len(names)<=MAX_LEDGER_FILES and len(set(names))==len(names)
                and all(type(n) is str and len(n)<=128 and Path(n).name==n and n.endswith('.json') for n in names),
                'invalid_registry_checkpoint_inventory')
        return s
    def snapshot(self):
        proof=self._authority()
        require(self.directory.is_dir() and not self.original_directory.is_symlink() and self.original_directory.resolve()==self.directory,'dedicated_trade_registry_missing_or_untrusted')
        def inventory():
            entries=[]
            for p in self.directory.iterdir():
                require(len(entries)<MAX_LEDGER_FILES and not p.is_symlink() and p.is_file(),'unknown_registry_entry')
                entries.append(p.name)
            return tuple(sorted(entries))
        expected=tuple(sorted(proof.checkpoints))
        require(inventory()==expected,'registry_unknown_missing_or_busy_checkpoint')
        identities=[]
        for name in expected:
            path=self.directory/name
            # Existing TradeStore uses a per-checkpoint .lock; never remove one.
            require(not path.with_name(path.name+'.lock').exists(),'trade_checkpoint_busy')
            first=ledger_identity(path)
            loaded=TradeStore(path).load()
            # BLOCKED may be uncertain after issue; only fully reconciled committed
            # checkpoint is clear. No PREPARED/ISSUED/WAITING/BLOCKED accepted.
            require(loaded.task.phase==Phase.COMMITTED,'outstanding_or_uncertain_trade_checkpoint')
            require(ledger_identity(path)==first and not path.with_name(path.name+'.lock').exists(),
                    'trade_checkpoint_changed_or_busy')
            identities.append((name,first))
        require(inventory()==expected and self._authority()==proof,'trade_registry_changed')
        require(all(ledger_identity(self.directory/n)==i for n,i in identities),'trade_registry_changed')
        return proof,tuple(identities)

@dataclass(frozen=True)
class ClockSample:
    mono_lo:float
    wall:float
    mono_hi:float

def clocks(wall,mono):
    a=mono();w=wall();b=mono()
    require(all(type(x) in (float,int) and math.isfinite(x) for x in (a,w,b))
            and 0<=b-a<=CLOCK_READ_LIMIT,'clock_sampling_unverified')
    return ClockSample(a,w,b)

def consistent_clock(a,b):
    # Wall elapsed must lie within bracketed monotonic elapsed + small observed
    # sampling tolerance. No wall timestamp ever synthesized from OCR completion.
    require(b.mono_lo>=a.mono_hi and b.wall>=a.wall and
            b.mono_lo-a.mono_hi-CLOCK_DRIFT_LIMIT<=b.wall-a.wall<=b.mono_hi-a.mono_lo+CLOCK_DRIFT_LIMIT,
            'wall_monotonic_discontinuity')

def initialize_verified_standalone_dpi(user32=None):
    """Set and *verify* PMv2 before first client coordinate read.

    Call only in the explicitly dedicated standalone Windows review process,
    not in an already running EDAPGui thread. Existing service helper sets the
    context best-effort; this stricter adapter refuses if exact context cannot
    be read back. Injection exists only for synthetic API tests.
    """
    try:
        import ctypes
        if user32 is None:user32=ctypes.windll.user32
        get=user32.GetThreadDpiAwarenessContext
        equal=user32.AreDpiAwarenessContextsEqual
        set_process=user32.SetProcessDpiAwarenessContext
        get.argtypes=[];get.restype=ctypes.c_void_p
        equal.argtypes=[ctypes.c_void_p,ctypes.c_void_p];equal.restype=ctypes.c_int
        set_process.argtypes=[ctypes.c_void_p];set_process.restype=ctypes.c_int
        desired=ctypes.c_void_p(-4) # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        if not equal(get(),desired):
            set_process(desired)
        # SetProcess may legitimately refuse after process setup only if
        # exact PMv2 is already active. Never trust a best-effort return code.
        return bool(equal(get(),desired))
    except (AttributeError,OSError,TypeError,ValueError):
        return False

class WindowsQuantityAdapter:
    def __init__(self,*,order,scope,directory,graphics,pending_guard,window_reader=windows_reader,
                 frame_reader=live_frame,profile_resolver=resolve_profile,dock_reader=dock_context,
                 journal_guard=journal_unchanged,snapshot_reader=None,stable_reader=_stable_json,
                 wall=time.time,mono=time.monotonic,dpi_initializer=None):
        self.order=order;self.scope=scope
        self.directory=Path(directory);self.graphics=Path(graphics)
        self.pending_guard=pending_guard;self.window_reader=window_reader;self.frame_reader=frame_reader
        self.profile_resolver=profile_resolver;self.dock_reader=dock_reader;self.journal_guard=journal_guard
        self.snapshot_reader=snapshot_reader or SnapshotReader(self.directory,max_session_records=5000)
        self.stable_reader=stable_reader;self.wall=wall;self.mono=mono
        self.dpi_initializer=dpi_initializer if dpi_initializer is not None else (
            initialize_verified_standalone_dpi if window_reader is windows_reader or frame_reader is live_frame else None)
        self.ready=False;self.issued={};self.attested=set();self.last_capture_wall=None
    def _window(self,expected=None):
        w=self.window_reader()
        require(type(w) is Window,'window_attestor_return_invalid')
        box=validate_window(w)
        require((box['height'],box['width'])==SHAPE and (expected is None or w==expected),'window_profile_or_foreground_changed')
        return w
    def _clock(self):
        s=clocks(self.wall,self.mono)
        consistent_clock(self.last_clock,s);self.last_clock=s
        return s
    def _profile(self):
        require(self.profile_resolver(self.directory,self.graphics,SHAPE)==self.scope.profile_id,
                'exact_live_profile_changed')
    def _pending(self):
        require(self.pending_guard.snapshot()==self.pending,'authoritative_pending_registry_changed')
    def _journal(self):
        self.journal_guard(self.directory,self.dock)
    def _identity(self,e):
        require(e.context.sequence==e.cursor.sequence and e.cursor==self.dock.cursor
                and e.context.ship_id==self.dock.ship_id and e.context.capacity==784
                and e.context.docked is True and e.context.market==self.scope.market
                and e.dock_record.time==self.dock.dock_stamp,
                'independent_dock_ship_journal_binding_mismatch')
        expected=(self.scope.market,self.scope.station,self.scope.system)
        for obj in (e.dock_record.data,e.market_record.data,e.market_json):
            require((obj.get('MarketID'),obj.get('StationName'),obj.get('StarSystem'))==expected,
                    'market_station_system_identity_changed')
        require(e.dock_record.data.get('SystemAddress')==self.scope.address and
                e.market_record.data.get('SystemAddress',self.scope.address)==self.scope.address,
                'system_address_changed')
    def _fresh_evidence(self):
        self._journal()
        # Existing complete-line SnapshotReader establishes journal context;
        # additionally read each current file through the stable-file adapter.
        e=self.snapshot_reader.evidence(None);self._identity(e)
        files=('Market.json','Cargo.json','Status.json')
        first=tuple(self.stable_reader(self.directory/name) for name in files)
        self._journal()
        second=tuple(self.stable_reader(self.directory/name) for name in files)
        require(first==second,'market_status_or_cargo_changed_during_evidence')
        self._journal()
        market,cargo,status=(p[0] for p in second)
        require(market==e.market_json and cargo==e.cargo_json,'market_or_cargo_changed_during_journal_read')
        # Status may have a newer authentic timestamp than first read; never
        # substitute a timestamp or old snapshot; final stable live data used.
        e=replace(e,market_json=market,cargo_json=cargo,status_json=status)
        self._identity(e)
        flags=status.get('Flags');f2=status.get('Flags2')
        require(type(flags) is int and type(f2) is int and flags&DOCKED and flags&MAIN
                and not flags&UNSAFE_FLAGS and not f2&UNSAFE_FLAGS2
                and type(status.get('GuiFocus')) is int and status['GuiFocus']==5,
                'current_market_gui_or_safe_docked_ship_not_verified')
        now=self._clock().wall
        # Stable file mtime is independent of JSON event time. No future writes or
        # market/status files predating the confirmed visit. Cargo may predate
        # the dock when inventory was unchanged; existing count proof remains.
        require(all(type(p[1]) in (int,float) and math.isfinite(p[1]) and p[1]<=now for p in second)
                and second[0][1]>=e.market_record.time and second[2][1]>=self.dock.dock_stamp,
                'snapshot_mtime_predates_visit_or_future')
        # Early fresh quote and exact Status/Cargo parser check before review.
        # The reviewer independently repeats full pricing/amount/reserve checks.
        quote_from_market(market,e.context,self.order.commodity,now,self.max_age)
        state_from_snapshots(status,cargo,e.context,now,self.max_age)
        return e
    def prepare(self,max_age=15):
        """One heavy read-only preflight BEFORE review capture starts."""
        require(not self.ready and not self.issued,'adapter_single_review_only')
        validate_order(self.order)
        require(type(self.pending_guard) is PendingGuard,'independent_durable_registry_guard_required')
        require(type(self.scope) is Scope and
                (self.order.market,self.order.station,self.order.system)==(self.scope.market,self.scope.station,self.scope.system)
                and self.order.side=='buy' and self.order.commodity=='gold',
                'explicit_calibration_scope_order_mismatch')
        require(type(max_age) is int and 1<=max_age<=60,'invalid_market_freshness_policy')
        self.max_age=max_age
        self.last_clock=clocks(self.wall,self.mono)
        self.pending=self.pending_guard.snapshot()
        require(callable(self.dpi_initializer) and self.dpi_initializer() is True,'standalone_per_monitor_v2_dpi_unverified')
        self.window=self._window()
        self.dock=self.dock_reader(self.directory,self.scope,self._clock().wall)
        self._profile()
        self._fresh_evidence()
        self._pending();self._journal();self._window(self.window)
        self.ready=True
    def capture(self):
        """Return independent capture. Timestamp is wall lower bound measured BEFORE grab."""
        require(self.ready and len(self.issued)<2,'unprepared_or_duplicate_capture')
        self._pending();self._journal();self._profile()
        before=self._window(self.window)
        start=self._clock()
        frame,stamp,w=self.frame_reader() # real live_frame or injected synthetic only
        end=self._clock()
        require(type(stamp) in (int,float) and math.isfinite(stamp)
                and start.mono_hi<=stamp<=end.mono_lo,'capture_monotonic_not_inside_fresh_bracket')
        require(w==before and self._window(before)==before,'game_client_changed_during_capture')
        require(isinstance(frame,np.ndarray) and frame.dtype==np.uint8 and frame.shape[:2]==SHAPE
                and frame.ndim==3 and frame.shape[2] in (3,4) and frame.size>0
                and int(frame.max())-int(frame.min())>=2,'invalid_native_client_capture')
        bgr=cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR) if frame.shape[2]==4 else frame
        ok,encoded=cv2.imencode('.png',bgr)
        require(ok and encoded.nbytes<=20*1024*1024,'cannot_encode_bounded_native_capture')
        # Conservative observed wall lower bound: frame was actually acquired
        # after this time. Never attach a completion time to an old screenshot.
        captured_at=start.wall
        require(self.last_capture_wall is None or captured_at>self.last_capture_wall,'capture_wall_time_not_advanced')
        self.last_capture_wall=captured_at
        self._journal();self._pending();self._window(before);self._clock()
        record=Capture(uuid.uuid4().hex,self.scope.profile_id,
                       ScreenshotFixture(encoded.tobytes(),captured_at,w.hwnd,2560,1600))
        self.issued[record.capture_id]=record
        return record
    def attest(self,record):
        """Fresh independent current context; no previous evidence reuse."""
        require(self.ready and self.issued.get(record.capture_id) is record
                and record.capture_id not in self.attested,'unknown_or_reused_capture_attestation')
        before=self._window(self.window)
        self._pending();self._journal();self._profile()
        # Conservatively timestamp beginning of independent evidence collection.
        # Reviewer checks this age after *all* evidence and fresh OCR.
        begun=self._clock().wall
        evidence=self._fresh_evidence()
        self._pending();self._journal();self._profile()
        # Current foreground sample, with independent actual window read.
        fg_begun=self._clock().wall
        w=self._window(before)
        self._journal();self._pending()
        self._clock()
        self.attested.add(record.capture_id)
        return BoundEvidence(record.capture_id,self.scope.profile_id,
                             ForegroundProof(w.hwnd,w.process,True,fg_begun),
                             evidence,begun,True,'type9')
    def run(self,*,zero_cal,reader,station_reader,max_age=15):
        """Diagnostic-only review; no capture unless preflight succeeds."""
        try:
            self.prepare(max_age)
        except AdapterBlocked as exc:
            return Result(False,str(exc))
        except Exception:
            return Result(False,'independent_adapter_preflight_blocked')
        result=review(self.order,profile_id=self.scope.profile_id,zero_cal=zero_cal,reader=reader,
                      station_reader=station_reader,capture=self.capture,attest=self.attest,clock=lambda:self._clock().wall,max_age=max_age)
        return result if result.reviewed else Result(False,'independent_quantity_review_refused')
