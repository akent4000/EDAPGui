import ast,types,unittest,tempfile,os,json
from pathlib import Path
from unittest.mock import patch
from threading import Event
from dataclasses import replace
from station_transient_pause_candidate import *
from station_transient_status_reader import read_status
from trade_snapshot_adapter import Rejected
from jump_runtime_adapter import TransientSnapshot
from alignment_hold_adapter import KeyLeases,LeaseWatchdog
from alignment_lab_candidate import Pulse
from test_alignment_hold_adapter import MockKeys
def func(source,name):
    return next(x for x in ast.walk(ast.parse(source)) if isinstance(x,ast.FunctionDef) and x.name==name)

ROOT=Path(__file__).resolve().parent
scope=Scope("run",11,22,6,(123,21,"Fake Station"),"a"*64,"b"*64,Cursor("fake",20,1,"anchor"))
owner=Owner(scope,True,True,False,False,False)
flags=FlagsInMainShip|FlagsSupercruise
old=RawProof(scope,"old",10,"c"*64,0.,0.,0.,flags,0,0,True,True)
old_frame=FrameProof(scope,"d"*64,0.,0.,True,True,.9,True)
release=Release("old-lease",.01,.02,"Status.json incomplete during recent write",True,True,True,False)
first=replace(old,read_id="new",mtime_ns=11,sha="e"*64,read_mono=.05)
visual=FrameProof(scope,"f"*64,.06,.17,True,True,.8,True)
final=replace(first,read_id="newer",read_mono=.18)

class PauseTests(unittest.TestCase):
    def make(self):return Pause(scope,old,old_frame,release,now=.02)
    def step(self,p,raw=first,now=.05,who=owner,kind="align",reason=""):
        r=p.status(kind,reason,raw,owner=who,now=now);self.assertFalse(r.authorizes_input);return r
    def advance(self):
        p=self.make();self.assertEqual(self.step(p).state,"capture_new_frame")
        self.assertEqual(p.visual(visual,owner=owner,now=.17).state,"recheck_status")
        return p
    def test_exact_recheck_then_new_frame_and_final_status_proposal(self):
        p=self.advance()
        r=p.finalize("align","",final,owner=owner,now=.18,new_lease_id="new-lease",planner_reset=True)
        self.assertEqual(r.state,"fresh_preflight_candidate");self.assertFalse(r.authorizes_input)
        self.assertEqual(r.new_lease_id,"new-lease")
        self.assertEqual(p.finalize("align","",final,owner=owner,now=.19,new_lease_id="other",planner_reset=True).state,"terminal_hold")
    def test_torn_until_150ms_then_terminal(self):
        p=self.make()
        self.assertEqual(self.step(p,None,.10,kind="transient",reason=release.reason).state,"observe_only")
        self.assertEqual(self.step(p,None,.161,kind="transient",reason=release.reason).state,"terminal_hold")
    def test_future_clock_transient_is_not_recoverable(self):
        self.assertEqual(self.step(self.make(),None,kind="transient",reason="Status time ahead").state,"terminal_hold")
    def test_stale_generation_no_reuse(self):
        self.assertEqual(self.step(self.make(),replace(first,mtime_ns=old.mtime_ns)).state,"observe_only")
    def test_owner_fast_guard_never_permits_invalid_status(self):
        p=self.make()
        self.assertEqual(self.step(p,replace(first,exact_stable_raw=False)).state,"terminal_hold")
    def test_manual_cancel_window_or_unsafe_terminal(self):
        for who in (replace(owner,cancel_requested=True),replace(owner,manual_takeover=True),replace(owner,foreground=False),replace(owner,other_assists=True),replace(owner,scope=replace(scope,hwnd=12))):
            self.assertEqual(self.step(self.make(),who=who).state,"terminal_hold")
        self.assertEqual(self.step(self.make(),replace(first,gui_focus=2)).state,"terminal_hold")
    def test_native_sca_never_new_lease(self):
        r=self.step(self.make(),replace(first,flags2=Flags2SupercruiseAssistActive),kind="native_sca_handoff")
        self.assertEqual(r.state,"observe_native_sca_only")
        p=self.advance();r=p.finalize("native_sca_handoff","",replace(final,flags2=Flags2SupercruiseAssistActive),owner=owner,now=.18,new_lease_id="new",planner_reset=True)
        self.assertEqual(r.state,"observe_native_sca_only")
    def test_old_visual_and_lease_replay_denied(self):
        p=self.make();self.step(p)
        self.assertEqual(p.visual(replace(visual,sha=old_frame.sha),owner=owner,now=.17).state,"terminal_hold")
        p=self.advance()
        r=p.finalize("align","",final,owner=owner,now=.18,new_lease_id="old-lease",planner_reset=True)
        self.assertEqual(r.state,"terminal_hold")
    def test_no_planner_reset_or_no_new_read_denied(self):
        for raw,reset in ((final,False),(replace(final,read_id=first.read_id),True),(replace(final,read_mono=visual.captured_mono),True)):
            p=self.advance()
            self.assertEqual(p.finalize("align","",raw,owner=owner,now=.18,new_lease_id="new",planner_reset=reset).state,"terminal_hold")
    def test_raw_age_includes_elapsed_and_visual_occlusion_denied(self):
        self.assertEqual(self.step(self.make(),replace(first,read_mono=.03,mtime_age=.49),now=.05).state,"terminal_hold")
        p=self.make();self.step(p)
        self.assertEqual(p.visual(replace(visual,target_occluded=True),owner=owner,now=.17).state,"terminal_hold")
    def test_old_release_not_joined_denied(self):
        with self.assertRaises(ValueError):Pause(scope,old,old_frame,replace(release,watchdog_joined=False),now=.02)

