import ast,contextlib,json,tempfile,threading,unittest,types,sys
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
from dedicated_route_fence import Fence,DedicatedCoordinator,Scope,Evidence,Quiescence,Rejected
from trade_task_orchestrator import Phase
import test_route_single_claim_candidate as bridge_tests
from build_denial_patch import ROOT,files,transform

class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.case=bridge_tests.BridgeTests();self.case.setUp()
        self.root=self.case.root/'fence';self.root.mkdir()
        self.f=Fence(self.root);self.f.mode.write_text('{"version":1,"mode":"legacy"}')
        self.scope=Scope(self.case.e.cursor.file+':0:1',12,34,self.case.a.loadout.ship_id)
        self.good=Evidence(self.scope,self.case.now,True,True,True,False,False,True)
        self.q=Quiescence(True,True,True,True,True)
        self.edges=[]
    def tearDown(self):self.case.tearDown()
    def arm(self,**changes):
        args=dict(fence=self.f,registry=self.case.reg,owner=self.case.owner,scope=self.scope,
                  quiescence=self.q,evidence_reader=lambda:replace(self.good,checked_mono=self.case.now),
                  clock=lambda:self.case.now)
        args.update(changes)
        return DedicatedCoordinator.arm(**args)
    def fake(self,edge,revoked):
        self.assertFalse(revoked.is_set());self.assertTrue(edge());self.edges.append('one')
        with self.assertRaises(Rejected):edge()
        return True
    def prepare(self):
        co=self.arm();co.prepare_fake(self.case.bridge,self.case.shot());return co
    def test_absence_corrupt_and_unknown_fail_closed(self):
        self.f.mode.unlink()
        for v in (None,'not json','{"version":1,"mode":"anything"}','{"version":true,"mode":"legacy"}'):
            if v is not None:self.f.mode.write_text(v)
            self.assertFalse(self.f.status()['legacy_allowed'])
            with self.assertRaises((Rejected,OSError)):self.f.require_legacy()
            with self.assertRaises((Rejected,OSError)):self.arm()
    def test_legacy_edge_excludes_arm_until_released(self):
        with self.f.legacy_edge():
            with self.assertRaises(Rejected):self.arm()
        self.arm()
        self.assertFalse(self.f.status()['legacy_allowed'])
        with self.assertRaises(Rejected):
            with self.f.legacy_edge():self.fail('legacy edge executed')
    def test_quiescence_and_owner_required(self):
        with self.assertRaises(Rejected):self.arm(quiescence=replace(self.q,held_keys_released=False))
        with self.assertRaises(Rejected):self.arm(owner=replace(self.case.owner,nonce='wrong'))
        self.assertEqual(self.f.status()['mode'],'legacy')
    def test_registry_owner_epoch_restart_denied(self):
        from route_registry_candidate import Registry
        self.arm()
        with self.assertRaises(Rejected):self.arm()
        with self.assertRaises(Rejected):DedicatedCoordinator(self.f,self.case.reg,self.case.owner)
        with self.assertRaises(Rejected):self.arm(registry=Registry(self.case.root))
        self.assertFalse(self.f.status()['dedicated_authorized'])
    def test_actual_bridge_fake_transaction(self):
        co=self.prepare();b=self.case.bridge
        l=co.submit_fake(b,self.case.shot(),self.fake)
        self.assertEqual(l.task.phase,Phase.ISSUED);self.assertEqual(self.edges,['one'])
        self.case.receipt();c=co.observe_fake(b)
        self.assertEqual(c.task.phase,Phase.COMMITTED)
        with self.assertRaises(Rejected):co.submit_fake(b,self.case.shot(),self.fake)
        self.assertEqual(self.edges,['one']);self.assertEqual(self.f.status()['mode'],'revoked')
    def test_manual_takeover_before_edge(self):
        co=self.prepare()
        def sink(edge,revoked):
            co.manual_takeover();self.assertTrue(revoked.is_set())
            edge()
        with self.assertRaises(Rejected):co.submit_fake(self.case.bridge,self.case.shot(),sink)
        self.assertEqual(self.edges,[]);self.assertEqual(self.f.status()['mode'],'revoked')
        self.assertEqual(self.case.bridge.store.inner.load().task.phase,Phase.ISSUED)
    def test_other_process_revocation_before_edge(self):
        co=self.prepare()
        def sink(edge,revoked):
            Fence(self.root).revoke();edge()
        with self.assertRaises(Rejected):co.submit_fake(self.case.bridge,self.case.shot(),sink)
        self.assertTrue(co.revoked.is_set());self.assertEqual(self.edges,[])
    def test_scope_and_manual_override_mismatch(self):
        co=self.prepare();self.good=replace(self.good,scope=replace(self.scope,pid=999))
        with self.assertRaises(Rejected):co.submit_fake(self.case.bridge,self.case.shot(),self.fake)
        self.assertEqual(self.case.bridge.store.inner.load().task.phase,Phase.PREPARED)
        self.assertEqual(self.edges,[])
    def test_stale_evidence_prevents_arm(self):
        with self.assertRaises(Rejected):self.arm(evidence_reader=lambda:replace(self.good,checked_mono=self.case.now-1))
        self.assertEqual(self.f.status()['mode'],'legacy')
    def test_no_saved_edge_replay(self):
        co=self.prepare();saved=[]
        def sink(edge,revoked):
            saved.append(edge);self.assertTrue(edge());self.edges.append('one')
        co.submit_fake(self.case.bridge,self.case.shot(),sink)
        with self.assertRaises(Rejected):saved[0]()
        self.assertEqual(self.edges,['one'])
    def test_foreign_thread_edge_denied(self):
        co=self.prepare();rejections=[]
        def sink(edge,revoked):
            def worker():
                try:edge()
                except Rejected:rejections.append(True)
            t=threading.Thread(target=worker);t.start();t.join()
            self.assertTrue(edge())
        co.submit_fake(self.case.bridge,self.case.shot(),sink)
        self.assertEqual(rejections,[True])
    def test_fake_callback_failure_no_retry(self):
        co=self.prepare()
        def sink(edge,revoked):
            self.assertTrue(edge());self.edges.append('one');raise RuntimeError('fake uncertain')
        with self.assertRaises(Rejected):co.submit_fake(self.case.bridge,self.case.shot(),sink)
        with self.assertRaises(Rejected):co.submit_fake(self.case.bridge,self.case.shot(),self.fake)
        self.assertEqual(self.edges,['one']);self.assertEqual(self.f.status()['mode'],'revoked')
    def test_foreign_bridge_refused(self):
        co=self.prepare()
        with self.assertRaises(Rejected):co.submit_fake(object(),self.case.shot(),self.fake)
        self.assertEqual(self.edges,[])
    def test_marker_mutation_denies(self):
        co=self.prepare();self.f.mode.write_text('{"version":1,"mode":"legacy"}')
        self.assertFalse(self.f.status()['legacy_allowed'])
        with self.assertRaises(Rejected):co.submit_fake(self.case.bridge,self.case.shot(),self.fake)
        self.assertFalse(self.f.status()['legacy_allowed']);self.assertEqual(self.edges,[])

    def test_interrupted_arm_latch_blocks_legacy(self):
        with patch('dedicated_route_fence.os.replace',side_effect=RuntimeError('synthetic crash before mode publish')):
            with self.assertRaises(RuntimeError):self.arm()
        self.assertFalse(self.f.status()['legacy_allowed'])
        self.assertEqual(self.f.status()['mode'],'unknown')
        with self.assertRaises(Rejected):self.arm()
        with self.assertRaises(Rejected):
            with self.f.legacy_edge():self.fail('legacy edge executed')
    def test_wrong_journal_session_cannot_dispatch(self):
        self.scope=replace(self.scope,session_identity='WrongJournal.log:0:1')
        self.good=replace(self.good,scope=self.scope)
        co=self.prepare()
        with self.assertRaises(Rejected):co.submit_fake(self.case.bridge,self.case.shot(),self.fake)
        self.assertEqual(self.edges,[])
    def test_reentrant_operation_refused_without_second_claim(self):
        co=self.prepare()
        def sink(edge,revoked):
            with self.assertRaises(Rejected):co.observe_fake(self.case.bridge)
            self.assertTrue(edge());self.edges.append('one')
        co.submit_fake(self.case.bridge,self.case.shot(),sink)
        self.assertEqual(self.edges,['one'])

    def test_expired_edge_refused(self):
        co=self.prepare()
        def sink(edge,revoked):
            self.case.now+=.3
            edge()
        with self.assertRaises(Rejected):co.submit_fake(self.case.bridge,self.case.shot(),sink)
        self.assertEqual(self.edges,[])
    def test_manual_takeover_after_edge_uncertain(self):
        co=self.prepare()
        def sink(edge,revoked):
            self.assertTrue(edge());self.edges.append('one');co.manual_takeover()
        with self.assertRaises(Rejected):co.submit_fake(self.case.bridge,self.case.shot(),sink)
        self.assertTrue(self.case.bridge.terminal);self.assertEqual(self.edges,['one'])
        self.assertEqual(self.f.status()['mode'],'revoked')

