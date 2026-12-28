"""Cooperative dedicated-route fence (Elite Dangerous, staged/offline only).

Persistent marker denies legacy execution, never creates route authority.
Actual Registry owner is required even for an injected fake dedicated edge.
No OS input, game process, startup hook, live configuration or recovery.
"""
from contextlib import contextmanager
from dataclasses import dataclass,asdict
from pathlib import Path
import math,os,json,tempfile,threading,hashlib,time
from route_registry_candidate import Registry,Owner,TradeStore,stable_bytes,json_object,safe_stat,identity,require
from trade_task_runtime import SubmissionPermit
from trade_task_orchestrator import Phase
from trade_snapshot_adapter import Rejected

def dump(v):return json.dumps(v,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
def digest(v):return hashlib.sha256(v).hexdigest()

@dataclass(frozen=True)
class Scope:
    session_identity:str
    hwnd:int
    pid:int
    ship_id:int

@dataclass(frozen=True)
class Evidence:
    scope:Scope
    checked_mono:float
    foreground:bool
    session_verified:bool
    exact_game_state:bool
    manual_override:bool
    other_assists:bool
    override_monitor_healthy:bool

@dataclass(frozen=True)
class Quiescence:
    known_writers_stopped:bool
    all_workers_joined:bool
    held_keys_released:bool
    queues_reconciled:bool
    exclusive_coordinator:bool

def scope_ok(s):
    return type(s) is Scope and type(s.session_identity) is str and bool(s.session_identity) and all(type(v) is int and v>0 for v in (s.hwnd,s.pid,s.ship_id))

class Fence:
    """Explicit supplied private directory. No mkdir or mode initialization."""
    def __init__(self,root):
        self.root=Path(root).absolute()
        safe_stat(self.root,'dir')
        require(self.root.resolve()==self.root,'fence path alias')
        self.mode=self.root/'mode.json';self.lock=self.root/'mode.lock';self.revoked=self.root/'revoked';self.latch=self.root/'dedicated.latch'
    def read(self):
        try:
            v=json_object(stable_bytes(self.mode))
            require(type(v) is dict and type(v.get('version')) is int and v['version']==1,'invalid mode')
            if v.get('mode')=='legacy':require(v=={'version':1,'mode':'legacy'},'invalid legacy mode')
            else:
                require(v.get('mode')=='dedicated' and set(v)=={'version','mode','registry','owner','scope'},'invalid dedicated mode')
                require(type(v['registry']) is str and type(v['owner']) is dict and set(v['owner'])==set(Owner.__dataclass_fields__)
                        and type(v['scope']) is dict and set(v['scope'])==set(Scope.__dataclass_fields__)
                        and scope_ok(Scope(**v['scope'])),'invalid dedicated marker fields')
            return v
        except (OSError,ValueError,TypeError,KeyError) as exc:raise Rejected('mode unavailable or invalid; execution denied') from exc
    def status(self):
        try:v=self.read()
        except Rejected:return {'mode':'unknown','legacy_allowed':False,'dedicated_authorized':False}
        revoked=self.revoked.exists() or self.revoked.is_symlink()
        latched=self.latch.exists() or self.latch.is_symlink()
        if latched:
            try:valid_latch=v['mode']=='dedicated' and stable_bytes(self.latch)==dump(v)
            except (Rejected,OSError,ValueError):valid_latch=False
            if not valid_latch:return {'mode':'revoked' if revoked else 'unknown','legacy_allowed':False,'dedicated_authorized':False}
        if v['mode']=='dedicated' and not latched:
            return {'mode':'revoked' if revoked else 'unknown','legacy_allowed':False,'dedicated_authorized':False}
        return {'mode':'revoked' if revoked else v['mode'],'legacy_allowed':not revoked and not latched and v['mode']=='legacy',
                'dedicated_authorized':False} # mode is never proof
    @contextmanager
    def lease(self):
        marker=os.urandom(16).hex().encode()
        try:fd=os.open(self.lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        except FileExistsError as exc:raise Rejected('fence busy/stale; execution denied') from exc
        held=None
        try:
            os.write(fd,marker);os.fsync(fd);held=identity(os.fstat(fd))
            yield
        finally:
            os.close(fd)
            if held is not None and identity(safe_stat(self.lock,'file'))==held and stable_bytes(self.lock)==marker:self.lock.unlink()
            else:raise Rejected('fence lock changed; reconcile manually')
    def require_legacy(self):
        require(self.status()['legacy_allowed'] is True and not self.lock.exists(),'legacy execution denied')
    @contextmanager
    def legacy_edge(self):
        # Actual legacy sink holds this for only the bounded edge; arm cannot
        # cross it. Activation separately requires all old held keys released.
        with self.lease():
            require(self.status()['legacy_allowed'] is True,'legacy edge denied')
            yield
    def arm(self,reg,owner,scope,q):
        require(type(reg) is Registry and type(owner) is Owner and scope_ok(scope)
                and type(q) is Quiescence and all(getattr(q,k) is True for k in q.__dataclass_fields__),
                'external quiescence proof required')
        with _legacy_keys.lock,self.lease():
            require(_legacy_keys.idle(),'local tracked keys still held or uncertain')
            require(self.status()['legacy_allowed'],'cannot arm from unknown/revoked/dedicated mode')
            with reg._lease():
                s=reg._read();reg._check(s);reg._owner(s,owner)
                require(s['active'] is None and s['review'] is None,'prior registry writer/review pending')
            marker={'version':1,'mode':'dedicated','registry':str(reg.root),'owner':asdict(owner),'scope':asdict(scope)}
            # Irreversible denial latch FIRST. A crash or mode rewrite after
            # this point cannot reopen legacy. Only explicit external migration
            # may reconcile it; no reset method exists in this candidate.
            with self.latch.open('xb') as f:f.write(dump(marker));f.flush();os.fsync(f.fileno())
            tmp=None
            try:
                with tempfile.NamedTemporaryFile(dir=self.root,delete=False) as f:
                    tmp=Path(f.name);f.write(dump(marker));f.flush();os.fsync(f.fileno())
                require(self.read()=={'version':1,'mode':'legacy'}
                        and not self.revoked.exists() and not self.revoked.is_symlink()
                        and stable_bytes(self.latch)==dump(marker),'legacy marker changed while arming')
                os.replace(tmp,self.mode)
            finally:
                if tmp is not None and tmp.exists():tmp.unlink()
            return marker
    def revoke(self):
        # Independent one-way durable stop latch. No input and no mode reset.
        try:
            with self.revoked.open('xb') as f:f.write(b'revoke\n');f.flush();os.fsync(f.fileno())
        except FileExistsError:pass

# Production patch uses one fixed project-local mode path. Missing mode denies.
# The path remains absent unless deployment/operator explicitly commissions it.
FIXED_ROOT=Path(__file__).resolve().parent/'configs'/'dedicated-route-mode'
def fixed_fence():return Fence(FIXED_ROOT)
def legacy_allowed():
    try:fixed_fence().require_legacy();return True
    except (Rejected,OSError,ValueError):return False
def require_legacy():
    require(legacy_allowed(),'dedicated/unknown mode: legacy execution denied')
@contextmanager
def legacy_edge():
    with fixed_fence().legacy_edge():yield
class LegacyKeys:
    """Process-local owned scan-code edges. Callback must return SendInput
    event count (exact integer 1). No input implementation inside this class.

    A confirmed synthetic keydown has one cleanup edge even when a mode read
    fails, fence revokes, or a watchdog on another thread must release it.
    A failed/unknown raw edge is not a new ownership grant. Uncertain state
    requires manual reconciliation; no retry or further keydowns here.
    """
    def __init__(self,edge):
        self.edge=edge;self.lock=threading.RLock();self.held={};self.inflight=set();self.uncertain=set()
    @staticmethod
    def _code(code):
        require(type(code) is int and 0<=code<=255,'invalid legacy scan code')
    def idle(self):
        with self.lock:return not (self.held or self.inflight or self.uncertain)
    def press(self,code,send):
        self._code(code);require(callable(send),'missing raw keydown sink')
        with self.lock:
            require(not self.uncertain and not self.inflight and code not in self.held,
                    'legacy keydown already owned or uncertain')
            with self.edge():
                self.inflight.add(code);result=None
                try:
                    result=send()
                    if type(result) is int and result==1:
                        # Record before exiting the fence: lock cleanup itself
                        # may fail after SendInput succeeded.
                        self.held[code]=threading.get_ident();return True
                    if type(result) is int and result==0:
                        raise Rejected('legacy keydown not inserted')
                    self.uncertain.add(code)
                    raise Rejected('legacy keydown delivery unknown')
                except BaseException:
                    # Zero is the only proven no-insertion result. An exception
                    # from the sink before returning a result is ambiguous.
                    if type(result) is not int or result not in (0,1):
                        self.uncertain.add(code)
                    elif result==1 and code not in self.held:self.uncertain.add(code)
                    raise
                finally:self.inflight.discard(code)
    def _send_release(self,code,send):
        self.inflight.add(code)
        try:
            result=send()
            if type(result) is int and result==1:return True
            self.uncertain.add(code)
            raise Rejected('legacy keyup not confirmed; manual reconciliation required')
        except BaseException:
            self.uncertain.add(code);raise
        finally:self.inflight.discard(code)
    def release(self,code,send):
        self._code(code);require(callable(send),'missing raw keyup sink')
        with self.lock:
            if code in self.uncertain or code in self.inflight:return False
            if code in self.held:
                # Process ownership, not originating thread: existing watchdog
                # is a different thread. Consume before invoking exactly one
                # key-up. No mode or filesystem read can suppress this cleanup.
                # Record uncertainty before consuming. If an async interrupt
                # lands between the consume and callback, do not claim idle or
                # retry delivery. Clear only on a confirmed one-event result.
                self.uncertain.add(code)
                self.held.pop(code)
                result=self._send_release(code,send)
                self.uncertain.discard(code)
                return result
            # Preserve proactive ReleaseKey in ordinary legacy mode only.
            entered=False
            try:
                with self.edge():
                    entered=True
                    return self._send_release(code,send)
            except (Rejected,OSError,ValueError):
                if entered:raise
                return False

_legacy_keys=LegacyKeys(legacy_edge)
def legacy_press(code,send):return _legacy_keys.press(code,send)
def legacy_release(code,send):return _legacy_keys.release(code,send)
def legacy_keys_idle():return _legacy_keys.idle()

def release_all_attempts(codes,release):
    """Continue cleanup after individual failure; re-raise first error."""
    first=None
    for code in codes:
        try:release(code)
        except BaseException as exc:
            if first is None:first=exc
    if first is not None:raise first

def manual_takeover():
    # GUI/manual stop must remain available, even if marker not accessible;
    # caller must report failure and never continue dedicated control.
    try:
        f=fixed_fence()
        if f.status()['mode']!='legacy':f.revoke()
    except (Rejected,OSError,ValueError):return False
    return True

class DedicatedCoordinator:
    """Create-only single route harness. No rebind from persistent marker.
    The actual registry owns the route. No new permits are minted here.
    """
    @classmethod
    def arm(cls,fence,registry,owner,scope,quiescence,*,evidence_reader,clock):
        require(type(fence) is Fence and callable(evidence_reader) and callable(clock),'explicit coordinator adapter required')
        # Validate a current proof before durable mode switch.
        self=object.__new__(cls)
        self.fence=fence;self.registry=registry;self.owner=owner;self.scope=scope
        self.clock=clock;self.evidence_reader=evidence_reader;self.last_now=None
        self.revoked=threading.Event();self.lock=threading.Lock();self.used=set();self.edge_used=set();self.bridge=None;self.operation_lock=threading.Lock()
        self._evidence()
        self.marker=fence.arm(registry,owner,scope,quiescence)
        return self
    def __init__(self,*args,**kwargs):raise Rejected('restart/rebind refused; explicitly reconcile prior owner and mode')
    def _evidence(self):
        n=self.clock();e=self.evidence_reader()
        require(type(n) in (float,int) and math.isfinite(n) and (self.last_now is None or n>=self.last_now)
                and type(e) is Evidence and scope_ok(self.scope) and e.scope==self.scope
                and type(e.checked_mono) in (float,int) and math.isfinite(e.checked_mono)
                and 0<=n-e.checked_mono<=.25 and e.foreground is True and e.session_verified is True
                and e.exact_game_state is True and e.manual_override is False and e.other_assists is False
                and e.override_monitor_healthy is True,'fresh exact cooperative game scope not verified')
        self.last_now=n
        return e
    def manual_takeover(self):
        self.revoked.set()
        self.fence.revoke()
    def _check(self,bridge=None,permit=None):
        require(not self.revoked.is_set() and self.fence.status()['mode']=='dedicated'
                and self.fence.read()==self.marker,'dedicated ownership revoked/mode changed')
        reg=self.registry
        with reg._lease():
            s=reg._read();reg._check(s);r=reg._owner(s,self.owner)
            require(s['review'] is None,'registry review active')
            if bridge is not None:
                require(bridge.registry is reg and bridge.owner==self.owner and bridge.callback_entered is True
                        and bridge.ledger is not None and bridge.ledger.task.phase==Phase.ISSUED
                        and bridge.route.loadout.ship_id==self.scope.ship_id
                        and (r['checkpoint_revision'],r['checkpoint_digest'])==(bridge.revision,bridge.base_digest)
                        and digest(stable_bytes(bridge.path))==bridge.base_digest,'route generation mismatch')
                t=bridge.ledger.task
                try:session_file,offset,seq=self.scope.session_identity.rsplit(':',2);offset=int(offset);seq=int(seq)
                except (ValueError,TypeError):raise Rejected('invalid session identity')
                require(self.scope.session_identity==f'{session_file}:{offset}:{seq}' and session_file==t.baseline.file and 0<=offset<=t.baseline.offset
                        and 0<seq<=t.baseline.sequence,'issued ledger belongs to a different journal session')
                require(type(permit) is SubmissionPermit and s['active']=={'filename':bridge.store.name,
                            'order_id':t.order.order_id,'token':t.token}
                        and TradeStore(reg.ledgers/bridge.store.name).load()==bridge.ledger
                        and (permit.order_id,permit.token,permit.side,permit.commodity,permit.market,
                             permit.amount,permit.unit_price,permit.total)==(t.order.order_id,t.token,
                             t.order.side,t.order.commodity,t.order.market,t.order.amount,t.unit_price,
                             t.order.amount*t.unit_price),'durable issued permit mismatch')
        self._evidence() # fresh independent evidence AFTER durable checks
        if bridge is not None:
            wall=bridge.runtime.clock()
            require(type(wall) in (float,int) and math.isfinite(wall)
                    and t.prepared_at<=wall<=t.deadline and bridge.pre is not None
                    and 0<=wall-bridge.pre.preview.captured_at<=t.preview_age,
                    'issued trade proof or deadline expired')
        require(not self.revoked.is_set() and self.fence.status()['mode']=='dedicated'
                and self.fence.read()==self.marker,'ownership changed at edge')
    def dispatch_fake(self,bridge,permit,sink):
        """Use AS the exact Bridge.submit_once callback. Fake sink receives edge
        checker and revocation indicator. No OS sink, key or game input supplied.
        """
        from route_single_claim_candidate import Bridge
        require(type(bridge) is Bridge and bridge is self.bridge and callable(sink)
                and self.lock.acquire(blocking=False),'coordinator already dispatching or foreign bridge')
        try:
            self._check(bridge,permit)
            require(permit.token not in self.used,'dedicated permit replay refused')
            self.used.add(permit.token);opened=self.last_now
            def edge():
                # This callback is synchronous only. No saved edge can run
                # after dispatch_fake returns, even if no input was sent.
                require(active[0] and threading.get_ident()==thread_id and permit.token not in self.edge_used,
                        'edge not current or already consumed')
                self._check(bridge,permit)
                require(0<=self.last_now-opened<=.25,'dedicated edge callback expired')
                self.edge_used.add(permit.token)
                return True
            active=[True];thread_id=threading.get_ident()
            try:
                result=sink(edge,self.revoked)
                require(permit.token in self.edge_used and not self.revoked.is_set()
                        and self.fence.status()['mode']=='dedicated','fake edge unconsumed or revoked; uncertain')
                return result
            finally:active[0]=False
        except BaseException:
            self.manual_takeover()
            raise
        finally:self.lock.release()
    def _bind(self,bridge,*,first=False):
        from route_single_claim_candidate import Bridge
        require(type(bridge) is Bridge and bridge.registry is self.registry
                and bridge.owner==self.owner,'foreign route bridge')
        if first:
            require(self.bridge is None,'one bridge per dedicated stage harness')
            self.bridge=bridge
        else:require(self.bridge is bridge,'foreign or unprepared bridge')
    @contextmanager
    def _operation(self,bridge,*,first=False):
        require(self.operation_lock.acquire(blocking=False),'dedicated operation already active')
        try:
            self._bind(bridge,first=first)
            try:
                self._check()
                yield
            except BaseException:
                self.manual_takeover()
                raise
        finally:self.operation_lock.release()
    def prepare_fake(self,bridge,fixture):
        with self._operation(bridge,first=True):return bridge.prepare(fixture)
    def submit_fake(self,bridge,fixture,sink):
        with self._operation(bridge):
            result=bridge.submit_once(fixture,lambda permit:self.dispatch_fake(bridge,permit,sink))
            if result.task.phase!=Phase.ISSUED:self.manual_takeover()
            return result
    def observe_fake(self,bridge):
        with self._operation(bridge):
            result=bridge.observe_once()
            if result.task.phase==Phase.BLOCKED:self.manual_takeover()
            return result
