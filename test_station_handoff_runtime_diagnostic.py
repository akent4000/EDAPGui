"""Exact current source AST exercises, fake observations, fake clock, no live game."""
import ast,types,unittest
from pathlib import Path
from station_handoff_runtime_diagnostic import classify,tod
ROOT=Path(__file__).resolve().parent
ACTUAL='''00:23:13.288 INFO     Starting ED Autopilot V1.9.4.
03:34:05.321 INFO     Realtime smooth: lease stopped
03:34:05.341 INFO     Local station alignment stopped: Status.json changed while reading; after release: align ; no automatic retry
'''

class FakeClock:
    def __init__(self):self.t=0.;self.calls=[]
    def monotonic(self):return self.t
    def sleep(self,s):self.calls.append(s);self.t+=s

def status(kind,reason=''):return types.SimpleNamespace(kind=kind,reason=reason)

def find_method(tree,name):
    return next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name==name)

def compile_func(source,name,scope):
    tree=ast.parse(source.read_text(encoding='utf-8-sig'));node=find_method(tree,name)
    # The production nested function now records telemetry in its genuine
    # lexical release_probe cell. Preserve the exact body in a fake enclosing
    # closure rather than deleting the nonlocal declaration.
    if name=='finish_station' and any(isinstance(n,ast.Nonlocal) and 'release_probe' in n.names for n in ast.walk(node)):
        outer=ast.parse('def _outer():\n    release_probe=None\n    return finish_station\n').body[0]
        outer.body.insert(1,node)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[outer],type_ignores=[])),str(source),'exec',flags=0x1000000),scope)
        scope[name]=scope.pop('_outer')()
    else:
        exec(compile(ast.Module(body=[node],type_ignores=[]),str(source),'exec',flags=0x1000000),scope)
    return scope[name]

class DiagnosticTests(unittest.TestCase):
    def test_exact_saved_log_source_newer(self):
        d=classify(ACTUAL,source_local_mtime_tod=tod('00:27:30.000'));self.assertEqual(d.kind,'loaded_version_mismatch_likely');self.assertAlmostEqual(d.post_release_seconds,.020,places=6);self.assertFalse(d.auto_restart);self.assertFalse(d.authorizes_input)
    def test_no_provenance_no_version_conclusion(self):self.assertEqual(classify(ACTUAL,source_local_mtime_tod=tod('00:20:00.000')).kind,'quick_probe_signature_unexplained')
    def test_current_timeout_distinct(self):
        log=ACTUAL.replace('03:34:05.341','03:34:09.341').replace('align ;','align native SCA not observed during bounded post-release reconciliation;');self.assertEqual(classify(log,source_local_mtime_tod=tod('00:27:30.000')).kind,'bounded_probe_no_handoff')
    def test_no_incomplete_signature(self):self.assertEqual(classify('',source_local_mtime_tod=0).kind,'insufficient_log_evidence')

class ExactSourceTests(unittest.TestCase):
    def run_finish(self,status_supplier,*,guard_kind='transient',foreground=lambda:True):
        clock=FakeClock();history=[];checks=[];logs=[]
        class Lease:
            def close(self):history.append('released')
        class Self:
            _rt_native_sca_handoff=False
            def ap_ckb(self,kind,msg):logs.append(msg)
        worker=Self()
        def read(*a,**k):
            self.assertEqual(history[0],'released');checks.append(clock.t);return status_supplier(clock.t)
        def confirm(*a,**k):
            self.assertEqual(history[0],'released');return status('native_sca_handoff','exact current proof verified')
        probe=compile_func(ROOT/'station_align_evidence.py','station_handoff_probe',{'StationStatus':status,'station_status_state':read,'_confirm_delayed_handoff':confirm,'time':types.SimpleNamespace(monotonic=clock.monotonic,sleep=clock.sleep)})
        inputs=[]
        def instrumented(*a,**kw):
            self.assertEqual(history[0],'released');inputs.append((kw['max_wait'],kw['await_activation']));return probe(*a,**kw)
        scope={'station_guard_failure':status(guard_kind,'Status.json changed while reading'),'local_station':True,'local_directory':None,'local_proof':object(),'local_active':foreground,'station_handoff_probe':instrumented,'self':worker,'clock':clock}
        fn=compile_func(ROOT/'ED_AP.py','finish_station',scope);result=fn('lease stopped',Lease())
        return result,worker,clock,inputs,history,checks,logs
    def test_transient_recovered_align_waits_full_four_seconds_no_restart(self):
        r,w,c,inputs,h,checks,logs=self.run_finish(lambda t:status('align'));self.assertFalse(r);self.assertFalse(w._rt_native_sca_handoff);self.assertEqual(inputs,[(4.,True)]);self.assertAlmostEqual(c.t,4.);self.assertEqual(h,['released']);self.assertIn('native SCA not observed during bounded post-release reconciliation',logs[-1]);self.assertIn('no automatic retry',logs[-1]);self.assertGreater(len(checks),30)
    def test_transient_native_sca_observation_only(self):
        r,w,c,inputs,h,checks,logs=self.run_finish(lambda t:status('native_sca_handoff') if t>=2. else status('align'));self.assertTrue(r);self.assertTrue(w._rt_native_sca_handoff);self.assertGreaterEqual(c.t,2.);self.assertLess(c.t,2.2);self.assertEqual(h,['released']);self.assertEqual(inputs,[(4.,True)])
    def test_transient_then_blocked_ends_immediately(self):
        r,w,c,inputs,h,checks,logs=self.run_finish(lambda t:status('blocked','target changed') if t>=.1 else status('align'));self.assertFalse(r);self.assertFalse(w._rt_native_sca_handoff);self.assertLess(c.t,.2);self.assertIn('target changed',logs[-1])
    def test_nontransient_quick_probe_matches_old_shape(self):
        r,w,c,inputs,h,checks,logs=self.run_finish(lambda t:status('align'),guard_kind='blocked');self.assertFalse(r);self.assertEqual(inputs,[(.25,False)]);self.assertEqual(c.t,0.);self.assertIn('after release: align ; no automatic retry',logs[-1])
if __name__=='__main__':unittest.main()
