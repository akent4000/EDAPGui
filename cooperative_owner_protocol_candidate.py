"""Offline-only local cooperative cancellation ownership protocol (Elite Dangerous).
No mailbox I/O, game input, HWND discovery, hotkeys, hooks, OS/process controls.
"""
from dataclasses import dataclass
from math import isfinite
from threading import RLock,Event
import re,secrets
from gated_jump_cleanup_candidate import Scope as JumpScope,Owner as CleanupOwner,OneShotZero

HEX32=re.compile(r"^[0-9a-f]{32}$")
def token(value):return type(value) is str and HEX32.fullmatch(value) is not None
def finite(value):
    if type(value) not in (float, int):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False

@dataclass(frozen=True)
class Scope:
    jump:JumpScope
    session_identity:str # exact current LoadGame journal identity
    lease_epoch:str       # independent local worker / lease owner generation

@dataclass(frozen=True)
class Evidence:
    scope:Scope
    checked_mono:float
    foreground:bool
    session_verified:bool
    exact_game_state:bool
    exclusive_control:bool
    override_monitor_healthy:bool
    no_manual_override:bool
    other_assists:bool

@dataclass(frozen=True)
class Grant:
    run_id:str
    owner_nonce:str
    expires_mono:float

@dataclass(frozen=True)
class StopRequest:
    nonce:str
    run_id:str
    owner_nonce:str

@dataclass(frozen=True)
class Decision:
    state:str
    reason:str
    release_only:bool=False
    authorizes_input:bool=False

@dataclass(frozen=True)
class Claim:
    scope:Scope
    request_nonce:str
    generation:int
    expires_mono:float
    authorizes_input:bool=False

def parse_v2(value,nonce,wall_now):
    """Pure strict parser for a separate, optional one-command v2 mailbox route.
    Existing durable nonce claim must happen before parser / handler.
    """
    required={"version","nonce","command","created","expires","run_id","owner_nonce"}
    if (type(value) is not dict or set(value)!=required or type(value["version"]) is not int
        or value["version"]!=2 or value["command"]!="stop_and_hold" or not token(nonce)
        or value["nonce"]!=nonce or not token(value["run_id"]) or not token(value["owner_nonce"])
        or not finite(value["created"]) or not finite(value["expires"]) or not finite(wall_now)
        or not 0<value["expires"]-value["created"]<=2. or not value["created"]<=wall_now<value["expires"]):
        raise ValueError("invalid or expired cooperative-stop request")
    return StopRequest(nonce,value["run_id"],value["owner_nonce"])