class PatchTests(unittest.TestCase):
    def node(self,name,func):
        src=(ROOT/name).read_text(encoding='utf-8-sig')
        new=transform(name,src);tree=ast.parse(new)
        return next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name==func)
    def test_all_actual_sources_compile_without_importing(self):
        for name in files:
            src=(ROOT/name).read_text(encoding='utf-8-sig')
            compile(transform(name,src),name,'exec')
    def test_actual_legacy_edges_wrapped_before_raw_input(self):
        for name,fn in [('MousePt.py','do_click'),('Screen.py','set_focus_elite_window')]:
            n=self.node(name,fn);body=n.body[1:] if ast.get_docstring(n) is not None else n.body
            self.assertIsInstance(body[0],ast.ImportFrom)
            self.assertIsInstance(body[1],ast.With)
            self.assertEqual(ast.unparse(body[1].items[0].context_expr),'legacy_edge()')
        for fn,helper in [('PressKey','legacy_press'),('ReleaseKey','legacy_release')]:
            n=self.node('directinput.py',fn)
            self.assertEqual(n.body[0].names[0].name,helper)
            self.assertIsInstance(n.body[-1],ast.Return)
            self.assertEqual(n.body[-1].value.func.id,helper)
    def test_actual_cli_start_returns_denial_before_game_checks(self):
        n=self.node('EDAPGui.py','cli_start')
        code=compile(ast.Module(body=[n],type_ignores=[]),'offline_ast','exec')
        m=types.ModuleType('dedicated_route_fence');m.legacy_allowed=lambda:False
        ns={}
        with patch.dict(sys.modules,{'dedicated_route_fence':m}):
            exec(code,ns)
            self.assertEqual(ns['cli_start'](object(),'jump'),{'accepted':False,'reason':'dedicated_or_unknown_mode'})
    def test_actual_legacy_trade_entry_denies_before_any_access(self):
        n=self.node('EDWayPoint.py','execute_trade')
        code=compile(ast.Module(body=[n],type_ignores=[]),'offline_ast','exec')
        m=types.ModuleType('dedicated_route_fence')
        def deny():raise Rejected('legacy denied')
        m.require_legacy=deny;ns={}
        with patch.dict(sys.modules,{'dedicated_route_fence':m}):
            exec(code,ns)
            with self.assertRaisesRegex(Rejected,'legacy denied'):ns['execute_trade'](object(),object(),None)
    def test_actual_gui_stop_revokes_before_legacy_logic(self):
        n=self.node('EDAPGui.py','stop_all_assists')
        body=n.body;self.assertEqual(ast.unparse(body[1]),'manual_takeover()')
    def test_actual_status_unchanged(self):
        orig=ast.parse((ROOT/'EDAPGui.py').read_text(encoding='utf-8-sig'))
        old=next(n for n in ast.walk(orig) if isinstance(n,ast.FunctionDef) and n.name=='cli_status')
        self.assertEqual(ast.dump(old),ast.dump(self.node('EDAPGui.py','cli_status')))

