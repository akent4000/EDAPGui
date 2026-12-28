"""Staged durable route/transaction registry, Elite Dangerous game only.
No game I/O, authority, input, network, startup, or auto-recovery.
All actual writes require an explicitly supplied private registry directory.
"""
from contextlib import contextmanager
from dataclasses import dataclass,asdict
import hashlib,json,os,re,stat,tempfile,uuid
from pathlib import Path
from trade_task_runtime import TradeStore,Ledger
from trade_task_orchestrator import Phase
from trade_snapshot_adapter import Rejected

MAX_FILES=256;MAX_BYTES=1_000_000
HEX=re.compile(r"^[0-9a-f]{64}$")
def require(ok,why):
    if not ok:raise Rejected(why)
def digest(v):return type(v) is str and HEX.fullmatch(v) is not None
def filename(v):
    return (type(v) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,117}\.json",v) is not None
            and v.split(".")[0].upper() not in {"CON","PRN","AUX","NUL",*(f"COM{i}" for i in range(1,10)),*(f"LPT{i}" for i in range(1,10))})

def safe_stat(p,kind):
    st=p.lstat()
    require(not p.is_symlink() and not getattr(st,"st_file_attributes",0)&1024
            and (stat.S_ISDIR(st.st_mode) if kind=="dir" else stat.S_ISREG(st.st_mode)),"untrusted registry path")
    return st
def identity(st):return st.st_ino,st.st_size,st.st_mtime_ns
def stable_bytes(p):
    a=safe_stat(p,"file");require(0<a.st_size<=MAX_BYTES,"registry file size invalid")
    with p.open("rb") as f:
        before=os.fstat(f.fileno());raw=f.read(MAX_BYTES+1);after=os.fstat(f.fileno())
    require(identity(a)==identity(before)==identity(after)==identity(safe_stat(p,"file")) and len(raw)==a.st_size,"registry file changed while reading")
    return raw
def json_object(raw):
    def pairs(items):
        d={}
        for k,v in items:
            require(k not in d,"duplicate registry key");d[k]=v
        return d
    return json.loads(raw.decode("utf-8"),object_pairs_hook=pairs)

@dataclass(frozen=True)
class Entry:
    filename:str
    order_id:str
    token:str
    revision:int
    phase:str
    sha256:str
    event_id:str

@dataclass(frozen=True)
class Migration:
    generation:str
    entries:tuple[Entry,...]
    complete_universe:bool
    prior_writers_stopped:bool
    all_checkpoints_reconciled:bool
    exclusive_coordinator:bool
    prior_route_owner:str|None=None
    prior_review_lease:str|None=None

@dataclass(frozen=True)
class Owner:
    registry_id:str
    route_id:str
    nonce:str
    coordinator_epoch:str

@dataclass(frozen=True)
class Review:
    registry_id:str
    generation:str
    owner:Owner
    lease_id:str
    authorizes_input:bool=False

