"""Renewable, bounded key leases for the Elite Dangerous game. No game discovery."""
from threading import RLock, Event, Thread
from time import monotonic
from alignment_key_adapter import KEYS

class KeyLeases:
    """Keep matching directions held across fresh frames; expire unrenewed keys."""
    def __init__(self, keys, guard, clock=monotonic, max_lease=.35):
        self.keys=keys;self.guard=guard;self.clock=clock;self.max_lease=max_lease
        self.lock=RLock();self.held={};self.closed=False

    def _release(self,name):
        if name in self.held:
            self.keys.send(name,state=0,repeat_delay=.005)
            self.held.pop(name,None)

    def _release_all(self):
        errors=[]
        for name in tuple(self.held):
            try:self._release(name)
            except Exception as exc:errors.append(exc)
        if errors:raise errors[0]

    def expire(self):
        with self.lock:
            if self.closed or not self.guard():
                self.closed=True
                self._release_all()
                return False
            now=self.clock()
            for name in tuple(self.held):
                if now>=self.held[name]:self._release(name)
            return True

    def update(self,pulses):
        with self.lock:
            if self.closed or not self.guard():
                self.close();return False
            if getattr(self.keys,'activate_window',True) or len(pulses)>3 or len({p.axis for p in pulses})!=len(pulses):
                self.close();return False
            plan={};codes=set()
            for p in pulses:
                name=KEYS.get((p.axis,p.sign));binding=self.keys.keys.get(name)
                if not binding or binding.get('mods') or binding.get('hold') or not (.04<=p.duration<=self.max_lease) or binding['key'] in codes:
                    self.close();return False
                plan[name]=p.duration;codes.add(binding['key'])
            for name in tuple(self.held):
                if name not in plan or self.clock()>=self.held[name]: self._release(name)
            try:
                for name,duration in plan.items():
                    if not self.guard():self.close();return False
                    deadline=self.clock()+duration
                    if name in self.held:
                        self.held[name]=deadline
                    else:
                        self.held[name]=deadline
                        self.keys.send(name,state=1,repeat_delay=.005)
                return True
            except BaseException:
                self.close();raise

    def close(self):
        with self.lock:
            self.closed=True
            self._release_all()

class LeaseWatchdog:
    def __init__(self,leases):
        self.leases=leases;self.stop=Event();self.error=None
        self.thread=Thread(target=self._run,name='EDAP-key-lease-watchdog',daemon=True)
    def _run(self):
        try:
            while not self.stop.wait(.01):
                if not self.leases.expire():break
        except BaseException as exc:
            self.error=exc
            try:self.leases.close()
            except Exception:pass
    def __enter__(self):self.thread.start();return self.leases
    def __exit__(self,typ,value,tb):
        self.stop.set()
        try:self.leases.close()
        finally:self.thread.join(.5)
