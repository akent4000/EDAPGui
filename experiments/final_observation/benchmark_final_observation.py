"""Offline-only synthetic real-clock timing. Not a real capture/game benchmark."""
import time,statistics
from final_observation import FinalCapture
from test_final_observation import FinalTests,image
from route_single_claim_candidate import Context
from test_route_task_orchestrator import rs
from trade_task_runtime import ScreenshotFixture,ForegroundProof
from dedicated_route_fence import Evidence
from trade_task_orchestrator import Phase

def sample():
    t=FinalTests();t.setUp()
    try:
        c=t.case
        start=time.monotonic();m=c.now;w=c.clock
        mono=lambda:m+time.monotonic()-start
        wall=lambda:w+time.monotonic()-start
        t.co.clock=mono;t.co.evidence_reader=lambda:Evidence(t.scope,mono(),True,True,True,False,False,True)
        t.bridge.runtime.clock=wall;t.bridge.runtime.foreground_verifier=lambda:ForegroundProof(12,'EliteDangerous64.exe',True,wall())
        t.bridge.context=lambda:Context(rs(mono(),c.status['Fuel']['FuelMain'],c.status['Balance']),mono(),True)
        t.gate.mono=mono;t.gate.wall=wall
        def provider():
            t.capture_calls+=1
            if t.bridge.store.inner.load().task.phase!=Phase.ISSUED:raise RuntimeError('not issued')
            a=mono();b=wall()
            f=ScreenshotFixture(image(outside=40),b,12,200,100)
            return FinalCapture('a'*32,f,t.scope,t.window,t.window,t.profile.profile_id,a,mono(),b,wall())
        t.gate.capture_provider=provider
        elapsed=[]
        def sink(edge,revoked):
            return edge(lambda:elapsed.append(mono()-t.gate.issue_mono))
        try:
            t.prepare();t.submit(sink)
            return {'edge_ms':round(elapsed[0]*1000,3),'sent_fake':True}
        except Exception as exc:
            return {'sent_fake':False,'elapsed_ms':round((mono()-t.gate.issue_mono)*1000,3) if t.gate.issue_mono is not None else None,
                    'reason':str(exc)}
    finally:t.tearDown()

if __name__=='__main__':
    data=[sample() for _ in range(5)]
    print(data)
    good=[s['edge_ms'] for s in data if s['sent_fake']]
    if good:print('fake_edge_ms min/median/max',min(good),statistics.median(good),max(good))