class LegacyKeyTests(unittest.TestCase):
    def setUp(self):
        from dedicated_route_fence import LegacyKeys
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name);self.f=Fence(self.root)
        self.f.mode.write_text('{"version":1,"mode":"legacy"}')
        self.keys=LegacyKeys(self.f.legacy_edge);self.calls=[]
    def tearDown(self):self.temp.cleanup()
    def raw(self,kind,code,result=1):
        self.calls.append((kind,code));return result
    def down(self,key):return self.keys.press(key,lambda:self.raw('down',key))
    def up(self,key):return self.keys.release(key,lambda:self.raw('up',key))
    def test_confirmed_down_mode_missing_one_cleanup(self):
        self.assertTrue(self.down(30));self.f.mode.unlink()
        self.assertTrue(self.up(30));self.assertFalse(self.up(30));self.assertFalse(self.up(31))
        with self.assertRaises((Rejected,OSError)):self.down(31)
        self.assertEqual(self.calls,[('down',30),('up',30)]);self.assertTrue(self.keys.idle())
    def test_confirmed_down_revoke_cross_thread_cleanup_once(self):
        self.down(30);self.f.revoke();out=[]
        ts=[threading.Thread(target=lambda:out.append(self.up(30))) for _ in range(2)]
        for t in ts:t.start()
        for t in ts:t.join()
        self.assertCountEqual(out,[True,False])
        self.assertEqual(self.calls,[('down',30),('up',30)])
    def test_duplicate_down_and_legacy_unowned_up(self):
        self.assertTrue(self.up(31)) # old release_all_keys proactive behavior
        self.down(30)
        with self.assertRaises(Rejected):self.down(30)
        self.assertTrue(self.up(30));self.assertTrue(self.up(30))
        self.assertEqual(self.calls,[('up',31),('down',30),('up',30),('up',30)])
    def test_failed_down_zero_not_owned(self):
        with self.assertRaises(Rejected):self.keys.press(30,lambda:self.raw('down',30,0))
        self.f.revoke();self.assertFalse(self.up(30));self.assertTrue(self.keys.idle())
    def test_ambiguous_press_no_cleanup_grant(self):
        def fail():
            self.raw('down',30);raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):self.keys.press(30,fail)
        self.f.revoke();self.assertFalse(self.up(30))
        self.assertFalse(self.keys.idle());self.assertEqual(self.calls,[('down',30)])
    def test_failed_release_consumed_no_retry_even_legacy(self):
        self.down(30);self.f.revoke()
        def fail():
            self.raw('up',30);raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):self.keys.release(30,fail)
        self.assertFalse(self.up(30));self.assertFalse(self.keys.idle())
        self.assertEqual(self.calls,[('down',30),('up',30)])
    def test_fence_exit_failure_retains_confirmed_down(self):
        from dedicated_route_fence import LegacyKeys
        @contextlib.contextmanager
        def torn():
            yield
            raise OSError('synthetic fence cleanup failed')
        self.keys=LegacyKeys(torn)
        with self.assertRaises(OSError):self.down(30)
        self.assertTrue(self.up(30));self.assertEqual(self.calls,[('down',30),('up',30)])
    def test_interrupt_between_consume_and_release_preserves_uncertain(self):
        self.down(30);self.f.revoke()
        with patch.object(self.keys,'_send_release',side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):self.up(30)
        self.assertFalse(self.keys.idle());self.assertFalse(self.up(30))
        self.assertEqual(self.calls,[('down',30)])
    def test_release_all_attempts_continues_after_failure(self):
        from dedicated_route_fence import release_all_attempts
        out=[]
        def one(code):
            out.append(code)
            if code==1:raise RuntimeError('fake up failed')
        with self.assertRaises(RuntimeError):release_all_attempts([1,2,3],one)
        self.assertEqual(out,[1,2,3])
    def test_local_tracker_held_blocks_arm_even_attestation(self):
        c=bridge_tests.BridgeTests();c.setUp()
        try:
            self.down(30)
            scope=Scope(c.e.cursor.file+':0:1',12,34,c.a.loadout.ship_id)
            with patch('dedicated_route_fence._legacy_keys',self.keys):
                with self.assertRaises(Rejected):self.f.arm(c.reg,c.owner,scope,Quiescence(True,True,True,True,True))
            self.assertEqual(self.f.status()['mode'],'legacy')
            self.up(30)
        finally:c.tearDown()