class Registry:
    """One persistent private manifest, no implicit authority from emptiness."""
    def __init__(self,root):
        self.instance_epoch=uuid.uuid4().hex # deliberately not resumable after restart
        self.root=Path(root).absolute()
        self.ledgers=self.root/"ledgers"
        self.path=self.root/"registry.json";self.lock=self.root/"registry.lock"
        self._paths()
    def _paths(self):
        safe_stat(self.root,"dir");safe_stat(self.ledgers,"dir")
        require(self.root.resolve()==self.root and self.ledgers.resolve()==self.ledgers,"registry path alias")
    @contextmanager
    def _lease(self):
        self._paths();marker=uuid.uuid4().hex.encode()
        try:fd=os.open(self.lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        except FileExistsError as exc:raise Rejected("registry busy or stale lock; reconcile manually") from exc
        held=None
        try:
            os.write(fd,marker);os.fsync(fd)
            held=identity(os.fstat(fd))
            yield
        finally:
            os.close(fd)
            # Never remove someone else's changed/unknown lock.
            if held is not None and identity(safe_stat(self.lock,"file"))==held and self.lock.read_bytes()==marker:self.lock.unlink()
            else:raise Rejected("registry lock changed; leave for reconciliation")
    def _read(self):
        self._paths()
        try:s=json_object(stable_bytes(self.path))
        except (OSError,ValueError,TypeError) as exc:raise Rejected("registry unavailable/corrupt; migration required") from exc
        required={"schema","id","revision","state","inventory","route","active","pending_write","review","used_orders","used_tokens","used_routes","reconciliation"}
        require(type(s) is dict and set(s)==required and type(s["schema"]) is int and s["schema"]==1
                and type(s["id"]) is str and re.fullmatch(r"[a-f0-9]{32}",s["id"])
                and type(s["revision"]) is int and s["revision"]>=0 and s["state"] in ("migration_required","reconciled"),
                "invalid registry manifest")
        receipt=s["reconciliation"]
        require((s["state"]=="migration_required" and receipt is None) or
                (s["state"]=="reconciled" and type(receipt) is dict and set(receipt)=={"prior_generation","proof_sha256"}
                 and type(receipt["prior_generation"]) is str and digest(receipt["proof_sha256"])),"missing migration receipt")
        require(type(s["inventory"]) is list and len(s["inventory"])<=MAX_FILES and
                type(s["used_orders"]) is list and type(s["used_tokens"]) is list,"invalid inventory")
        for key in ("used_orders","used_tokens","used_routes"):
            require(all(type(v) is str and v for v in s[key]) and len(s[key])==len(set(s[key])),"invalid used identity history")
        require(all(digest(v) for v in s["used_tokens"]),"invalid used token history")
        try:entries=[Entry(**v) for v in s["inventory"]]
        except (TypeError,KeyError) as exc:raise Rejected("malformed inventory entry") from exc
        require(all(filename(e.filename) and type(e.order_id) is str and e.order_id and digest(e.token) and type(e.revision) is int and e.revision>=0 and e.phase in {p.value for p in Phase} and digest(e.sha256) and type(e.event_id) is str and bool(e.event_id)==(e.phase==Phase.COMMITTED.value) for e in entries),"invalid ledger identity")
        require(len({e.filename for e in entries})==len({e.order_id for e in entries})==len({e.token for e in entries})==len(entries)
                and all(e.order_id in s["used_orders"] and e.token in s["used_tokens"] for e in entries),"duplicate/untracked ledger")
        committed_events=[e.event_id for e in entries if e.phase==Phase.COMMITTED.value]
        require(len(committed_events)==len(set(committed_events)),"duplicate committed event receipt")
        r=s["route"]
        if r is not None:
            require(type(r) is dict and set(r)=={"route_id","task_digest","owner_nonce","coordinator_epoch","checkpoint_revision","checkpoint_digest","last_reserved_revision"}
                and type(r["route_id"]) is str and r["route_id"] and digest(r["task_digest"]) and digest(r["checkpoint_digest"])
                and type(r["owner_nonce"]) is str and re.fullmatch(r"[a-f0-9]{32}",r["owner_nonce"])
                and type(r["coordinator_epoch"]) is str and re.fullmatch(r"[a-f0-9]{32}",r["coordinator_epoch"])
                and type(r["checkpoint_revision"]) is int and r["checkpoint_revision"]>=0
                and type(r["last_reserved_revision"]) is int and -1<=r["last_reserved_revision"]<=r["checkpoint_revision"],"invalid route owner/checkpoint")
        active,pending,review=s["active"],s["pending_write"],s["review"]
        if active is not None:
            require(type(active) is dict and set(active)=={"filename","order_id","token"} and filename(active["filename"])
                    and active["order_id"] in s["used_orders"] and active["token"] in s["used_tokens"],"invalid active reservation")
        if pending is not None:
            require(type(pending) is dict and set(pending)=={"filename","order_id","token","new_revision","new_phase"}
                    and active is not None and {k:pending[k] for k in active}==active
                    and type(pending["new_revision"]) is int and pending["new_revision"]>=0
                    and pending["new_phase"] in {p.value for p in Phase},"invalid write intent")
        if review is not None:
            require(type(review) is dict and set(review)=={"lease_id"} and type(review["lease_id"]) is str
                    and re.fullmatch(r"[a-f0-9]{32}",review["lease_id"]),"invalid review lease")
        require(not(review is not None and (active is not None or pending is not None))
                and not((review is not None or active is not None or pending is not None) and r is None),"inconsistent registry ownership")
        if r is not None:require(r["route_id"] in s["used_routes"],"untracked route owner")
        noncommitted=[e for e in entries if e.phase!=Phase.COMMITTED.value]
        if pending is None:
            require(len(noncommitted)==(1 if active is not None else 0)
                    and (active is None or {"filename":noncommitted[0].filename,"order_id":noncommitted[0].order_id,"token":noncommitted[0].token}==active),
                    "active reservation and unsettled ledger roster disagree")
        return s
    def _save(self,s,*,initial=False):
        if not initial:s["revision"]+=1
        raw=json.dumps(s,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
        require(len(raw)<=MAX_BYTES,"registry full; reconcile/archive externally")
        temp=None
        try:
            with tempfile.NamedTemporaryFile(dir=self.root,delete=False) as f:
                temp=Path(f.name);f.write(raw);f.flush();os.fsync(f.fileno())
            os.replace(temp,self.path)
        finally:
            if temp is not None and temp.exists():temp.unlink()
    @staticmethod
    def generation(s):return s["id"]+":"+str(s["revision"])
    def current_generation(self):return self.generation(self._read())
    def initialize(self):
        with self._lease():
            require(not self.path.exists(),"registry already initialized")
            s=dict(schema=1,id=uuid.uuid4().hex,revision=0,state="migration_required",inventory=[],route=None,active=None,
                   pending_write=None,review=None,used_orders=[],used_tokens=[],used_routes=[],reconciliation=None)
            self._save(s,initial=True);return self.generation(s)
    def _entry(self,p):
        require(filename(p.name),"unexpected ledger entry")
        raw=stable_bytes(p);ledger=TradeStore(p).load()
        require(stable_bytes(p)==raw,"ledger changed during validation")
        t=ledger.task
        # A TradeStore is one order only. Extra historical seen-event/token
        # IDs cannot be silently ignored during global uniqueness accounting.
        require(ledger.consumed_tokens==(() if t.phase==Phase.PREPARED else (t.token,))
                and ledger.seen_events==((t.event_id,) if t.phase==Phase.COMMITTED else ()),
                "unexpected extra token/event history in one-order ledger")
        return Entry(p.name,t.order.order_id,t.token,t.revision,t.phase.value,hashlib.sha256(raw).hexdigest(),t.event_id)
    def inspect(self):
        """Read-only roster, not authority. Unknown files/locks block."""
        self._paths();paths=sorted(self.ledgers.iterdir(),key=lambda p:p.name)
        require(len(paths)<=MAX_FILES,"ledger universe too large")
        entries=tuple(self._entry(p) for p in paths)
        require(tuple(p.name for p in sorted(self.ledgers.iterdir(),key=lambda p:p.name))==tuple(e.filename for e in entries),
                "ledger universe changed")
        require(len({e.order_id for e in entries})==len({e.token for e in entries})==len(entries),"duplicate order or token")
        event_ids=[e.event_id for e in entries if e.phase==Phase.COMMITTED.value]
        require(all(type(v) is str and v for v in event_ids) and len(event_ids)==len(set(event_ids)),"duplicate or missing committed event receipt")
        require(all(not e.event_id for e in entries if e.phase!=Phase.COMMITTED.value),"uncommitted ledger unexpectedly has event receipt")
        return entries
    def _check(self,s):
        require(s["state"]=="reconciled" and s["pending_write"] is None,"registry migration or uncertain write unresolved")
        actual=self.inspect()
        require(tuple(asdict(e) for e in actual)==tuple(s["inventory"]),"ledger roster/checkpoint generation mismatch")
        return actual
    def reconcile(self,proof):
        """Explicit external migration/reconciliation, never discover authority.
        No deletion, automatic clearing of locks, or alteration of ledgers.
        """
        with self._lease():
            s=self._read()
            require(isinstance(proof,Migration) and proof.generation==self.generation(s)
                    and proof.complete_universe is True and proof.prior_writers_stopped is True
                    and proof.all_checkpoints_reconciled is True and proof.exclusive_coordinator is True,
                    "external complete migration/owner reconciliation required")
            old_owner=s["route"]["owner_nonce"] if s["route"] else None
            old_review=s["review"]["lease_id"] if s["review"] else None
            require((proof.prior_route_owner,proof.prior_review_lease)==(old_owner,old_review),"prior owner/review reconciliation mismatch")
            actual=self.inspect()
            require(actual==proof.entries and all(e.phase==Phase.COMMITTED.value for e in actual),"outstanding or unverified ledger")
            # A reserved/active checkpoint that disappears cannot be resolved
            # merely by external booleans and an empty roster. No abandoned
            # execution attestation protocol yet: refuse missing active outright.
            if s["active"] is not None:
                require(any((e.filename,e.order_id,e.token)==(s["active"]["filename"],s["active"]["order_id"],s["active"]["token"])
                            and e.phase==Phase.COMMITTED.value for e in actual),"active/write-intent ledger missing or not committed; no automatic abandonment")
            # A committed historical entry cannot silently disappear or mutate.
            for old in s["inventory"]:
                if old["phase"]==Phase.COMMITTED.value:
                    require(old in tuple(asdict(e) for e in actual),"historical committed ledger changed")
            for e in actual:
                if e.order_id in s["used_orders"] or e.token in s["used_tokens"]:
                    known=any((v["filename"],v["order_id"],v["token"])==(e.filename,e.order_id,e.token) for v in s["inventory"])
                    reserved=s["active"]=={"filename":e.filename,"order_id":e.order_id,"token":e.token}
                    require(known or reserved,"abandoned order/token replay in migrated ledger")
            s["inventory"]=[asdict(e) for e in actual]
            s["used_orders"]=sorted(set(s["used_orders"])|{e.order_id for e in actual})
            s["used_tokens"]=sorted(set(s["used_tokens"])|{e.token for e in actual})
            receipt={"prior_generation":proof.generation,"proof_sha256":hashlib.sha256(
                json.dumps(asdict(proof),sort_keys=True,separators=(",",":")).encode()).hexdigest()}
            s.update(state="reconciled",route=None,active=None,pending_write=None,review=None,reconciliation=receipt)
            self._save(s);return self.generation(s)
    def _owner(self,s,o):
        r=s["route"]
        require(type(o) is Owner and r is not None and (o.registry_id,o.route_id,o.nonce,o.coordinator_epoch)==(s["id"],r["route_id"],r["owner_nonce"],r["coordinator_epoch"]) and o.coordinator_epoch==self.instance_epoch,"route ownership mismatch")
        return r
    def open_route(self,route_id,task_digest,checkpoint_revision,checkpoint_digest):
        with self._lease():
            s=self._read();self._check(s)
            require(s["route"] is None and s["active"] is None and s["review"] is None,"route or review already owned")
            require(type(route_id) is str and route_id and route_id not in s["used_routes"] and digest(task_digest) and digest(checkpoint_digest)
                    and type(checkpoint_revision) is int and checkpoint_revision>=0,"route checkpoint identity invalid")
            o=Owner(s["id"],route_id,uuid.uuid4().hex,self.instance_epoch)
            s["route"]=dict(route_id=route_id,task_digest=task_digest,owner_nonce=o.nonce,coordinator_epoch=self.instance_epoch,checkpoint_revision=checkpoint_revision,
                            checkpoint_digest=checkpoint_digest,last_reserved_revision=-1)
            s["used_routes"].append(route_id);self._save(s);return o
    def advance_route(self,o,expected_revision,expected_digest,new_revision,new_digest):
        with self._lease():
            s=self._read();self._check(s);r=self._owner(s,o)
            require(s["active"] is None and s["review"] is None and type(new_revision) is int
                    and (expected_revision,expected_digest)==(r["checkpoint_revision"],r["checkpoint_digest"])
                    and new_revision==expected_revision+1 and digest(new_digest),"route checkpoint CAS/Idle mismatch")
            r.update(checkpoint_revision=new_revision,checkpoint_digest=new_digest);self._save(s)
    def close_route(self,o,*,worker_idle,route_reconciled):
        with self._lease():
            s=self._read();self._check(s);r=self._owner(s,o)
            require(s["active"] is None and s["review"] is None and worker_idle is True and route_reconciled is True
                    and r["checkpoint_revision"]>r["last_reserved_revision"],"route not settled")
            s["route"]=None;self._save(s)
    def store(self,o,name,route_revision,route_digest):
        require(filename(name),"invalid order checkpoint filename")
        return RegistryTradeStore(self,o,name,route_revision,route_digest)
    def begin_review(self,o):
        with self._lease():
            s=self._read();entries=self._check(s);r=self._owner(s,o)
            require(s["active"] is None and s["review"] is None and r["checkpoint_revision"]>r["last_reserved_revision"]
                    and all(e.phase==Phase.COMMITTED.value for e in entries),"route writer, uncertain order, or review pending")
            lease_id=uuid.uuid4().hex;s["review"]={"lease_id":lease_id};self._save(s)
            return Review(s["id"],self.generation(s),o,lease_id)
    def _review(self,s,lease):
        require(type(lease) is Review,"invalid review lease argument")
        self._owner(s,lease.owner)
        require(lease.registry_id==s["id"] and lease.generation==self.generation(s)
                and s["review"]=={"lease_id":lease.lease_id} and s["active"] is None,"review lease absent/changed")
    def authority(self,lease):
        # No lock acquisition or writes for pending-guard readers.
        require(not self.lock.exists(),"registry mutation in progress")
        s=self._read();self._review(s,lease);entries=self._check(s)
        require(all(e.phase==Phase.COMMITTED.value for e in entries) and not self.lock.exists() and self._read()==s,
                "review registry changed")
        from windows_quantity_adapter import LedgerUniverse
        return LedgerUniverse(self.generation(s),lease.lease_id,self.ledgers,tuple(e.filename for e in entries),True,True)
    def end_review(self,lease):
        with self._lease():
            s=self._read();self._review(s,lease);self._check(s);s["review"]=None;self._save(s)

class RegistryTradeStore:
    """Duck-typed TradeRuntime store. Registry lock -> per-order TradeStore lock.
    Durable write intent is recorded first. Failure/crash leaves it unresolved.
    """
    def __init__(self,registry,owner,name,route_revision,route_digest):
        self.registry=registry;self.owner=owner;self.name=name;self.route_revision=route_revision;self.route_digest=route_digest
        self.inner=TradeStore(registry.ledgers/name)
    def _scope(self,s):
        r=self.registry._owner(s,self.owner)
        require(s["review"] is None and (self.route_revision,self.route_digest)==(r["checkpoint_revision"],r["checkpoint_digest"]),
                "route generation or review mismatch")
        return r
    def _finish(self,s,ledger):
        reg=self.registry;ent=reg._entry(reg.ledgers/self.name)
        t=ledger.task
        require((ent.order_id,ent.token,ent.revision,ent.phase)==(t.order.order_id,t.token,t.revision,t.phase.value),"checkpoint write attestation mismatch")
        expected=sorted([v for v in s["inventory"] if v["filename"]!=self.name]+[asdict(ent)],key=lambda e:e["filename"])
        require([asdict(e) for e in reg.inspect()]==expected,"unexpected roster change during checkpoint write")
        s["inventory"]=expected
        s["active"]=None if t.phase==Phase.COMMITTED else {"filename":self.name,"order_id":ent.order_id,"token":ent.token}
        s["pending_write"]=None;reg._save(s);return ledger
    def create(self,task):
        reg=self.registry
        with reg._lease():
            s=reg._read();reg._check(s);r=self._scope(s)
            require(s["active"] is None and r["checkpoint_revision"]>r["last_reserved_revision"]
                    and task.phase==Phase.PREPARED and task.revision==0 and digest(task.token)
                    and task.order.order_id not in s["used_orders"] and task.token not in s["used_tokens"]
                    and not self.inner.path.exists() and len(s["inventory"])<MAX_FILES,"new order not exclusively reserved")
            active={"filename":self.name,"order_id":task.order.order_id,"token":task.token}
            s["active"]=active;s["pending_write"]={**active,"new_revision":0,"new_phase":Phase.PREPARED.value}
            s["used_orders"].append(task.order.order_id);s["used_tokens"].append(task.token)
            r["last_reserved_revision"]=r["checkpoint_revision"];reg._save(s)
            return self._finish(s,self.inner.create(task))
    def load(self):
        reg=self.registry
        with reg._lease():
            s=reg._read();reg._check(s);self._scope(s)
            require(s["active"] is not None and s["active"]["filename"]==self.name,"order not active")
            return self.inner.load()
    def cas(self,expected,new_task):
        reg=self.registry
        with reg._lease():
            s=reg._read();reg._check(s);self._scope(s)
            t=expected.task
            active={"filename":self.name,"order_id":t.order.order_id,"token":t.token}
            require(type(expected) is Ledger and s["active"]==active and self.inner.load()==expected
                    and new_task.order==t.order and new_task.token==t.token and new_task.revision==t.revision+1,
                    "stale or foreign order generation")
            s["pending_write"]={**active,"new_revision":new_task.revision,"new_phase":new_task.phase.value}
            reg._save(s)
            return self._finish(s,self.inner.cas(expected,new_task))