class WriterLeaseTests(unittest.TestCase):
    def test_actual_synthetic_torn_writer_releases_real_fake_key_lease(self):
        now=[0.];w=[1000.]
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"Status.json"
            data=dict(event="Status",timestamp="1970-01-01T00:16:40Z",Destination=dict(System=123,Body=21,Name="Fake Station"),Flags=flags,Flags2=0,GuiFocus=0)
            def write(raw,mtime):
                p.write_bytes(raw)
                os.utime(p,ns=(int(mtime*1e9),int(mtime*1e9)))
                w[0]=mtime
            opts=dict(clock=lambda:now[0],wall=lambda:w[0],owner_reader=lambda:owner,journal_verify=lambda s:scope.journal,session_time=900,location_time=901)
            write(json.dumps(data).encode(),1000.)
            before=read_status(p,scope,**opts);k=MockKeys();failure=[]
            def guard():
                try:read_status(p,scope,**opts);return True
                except TransientSnapshot as exc:failure.append(str(exc));return False
            lease=KeyLeases(k,guard,clock=lambda:now[0]);manager=LeaseWatchdog(lease)
            # Fake key sink only. Actual watchdog runs on synthetic fixture file.
            with manager:
                self.assertTrue(lease.update([Pulse("yaw",1,.3)]))
                now[0]=.01;write(b"{",1000.01)
                manager.thread.join(1)
                self.assertFalse(manager.thread.is_alive())
            self.assertEqual(failure[-1],release.reason);self.assertTrue(lease.closed)
            self.assertFalse(manager.error);self.assertEqual(k.events,[("YawRightButton",1),("YawRightButton",0)])
            now[0]=.02;pa=Pause(scope,before,old_frame,release,now=.02)
            now[0]=.05;write(json.dumps(data).encode(),1000.05)
            good=read_status(p,scope,**opts)
            self.assertEqual(pa.status("align","",good,owner=owner,now=.05).state,"capture_new_frame")
            # The shipped closed lease still refuses new presses after repair.
            self.assertFalse(lease.update([Pulse("yaw",1,.3)]))
            self.assertEqual(k.events,[("YawRightButton",1),("YawRightButton",0)])
            self.assertEqual(pa.visual(visual,owner=owner,now=.17).state,"recheck_status")
            now[0]=.18;w[0]=1000.18
            again=read_status(p,scope,**opts)
            r=pa.finalize("align","",again,owner=owner,now=.18,new_lease_id="new",planner_reset=True)
            self.assertEqual(r.state,"fresh_preflight_candidate")
            self.assertEqual(k.events,[("YawRightButton",1),("YawRightButton",0)])
            self.assertFalse(r.authorizes_input)
    def test_raw_stale_and_wrong_target_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"Status.json"
            obj=dict(event="Status",timestamp="1970-01-01T00:16:40Z",Destination=dict(System=123,Body=999,Name="Fake Station"),Flags=flags,Flags2=0,GuiFocus=0)
            p.write_text(json.dumps(obj));os.utime(p,(1000.,1000.))
            kw=dict(clock=lambda:0.,wall=lambda:1000.,owner_reader=lambda:owner,journal_verify=lambda s:scope.journal,session_time=900,location_time=901)
            with self.assertRaisesRegex(Rejected,"destination"):read_status(p,scope,**kw)
            obj["Destination"]["Body"]=21;p.write_text(json.dumps(obj));os.utime(p,(999.,999.))
            with self.assertRaisesRegex(Rejected,"stale"):read_status(p,scope,**kw)

class ArtifactTests(unittest.TestCase):
    def test_exact_ast_loop_exit_telemetry_order(self):
        current=(ROOT/"ED_AP.py").read_text(encoding="utf-8-sig")
        node=func(current,"realtime_align")
        inner=next(x for x in ast.walk(node) if isinstance(x,ast.Try) and any(isinstance(k,ast.With) and isinstance(k.items[0].context_expr,ast.Name) and k.items[0].context_expr.id=="manager" for k in x.body))
        events=[]
        class Manager:
            def __enter__(self):events.append("enter");return self
            def __exit__(self,*args):events.append("join")
        from contextlib import nullcontext
        manager=Manager();holder={}
        def finish(reason,lease):
            self.assertIs(lease,manager);events.append("release/probe")
            holder["env"]["release_probe"]={"reason":"synthetic"};return False
        def telemetry(m,**kwargs):
            self.assertEqual(events,["enter","release/probe","join"]);events.append("telemetry");return {"verified":True}
        env=dict(manager=manager,leased=manager,work=nullcontext(),capture_manager=nullcontext(),clock=types.SimpleNamespace(monotonic=lambda:0.,time=lambda:0.),
                 deadline=1.,context_ok=lambda:False,finish_station=finish,local_station=True,smooth=True,release_probe=None,profile=None,aligned=False,
                 clear_type9_gate=lambda:None,self=types.SimpleNamespace(_rt_cli_run_id="run"),original=scope.target,h=11)
        holder["env"]=env
        outer=ast.parse("def candidate():\n    pass\n").body[0];outer.body=[inner]
        exec(compile(ast.fix_missing_locations(ast.Module(body=[outer],type_ignores=[])),"fake_exact_source","exec"),env)
        with patch("station_release_telemetry_candidate.snapshot_release",side_effect=telemetry):
            self.assertFalse(env["candidate"]())
        self.assertEqual(events,["enter","release/probe","join","telemetry"])
        self.assertEqual(env["self"]._rt_cli_release_telemetry,{"verified":True})
if __name__=="__main__":unittest.main()
