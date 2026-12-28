"""Read-only generator: isolated copies and exact review-only patch."""
from pathlib import Path
import ast,difflib,os
ROOT=Path(os.environ.get('EDAP_SOURCE_ROOT',Path.cwd())).resolve()
OUT=Path(__file__).resolve().parent
if OUT==ROOT: raise SystemExit("Refusing to overwrite source checkout")
def r(s,a,b):
    assert s.count(a)==1,a
    return s.replace(a,b,1)
def bridge(s):
    s=r(s,"        l=self.actual.cas(expected,task)\n        if l.task.phase!=trade.Phase.COMMITTED:",
        """        l=self.actual.cas(expected,task)
        if l.task.phase==trade.Phase.ISSUED and self.bridge.final_observation is not None:
            # Actual durable CAS returned; start hard deadline BEFORE readback.
            self.bridge.final_observation.note_issued(l)
        if l.task.phase!=trade.Phase.COMMITTED:""")
    s=r(s,"                 dialog_verifier,foreground_verifier,clock):","                 dialog_verifier,foreground_verifier,clock,final_observation=None):")
    s=r(s,"        self.route=route;self.registry=registry;self.owner=owner;self.revision=revision",
        """        from final_observation import FinalObservationGate
        require(final_observation is None or (type(final_observation) is FinalObservationGate
                and final_observation.owner==owner and final_observation.scope.ship_id==route.loadout.ship_id),
                'invalid final observation owner/scope')
        self.final_observation=final_observation
        self.route=route;self.registry=registry;self.owner=owner;self.revision=revision""")
    s=r(s,"""                # Repeat actual independent evidence after durable issuance, before callback.
                e,wall=self.runtime._evidence(self.order,fixture,l.task.preview_age,'submit')""",
        """                # Historical no-gate path remains offline compatibility only.
                # Configured gate MUST acquire a distinct new image after ISSUED.
                final=self.final_observation
                observed_fixture=fixture if final is None else final.observe(fixture,self.pre.preview)
                e,wall=self.runtime._evidence(self.order,observed_fixture,l.task.preview_age,'submit')""")
    s=r(s,"""                self._pinned()
                now=self.runtime.clock()
                fixture_check(fixture,now,t.preview_age)
                check_foreground(fixture,self.runtime.foreground_verifier,now)""",
        """                if final is not None:final.bind_context(e,wall)
                self._pinned()
                now=self.runtime.clock()
                fixture_check(observed_fixture,now,t.preview_age)
                check_foreground(observed_fixture,self.runtime.foreground_verifier,now)""")
    s=r(s,"""                self.callback_entered=True
                fake_callback(permit)""",
        """                if final is not None:final.check(self,permit,final.scope,self.owner)
                self.callback_entered=True
                fake_callback(permit)
                if final is not None:require(final.consumed,'final one-shot edge not consumed; uncertain')""")
    return s
def fence(s):
    s=r(s,"            def edge():","            def edge(fake_action=None):")
    s=r(s,"""                    'issued trade proof or deadline expired')
        require(not self.revoked.is_set()""",
        """                    'issued trade proof or deadline expired')
            if bridge.final_observation is not None:
                bridge.final_observation.check(bridge,permit,self.scope,self.owner)
        require(not self.revoked.is_set()""")
    s=r(s,"""                require(0<=self.last_now-opened<=.25,'dedicated edge callback expired')
                self.edge_used.add(permit.token)""",
        """                require(0<=self.last_now-opened<=.25,'dedicated edge callback expired')
                if bridge.final_observation is not None:
                    require(callable(fake_action),'final edge must invoke synchronous fake action, not issue detached bool')
                    bridge.final_observation.consume(bridge,permit,self.scope,self.owner)
                    self.edge_used.add(permit.token)
                    return fake_action()
                require(fake_action is None,'unexpected historical fake edge action')
                self.edge_used.add(permit.token)""")
    s=r(s,"""        if first:
            require(self.bridge is None,'one bridge per dedicated stage harness')""",
        """        if bridge.final_observation is not None:
            require(bridge.final_observation.scope==self.scope
                    and bridge.final_observation.owner==self.owner,'final observation scope/owner mismatch')
        if first:
            require(self.bridge is None,'one bridge per dedicated stage harness')""")
    return s
if __name__=='__main__':
    diff=[]
    for name,fn in [('route_single_claim_candidate.py',bridge),('dedicated_route_fence.py',fence)]:
        src=(ROOT/name).read_text(encoding='utf-8-sig');new=fn(src);ast.parse(new)
        (OUT/name).write_text(new,encoding='utf-8',newline='\n')
        diff.extend(difflib.unified_diff(src.splitlines(keepends=True),new.splitlines(keepends=True),'a/'+name,'b/'+name))
    (OUT/'final_observation.patch').write_text(''.join(diff),encoding='utf-8',newline='\n')