class ActualCleanupPatchTests(unittest.TestCase):
    setUp=LegacyKeyTests.setUp
    tearDown=LegacyKeyTests.tearDown
    raw=LegacyKeyTests.raw
    down=LegacyKeyTests.down
    up=LegacyKeyTests.up
    def ast_function(self,filename,func,ns):
        src=(ROOT/filename).read_text(encoding='utf-8-sig')
        node=next(n for n in ast.walk(ast.parse(transform(filename,src))) if isinstance(n,ast.FunctionDef) and n.name==func)
        # no native module import or game input; isolated fake namespace.
        exec(compile(ast.Module(body=[node],type_ignores=[]),'offline_ast','exec'),ns)
        return ns[func]
    def test_actual_directinput_returns_count_and_exact_keyup(self):
        calls=[]
        class Raw:
            def SendInput(self,one,x,size):
                calls.append(x[1].ki);return 1
        ns={'ctypes':types.SimpleNamespace(c_ulong=lambda v:v,pointer=lambda v:v,sizeof=lambda x:1,
                 windll=types.SimpleNamespace(user32=Raw())), 'Input_I':types.SimpleNamespace,
                 'KeyBdInput':lambda *args:args,'Input':lambda *args:args}
        mod=types.ModuleType('dedicated_route_fence');mod.legacy_press=self.keys.press;mod.legacy_release=self.keys.release
        with patch.dict(sys.modules,{'dedicated_route_fence':mod}):
            press=self.ast_function('directinput.py','PressKey',ns);up=self.ast_function('directinput.py','ReleaseKey',ns)
            self.assertTrue(press(30));self.f.mode.write_text('corrupt')
            self.assertTrue(up(30));self.assertFalse(up(30));self.assertFalse(up(31))
        self.assertEqual([(i[1],i[2]) for i in calls],[(30,0x0008),(30,0x000A)])
    def key_namespace(self,press=None):
        import dedicated_route_fence as real
        mod=types.ModuleType('dedicated_route_fence');mod.require_legacy=self.f.require_legacy
        mod.release_all_attempts=real.release_all_attempts
        def no_focus():self.fail('release-only path changed focus')
        ns={'PressKey':press or self.down,'ReleaseKey':self.up,'sleep':lambda _:None,
            'set_focus_elite_window':no_focus,'logger':types.SimpleNamespace(debug=lambda *a:None)}
        k=types.SimpleNamespace(keys={'demo':{'key':30,'mods':[31]}},reversed_dict={},
             activate_window=True,key_mod_delay=0,key_repeat_delay=0,key_def_hold_time=0)
        return mod,ns,k
    def test_actual_state_zero_and_up_skip_early_gate_focus(self):
        mod,ns,k=self.key_namespace();self.down(30);self.down(31);self.f.revoke()
        with patch.dict(sys.modules,{'dedicated_route_fence':mod}):
            send=self.ast_function('EDKeys.py','send',ns);send_key=self.ast_function('EDKeys.py','send_key',ns)
            send(k,'demo',state=0)
            send_key(k,'Up',30)
        self.assertCountEqual(self.calls,[('down',30),('down',31),('up',30),('up',31)])
    def test_actual_partial_press_cleanup_after_mode_failure(self):
        def press(code):
            self.down(code)
            if code==31:self.f.revoke()
        mod,ns,k=self.key_namespace(press);k.activate_window=False
        with patch.dict(sys.modules,{'dedicated_route_fence':mod}):
            send=self.ast_function('EDKeys.py','send',ns)
            with self.assertRaises(Rejected):send(k,'demo')
        self.assertEqual(self.calls,[('down',31),('up',31)])
    def test_actual_watchdog_uses_owned_state_zero_after_mode_revoked(self):
        from alignment_hold_adapter import KeyLeases,LeaseWatchdog
        mod,ns,k=self.key_namespace();k.activate_window=False
        k.keys={'PitchUpButton':{'key':30,'mods':[]}}
        guard=[True]
        with patch.dict(sys.modules,{'dedicated_route_fence':mod}):
            k.send=types.MethodType(self.ast_function('EDKeys.py','send',ns),k)
            leases=KeyLeases(k,lambda:guard[0])
            self.assertTrue(leases.update([types.SimpleNamespace(axis='pitch',sign=1,duration=.1)]))
            self.f.revoke();guard[0]=False
            watcher=LeaseWatchdog(leases)
            with watcher:
                watcher.thread.join(1)
            self.assertFalse(watcher.thread.is_alive());self.assertIsNone(watcher.error)
            self.assertTrue(leases.closed);self.assertEqual(leases.held,{})
        self.assertEqual(self.calls,[('down',30),('up',30)])
    def test_actual_bulk_cleanup_skips_unowned_and_continues(self):
        mod,ns,k=self.key_namespace();self.down(30);self.down(31);self.f.revoke()
        ns['SCANCODE']={x:i+1 for i,x in enumerate(('Key_LeftShift','Key_RightShift','Key_LeftControl','Key_RightControl','Key_LeftAlt','Key_RightAlt'))}
        with patch.dict(sys.modules,{'dedicated_route_fence':mod}):
            release_all=self.ast_function('EDKeys.py','release_all_keys',ns)
            release_all(k)
        self.assertEqual(self.calls,[('down',30),('down',31),('up',30),('up',31)])
    def test_actual_mouse_released_when_sleep_or_press_raises(self):
        mod=types.ModuleType('dedicated_route_fence');mod.legacy_edge=self.f.legacy_edge
        for fail_press in (False,True):
            calls=[]
            def press(button):
                calls.append('press')
                if fail_press:raise RuntimeError('synthetic press interruption')
            mouse=types.SimpleNamespace(press=press,release=lambda b:calls.append('release'),position=None)
            def sleep(_):raise KeyboardInterrupt()
            ns={'Button':types.SimpleNamespace(left='fake'),'sleep':sleep}
            with patch.dict(sys.modules,{'dedicated_route_fence':mod}):
                click=self.ast_function('MousePt.py','do_click',ns)
                with self.assertRaises((RuntimeError,KeyboardInterrupt)):click(types.SimpleNamespace(ms=mouse),1,2)
            self.assertEqual(calls,['press','release'])

if __name__=='__main__':unittest.main()
