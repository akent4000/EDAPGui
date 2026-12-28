"""Staged, offline-only bridge for Elite Dangerous. No game input implementation.
One actual TradeRuntime claim, one registry ledger, one route checkpoint CAS.
A new coordinator never resumes an old owner or retries an uncertain callback.
"""
from dataclasses import asdict,dataclass
from copy import deepcopy
from pathlib import Path
import hashlib,json,math,os,tempfile,threading
from route_registry_candidate import Registry,Owner,TradeStore,stable_bytes,MAX_BYTES,require
from trade_task_runtime import TradeRuntime,Ledger,fixture_check,check_foreground
import trade_task_orchestrator as trade
from route_task_orchestrator import RouteTask,Resources,Phase,DISRUPTING_EVENTS,_contiguous
from trade_snapshot_adapter import Batch,Rejected,item_name

def canonical(obj):
    raw=json.dumps(obj,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
    require(0<len(raw)<=MAX_BYTES,'route checkpoint size invalid')
    return raw

def digest(raw):return hashlib.sha256(raw).hexdigest()

def checkpoint_bytes(route,revision):
    require(type(route) is RouteTask and type(revision) is int and revision>=0,'invalid route checkpoint')
    return canonical({'revision':revision,'checkpoint':route.checkpoint()})

def initial_order(route):
    stage=route.task.stage(route.index)
    require(stage.kind in ('buy','sell'),'not a trade stage')
    return trade.Order(route.task.digest[:32]+':'+str(route.index),stage.system,stage.station,
                       stage.market,stage.kind,stage.commodity,stage.amount,stage.unit_price,
                       stage.budget if stage.kind=='buy' else 0,route.task.credit_reserve)

@dataclass(frozen=True)
class Context:
    resources:Resources
    now:float
    foreground:bool

FORBIDDEN=DISRUPTING_EVENTS|{'StartJump','FSDJump','HeatDamage','MarketBuy','MarketSell',
                             'RefuelAll','RepairAll','BuyAmmo','ModuleBuy','RestockVehicle','BuyDrones'}
POST_FORBIDDEN=FORBIDDEN-{'MarketBuy','MarketSell'}

class MirrorStore:
    """Actual RegistryTradeStore remains sole durable writer. Mirror confirmed
    nonterminal ledger transitions only after its successful write returns."""
    def __init__(self,bridge,actual):
        self.bridge=bridge;self.actual=actual
    def load(self):return self.actual.load()
    def create(self,task):
        l=self.actual.create(task)
        require(self.actual.load()==l,'prepared durable mirror mismatch')
        self.bridge._adopt(l,trade.Phase.PREPARED)
        return l
    def cas(self,expected,task):
        require(expected==self.bridge.ledger,'route mirror and ledger disagree before CAS')
        l=self.actual.cas(expected,task)
        if l.task.phase!=trade.Phase.COMMITTED:
            require(self.actual.load()==l,'transition durable mirror mismatch')
            self.bridge._adopt(l,l.task.phase)
        return l

class Runtime(TradeRuntime):
    """Only override preflight hook; original runtime owns prepare/claim/observe."""
    def __init__(self,bridge,reader,store,**kwargs):
        self.bridge=bridge;self.actual_reader=reader
        super().__init__(self,store,**kwargs)
    def evidence(self,preview):return self.actual_reader.evidence(preview)
    def _evidence(self,order,fixture,age,operation):
        e,wall=super()._evidence(order,fixture,age,operation)
        self.bridge.preflight(e,wall,operation)
        return e,wall
    def post(self,baseline):
        result=self.actual_reader.post(baseline)
        if result is not None:
            self.bridge.postflight(result,baseline,self.clock())
        return result

class Bridge:
    """One existing owned route checkpoint; never constructs, migrates or resumes registry.

    The pre-trade route generation is pinned while PREPARED/ISSUED/WAITING live
    durably in its reserved ledger. Pending RouteTask fields are mirrors only.
    After one actual committed receipt, publish next route checkpoint and advance
    registry CAS. A crash between those writes leaves mismatched generations.
    Only injected callbacks are supported; no game/input binding here.
    """
    def __init__(self,route,registry,owner,revision,reader,*,read_before_batch,context,
                 dialog_verifier,foreground_verifier,clock):
        require(type(route) is RouteTask and type(registry) is Registry and type(owner) is Owner
                and route.enable_trade and route.phase==Phase.TRADE_READY and route.trade_task is None
                and route.station is not None and route.station.ready_for_next_stage
                and route.pending is None and route.started is not None and route.cursor is not None,
                'exact ready owned route required')
        require(callable(read_before_batch) and callable(context),'independent route evidence required')
        self.route=route;self.registry=registry;self.owner=owner;self.revision=revision
        self.path=registry.root/'route-checkpoint.json'
        self.base=checkpoint_bytes(route,revision);self.base_digest=digest(self.base)
        self.index=route.index;self.order=initial_order(route);self.origin_cursor=route.cursor
        require((self.order.system,self.order.station,self.order.market)==
                (route.station.target.system.name,route.station.target.station,route.station.market),
                'route trade stage is not exact completed station')
        self.before_balance=route._last_resources.balance
        self.read_before_batch=read_before_batch;self.context=context
        self.expected=self.base;self.ledger=None;self.pre=None;self.post=None
        self.terminal=False;self.callback_entered=False;self.mutex=threading.Lock()
        self.store=registry.store(owner,'order-'+str(self.index)+'-'+self.base_digest+'.json',
                                  revision,self.base_digest)
        self.runtime=Runtime(self,reader,MirrorStore(self,self.store),dialog_verifier=dialog_verifier,
                             foreground_verifier=foreground_verifier,clock=clock)
        self._pinned(initial=True)

    def _pinned(self,initial=False):
        require(stable_bytes(self.path)==self.base and checkpoint_bytes(self.route,self.revision)==self.expected,
                'route checkpoint CAS/route state changed')
        reg=self.registry
        with reg._lease():
            s=reg._read();reg._check(s);r=reg._owner(s,self.owner)
            require((r['task_digest'],r['checkpoint_revision'],r['checkpoint_digest'])==
                    (self.route.task.digest,self.revision,self.base_digest) and s['review'] is None,
                    'route manifest generation changed')
            if initial or self.ledger is None:
                require(s['active'] is None and r['last_reserved_revision']<self.revision,
                        'previous transaction unresolved or generation consumed')
            elif self.ledger is not None:
                t=self.ledger.task
                require(s['active']=={'filename':self.store.name,'order_id':t.order.order_id,'token':t.token}
                        and self.store.inner.load()==self.ledger,'pending durable ledger changed')

    def _guard(self,fn):
        require(self.mutex.acquire(blocking=False),'route bridge operation already active')
        try:
            require(not self.terminal,'route bridge terminal; reconcile, never replay')
            self._pinned()
            return fn()
        except BaseException as exc:
            self.terminal=True
            # A second not-yet-reserved bridge must not stop another owner of
            # the same in-process route object. It is itself terminal.
            if self.ledger is not None or checkpoint_bytes(self.route,self.revision)==self.expected:
                self.route.stop('trade bridge stopped: '+str(exc),uncertain=True)
            raise
        finally:self.mutex.release()

    def _context(self,status,wall):
        c=self.context()
        a=self.route
        require(type(c) is Context and type(wall) in (float,int) and math.isfinite(wall)
                and (a.last_wall is None or wall>=a.last_wall)
                and a._time(c.now) and a._trade_context(status,c.resources,c.now,c.foreground),
                'route context not verified')
        a.last_wall=wall
        return c

    def preflight(self,e,wall,operation):
        a=self.route
        require(type(e) is trade.Evidence and a.index==self.index
                and a.station.ready_for_next_stage and initial_order(a)==self.order,
                'exact route order/context required')
        c=self._context(e.status_json,wall)
        batch=self.read_before_batch(self.origin_cursor)
        require(type(batch) is Batch and not batch.capped and not batch.pending_line,'incomplete route preflight journal')
        _contiguous(self.origin_cursor,batch)
        require(batch.cursor==e.cursor and batch.cursor.file==self.origin_cursor.file
                and e.market_record in batch.records and c.resources.balance==self.before_balance
                and not any(rec.data.get('event') in FORBIDDEN or 'Cost' in rec.data for rec in batch.records),
                'route market/baseline/balance changed')
        d=e.dock_record
        require((d.file,d.sequence)==(a.station._docked_cursor.generation,a.station._docked_cursor.sequence)
                and d.data==a.station._docked_record and e.context.ship_id==a.loadout.ship_id,
                'route dock/ship mismatch')
        if operation=='submit':
            require(self.ledger is not None and self.ledger.task.phase in (trade.Phase.PREPARED,trade.Phase.ISSUED)
                    and e.cursor==self.ledger.task.baseline and e.context==self.ledger.task.context,
                    'prepared route baseline mismatch')
        else:require(operation=='prepare' and self.ledger is None,'unexpected runtime preflight')
        self.pre=deepcopy(e)

    def postflight(self,result,baseline,wall):
        require(type(result) is tuple and len(result)==3,'malformed runtime post evidence')
        batch,status,cargo=result
        require(type(batch) is Batch and baseline==self.ledger.task.baseline,
                'post baseline mismatch')
        self.post=None
        if batch.capped or batch.pending_line:return # Runtime cannot commit this.
        _contiguous(baseline,batch)
        require(batch.cursor.file==baseline.file
                and not any(rec.data.get('event') in POST_FORBIDDEN or 'Cost' in rec.data for rec in batch.records),
                'intervening route transaction')
        self._context(status,wall)
        self.post=deepcopy(result)

    def _adopt(self,l,phase):
        require(type(l) is Ledger and type(l.task) is trade.Task and l.task.order==self.order
                and l.task.phase==phase and self.pre is not None
                and l.task.baseline==self.pre.cursor and l.task.context==self.pre.context,
                'durable trade task mismatched')
        t=l.task;prev=self.ledger.task if self.ledger else None
        if phase==trade.Phase.PREPARED:
            require(prev is None and t.revision==0 and l.consumed_tokens==() and l.seen_events==()
                    and trade.issued_integrity(t)==t.token,'invalid durable prepared task')
        else:
            require(prev is not None and t.token==prev.token and t.revision==prev.revision+1
                    and t.prepared_at==prev.prepared_at and t.deadline==prev.deadline
                    and t.max_age==prev.max_age and t.preview_age==prev.preview_age
                    and t.max_polls==prev.max_polls
                    and t.unit_price==prev.unit_price and l.consumed_tokens==(t.token,)
                    and trade.issued_integrity(t)==t.issued_integrity,
                    'invalid durable issuance/transition')
            require((prev.phase==trade.Phase.PREPARED and phase==trade.Phase.ISSUED)
                    or (prev.phase in (trade.Phase.ISSUED,trade.Phase.WAITING)
                        and phase in (trade.Phase.WAITING,trade.Phase.COMMITTED,trade.Phase.BLOCKED)),
                    'unexpected durable phase transition')
            require((phase==trade.Phase.COMMITTED)==bool(t.event_id)
                    and l.seen_events==((t.event_id,) if phase==trade.Phase.COMMITTED else ()),
                    'invalid durable receipt history')
        self.ledger=deepcopy(l)
        a=self.route;a.trade_task=deepcopy(t);a.cursor=t.baseline;a.phase=Phase.TRADE_PENDING
        if phase!=trade.Phase.PREPARED:a._trade_tokens.add(t.token)
        self.expected=checkpoint_bytes(a,self.revision)

    def prepare(self,fixture):
        def run():
            require(self.ledger is None,'trade already prepared')
            l=self.runtime.prepare(self.order,fixture,max_age=self.route.task.max_age)
            require(self.store.load()==l==self.ledger and l.task.phase==trade.Phase.PREPARED,'prepared durable checkpoint mismatch')
            return deepcopy(l)
        return self._guard(run)

    def submit_once(self,fixture,fake_callback):
        def run():
            require(self.ledger is not None and self.ledger.task.phase==trade.Phase.PREPARED
                    and callable(fake_callback) and not self.callback_entered,'single prepared submission required')
            def deliver(permit):
                l=self.store.load()
                # Repeat actual independent evidence after durable issuance, before callback.
                e,wall=self.runtime._evidence(self.order,fixture,l.task.preview_age,'submit')
                require(l==self.ledger and l.task.phase==trade.Phase.ISSUED,
                        'durable issuance mirror changed')
                t=l.task
                plan,unit=trade.validate_evidence(self.order,e,wall,t.max_age,t.preview_age)
                require(unit==t.unit_price and plan.before.market==t.plan.before.market
                        and plan.before.capacity==t.plan.before.capacity
                        and plan.before.credits==t.plan.before.credits
                        and plan.before.cargo==t.plan.before.cargo and wall<=t.deadline,
                        'post-issuance account/market/cargo snapshot changed')
                require((permit.order_id,permit.token,permit.side,permit.commodity,permit.market,
                         permit.amount,permit.unit_price,permit.total)==(t.order.order_id,t.token,t.order.side,
                         t.order.commodity,t.order.market,t.order.amount,t.unit_price,t.unit_price*t.order.amount),
                        'permit does not match exact durable issued task')
                self._pinned()
                now=self.runtime.clock()
                fixture_check(fixture,now,t.preview_age)
                check_foreground(fixture,self.runtime.foreground_verifier,now)
                self._context(self.pre.status_json,now)
                require(0<=now-wall<=min(t.preview_age,.5) and now<=t.deadline,
                        'post-issuance preflight stale before callback')
                self.callback_entered=True
                fake_callback(permit)
            l=self.runtime.submit_once(fixture,deliver)
            if l.task.phase==trade.Phase.BLOCKED:
                require(self.store.load()==l==self.ledger,'blocked ledger mirror mismatch')
                self.terminal=True;self.route.stop('runtime blocked before callback',uncertain=True)
                return deepcopy(l)
            require(self.callback_entered and l==self.ledger and l.task.phase==trade.Phase.ISSUED,
                    'runtime issuance not proven')
            return deepcopy(l)
        return self._guard(run)

    def observe_once(self):
        def run():
            require(self.ledger is not None and self.ledger.task.phase in (trade.Phase.ISSUED,trade.Phase.WAITING)
                    and self.callback_entered,'no issued route trade')
            self.post=None
            c=self.context()
            require(type(c) is Context and c.foreground is True and self.route._time(c.now),
                    'route observation scope expired')
            l=self.runtime.observe_once()
            if l.task.phase==trade.Phase.COMMITTED:
                self._commit(l)
            elif l.task.phase in (trade.Phase.WAITING,trade.Phase.BLOCKED):
                require(self.store.load()==l==self.ledger,'observed ledger mismatch')
                if l.task.phase==trade.Phase.BLOCKED:
                    self.terminal=True;self.route.stop(l.task.detail,uncertain=True)
            else:raise Rejected('unexpected runtime observation phase')
            return deepcopy(l)
        return self._guard(run)

    def _commit(self,l):
        a=self.route;old=self.ledger.task
        require(type(l) is Ledger and l.task.phase==trade.Phase.COMMITTED and self.post is not None,
                'missing exact committed observation')
        batch,status,cargo=self.post;t=l.task
        require(t.token==old.token and t.order==self.order and t.actual_quantity==self.order.amount
                and t.event_id not in a._trade_event_ids and l.seen_events==(t.event_id,),
                'committed task does not match route order')
        matches=[r for r in batch.records if r.identity==t.event_id]
        require(len(matches)==1,'exact journal receipt missing')
        d=matches[0].data
        require(d['event']==('MarketBuy' if self.order.side=='buy' else 'MarketSell')
                and d['MarketID']==self.order.market and item_name(d['Type'])==self.order.commodity
                and d['Count']==self.order.amount,'exact journal receipt mismatch')
        # RegistryTradeStore.load deliberately refuses committed orders (not active).
        reg=self.registry
        with reg._lease():
            s=reg._read();reg._check(s);r=reg._owner(s,self.owner)
            require(s['active'] is None and s['review'] is None and
                    (r['checkpoint_revision'],r['checkpoint_digest'],r['last_reserved_revision'])==
                    (self.revision,self.base_digest,self.revision) and
                    self.store.inner.load()==l and stable_bytes(self.path)==self.base,
                    'route commit CAS or durable receipt mismatch')
            self._adopt(l,trade.Phase.COMMITTED)
            next_route=deepcopy(a)
            next_route.trade_commits.append({'index':self.index,'task':asdict(t),'cursor':asdict(batch.cursor)})
            next_route._trade_event_ids.add(t.event_id);next_route.cursor=batch.cursor;next_route.trade_task=None;next_route.index+=1;next_route._next_stage()
            new=checkpoint_bytes(next_route,self.revision+1)
            tmp=None
            try:
                with tempfile.NamedTemporaryFile(dir=reg.root,delete=False) as f:
                    tmp=Path(f.name);f.write(new);f.flush();os.fsync(f.fileno())
                require(stable_bytes(self.path)==self.base,'route checkpoint changed before replacement')
                os.replace(tmp,self.path)
            finally:
                if tmp is not None and tmp.exists():tmp.unlink()
        # Separate existing manifest CAS: any crash/mismatch is terminal, no auto resume.
        reg.advance_route(self.owner,self.revision,self.base_digest,self.revision+1,digest(new))
        a.__dict__.update(next_route.__dict__)
        self.terminal=True