class Protocol:
    """One local worker scope; explicit revoke and consume-before-dispatch.
    A mailbox request is not an ownership proof and never authorizes input.
    """
    MAX_RUN=120.
    CANCEL_TTL=.75
    FRESH=.25
    def __init__(self,clock,nonce_factory=lambda:secrets.token_hex(16)):
        self.clock=clock;self.nonce_factory=nonce_factory;self.lock=RLock()
        self.scope=None;self.grant=None;self.phase="idle";self.generation=0
        self.request=None;self.claim=None;self.last_now=None;self.deadline=None
        self.revoked=Event();self.edge_used=False;self.dispatch_started=False;self.dispatch_inflight=False;self.used_runs=set();self.used_tokens=set();self.used_requests=set()

    def _time(self):
        try:n=self.clock()
        except Exception:
            self._revoke("monotonic clock unavailable")
            return None
        if not finite(n) or self.last_now is not None and n<self.last_now:
            self._revoke("monotonic clock unreliable")
            return None
        self.last_now=n
        if self.grant and n>=self.grant.expires_mono or self.deadline is not None and n>=self.deadline:
            self._revoke("ownership or cleanup expired")
        return n

    def _revoke(self,why):
        self.revoked.set()
        if self.scope is not None:self.phase="revoked"
        return Decision("revoked",why,True)

    def _valid(self,e,n):
        return (n is not None and isinstance(e,Evidence) and e.scope==self.scope
                and finite(e.checked_mono) and 0<=n-e.checked_mono<=self.FRESH
                and e.foreground is True and e.session_verified is True and e.exact_game_state is True
                and e.exclusive_control is True and e.override_monitor_healthy is True
                and e.no_manual_override is True and e.other_assists is False)

    def begin(self,scope,evidence,*,duration=90.):
        """Arm one owner only after genuinely independent local attestation."""
        with self.lock:
            n=self._time()
            if self.scope is not None:return Decision("blocked","previous owner not confirmed Idle")
            if (n is None or type(scope) is not Scope or type(scope.jump) is not JumpScope
                or not token(scope.jump.run_id) or not token(scope.lease_epoch)
                or not isinstance(scope.session_identity,str) or not scope.session_identity
                or not finite(duration) or not 0<duration<=self.MAX_RUN
                or not all(type(v) is int and v>0 for v in (scope.jump.hwnd,scope.jump.pid,scope.jump.ship_id))
                or scope.jump.run_id in self.used_runs):
                return Decision("blocked","invalid or reused owner scope")
            self.scope=scope
            if not self._valid(evidence,n):
                self.scope=None
                return Decision("blocked","independent exclusive local control unverified",True)
            try:
                nonce=self.nonce_factory()
            except Exception:
                self.scope=None
                return Decision("blocked","owner nonce unavailable",True)
            if not token(nonce) or nonce in self.used_tokens:
                self.scope=None
                return Decision("blocked","invalid or reused owner nonce")
            self.revoked=Event();self.generation+=1;self.edge_used=False;self.dispatch_started=False;self.dispatch_inflight=False
            self.grant=Grant(scope.jump.run_id,nonce,n+duration);self.phase="running"
            self.used_runs.add(scope.jump.run_id);self.used_tokens.add(nonce)
            return self.grant

    def normal_continue(self):
        with self.lock:
            return self._time() is not None and self.phase=="running" and not self.revoked.is_set()

    def manual_stop(self,why="manual stop / takeover"):
        """Every legacy GUI/CLI/hotkey stop must revoke before release-only."""
        with self.lock:return self._revoke(why)

    def request_stop_and_hold(self,request,evidence):
        """Called only for the explicit cooperative v2 command; never async inject."""
        with self.lock:
            n=self._time()
            if not isinstance(request,StopRequest) or not token(request.nonce) or not token(request.run_id) or not token(request.owner_nonce) or self.grant is None:
                return Decision("blocked","no active owner / invalid request")
            if request.run_id!=self.grant.run_id or not secrets.compare_digest(request.owner_nonce,self.grant.owner_nonce):
                return Decision("blocked","wrong run or owner nonce")
            if request.nonce in self.used_requests or self.phase!="running" or self.revoked.is_set():
                return Decision("blocked","replayed or closed request")
            self.used_requests.add(request.nonce)
            if not self._valid(evidence,n):
                return self._revoke("cooperative request lacks current exclusive/manual-override proof")
            self.request=request;self.deadline=min(self.grant.expires_mono,n+self.CANCEL_TTL)
            self.phase="stop_requested"
            # Worker checks normal_continue() on every regular movement path.
            # GUI remains busy until actual worker confirms release/Idle.
            return Decision("stop_requested","normal movement disabled; one fresh cleanup may be independently considered")

    def cleanup_owner(self,evidence):
        """Adapter for existing OneShotZero.owner(); invalid evidence revokes."""
        with self.lock:
            n=self._time()
            if self.phase not in ("stop_requested","claimed") or self.revoked.is_set():
                return None
            if not self._valid(evidence,n):
                self._revoke("fresh exclusive control proof lost")
                return None
            s=self.scope.jump
            return CleanupOwner(s.run_id,s.hwnd,s.pid,True,False,True,False,True)

    def claim_zero(self,evidence):
        """One irreversible internal claim, NOT an action permit.
        Caller already independently validated exact fresh Status/journal.
        """
        with self.lock:
            n=self._time()
            if self.phase!="stop_requested" or self.revoked.is_set():return None
            if not self._valid(evidence,n):
                self._revoke("cleanup preflight proof lost")
                return None
            self.claim=Claim(self.scope,self.request.nonce,self.generation,self.deadline)
            self.phase="claimed" # claimed before possible callback delivery
            return self.claim

    def authorize_edge(self,claim,evidence):
        """Called by the local sink at the final send boundary, once only.
        Does not solve OS foreground/physical input TOCTOU after this check.
        """
        with self.lock:
            n=self._time()
            if self.phase!="claimed" or self.revoked.is_set() or self.edge_used or not self.dispatch_inflight or claim!=self.claim:return False
            if not self._valid(evidence,n):
                self._revoke("exclusive proof lost at send boundary")
                return False
            self.edge_used=True
            return True

    def dispatch_fake(self,claim,evidence_reader,sink):
        """Only injected synthetic sink in tests. No real input implementation.
        Sink receives one-shot edge gate and revocation indicator. Never retry
        uncertain delivery, including exception before or after gate.
        """
        with self.lock:
            if self.phase!="claimed" or claim!=self.claim or self.revoked.is_set() or self.dispatch_started:return False
            self.dispatch_started=True;self.dispatch_inflight=True  # consume before invoke
        ok=False;result=False
        try:
            ok=sink(lambda:self.authorize_edge(claim,evidence_reader()),self.revoked)
        except Exception:pass
        finally:
            # Even BaseException must not permit a second claim or new run
            # while the original sink is still unwinding.
            with self.lock:
                self.dispatch_inflight=False
                self._time()
                if self.phase=="claimed" and not self.revoked.is_set():
                    self.phase="consumed";self.revoked.set()
                    result=ok is True and self.edge_used
        return result

    def worker_idle(self,scope,*,worker_finished,tracked_keys_empty):
        """Release-only completion, never infer from a GUI Idle label alone."""
        with self.lock:
            if self.scope is None or scope!=self.scope or self.dispatch_inflight or worker_finished is not True or tracked_keys_empty is not True:
                return Decision("blocked","worker release/Idle unverified")
            self._revoke("worker completed")
            self.scope=None;self.grant=None;self.request=None;self.claim=None;self.deadline=None
            self.phase="idle"
            return Decision("idle","old run terminal; new run needs new preflight",True)

def make_offline_cleanup(protocol,scope,evidence_reader,read_fresh,sink,clock):
    """Test adapter for existing pure OneShotZero, no real game sender.
    The actual sink would have to provide reliable manual-override exclusion
    and final local game foreground gate; no such provider is assumed.
    """
    def owner():return protocol.cleanup_owner(evidence_reader())
    def fake_zero(_):
        claim=protocol.claim_zero(evidence_reader())
        if claim is None:return False
        return protocol.dispatch_fake(claim,evidence_reader,sink)
    return OneShotZero(scope.jump,owner,read_fresh,fake_zero,clock)
