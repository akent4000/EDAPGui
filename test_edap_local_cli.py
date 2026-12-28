import json
import io
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch
import tempfile
import unittest
from pathlib import Path
import edap_local_cli as cli

class TestMailbox(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)/"private"
        self.calls=[]; self.now=100.0
        def cb(cmd):
            def run(): self.calls.append(cmd); return {"command":cmd}
            return run
        self.handlers={c:cb(c) for c in cli.COMMANDS}
        self.d=cli.Dispatcher(self.root,clock=lambda:self.now,**self.handlers)
    def tearDown(self): self.tmp.cleanup()
    def req(self,cmd="status",ttl=10): return cli.submit(self.root,cmd,now=self.now,ttl=ttl)
    def test_commands(self):
        for c in cli.COMMANDS:
            n=self.req(c); self.assertEqual(self.d.poll(),1); r=cli.read_response(self.root,n)
            self.assertTrue(r["ok"]); self.assertEqual(r["result"],{"command":c})
        self.assertEqual(set(self.calls),cli.COMMANDS)
    def test_invalid_cli_command(self):
        with self.assertRaises(cli.ProtocolError): self.req("shell")
    def test_expired(self):
        n=self.req(); self.now+=11; self.d.poll(); self.assertFalse(cli.read_response(self.root,n)["ok"]); self.assertEqual(self.calls,[])
    def test_duplicate_after_restart(self):
        n=self.req("start_jump"); p=self.root/(n+".request.json"); raw=p.read_bytes(); self.d.poll(); p.write_bytes(raw)
        cli.Dispatcher(self.root,clock=lambda:self.now,**self.handlers).poll()
        self.assertEqual(self.calls,["start_jump"]); self.assertTrue(cli.read_response(self.root,n)["ok"])
    def test_schema_allowlist(self):
        n=self.req(); p=self.root/(n+".request.json"); r=json.loads(p.read_bytes()); r["command"]="run"; p.write_text(json.dumps(r)); self.d.poll(); self.assertEqual(self.calls,[])
    def test_extra_key(self):
        n=self.req(); p=self.root/(n+".request.json"); r=json.loads(p.read_bytes()); r["argument"]="bad"; p.write_text(json.dumps(r)); self.d.poll(); self.assertFalse(cli.read_response(self.root,n)["ok"])
    def test_nonce_mismatch(self):
        n=self.req(); p=self.root/(n+".request.json"); r=json.loads(p.read_bytes()); r["nonce"]="a"*32; p.write_text(json.dumps(r)); self.d.poll(); self.assertEqual(self.calls,[])
    def test_duplicate_keys(self):
        n=self.req(); p=self.root/(n+".request.json"); p.write_text('{"version":1,"version":1}'); self.d.poll(); self.assertFalse(cli.read_response(self.root,n)["ok"])
    def test_size_bound(self):
        n=self.req(); p=self.root/(n+".request.json"); p.write_bytes(b"x"*(cli.MAX_BYTES+1)); self.d.poll(); self.assertFalse(cli.read_response(self.root,n)["ok"]); self.assertEqual(self.calls,[])
    def test_future(self):
        n=cli.submit(self.root,"status",now=self.now+5); self.d.poll(); self.assertFalse(cli.read_response(self.root,n)["ok"])
    def test_oversized_numeric_fields_do_not_break_poll(self):
        for field in ("created","expires"):
            n=self.req("start_jump")
            p=self.root/(n+".request.json")
            r=json.loads(p.read_bytes())
            r[field]=10**400
            p.write_text(json.dumps(r))
            self.assertEqual(self.d.poll(),1)
            self.assertFalse(cli.read_response(self.root,n)["ok"])
            self.assertEqual(self.calls,[])
        good=self.req()
        self.assertEqual(self.d.poll(),1)
        self.assertTrue(cli.read_response(self.root,good)["ok"])
        self.assertEqual(self.calls,["status"])

    def test_bad_clock_rejected_before_dispatch(self):
        n=self.req("start_jump")
        self.d.clock=lambda:10**400
        self.assertEqual(self.d.poll(),1)
        self.assertFalse(cli.read_response(self.root,n)["ok"])
        self.assertEqual(self.calls,[])
        for now in (10**400, float("nan"), "bad"):
            with self.assertRaises(cli.ProtocolError):
                cli.submit(self.root,"status",now=now)

    def test_handler_exception(self):
        def fail(): raise Exception("secret")
        self.handlers["start_align"]=fail; d=cli.Dispatcher(self.root,clock=lambda:self.now,**self.handlers)
        n=self.req("start_align"); d.poll(); self.assertEqual(cli.read_response(self.root,n)["error"],"handler_failed")
    def test_timeout(self):
        n=self.req(); self.assertIsNone(cli.read_response(self.root,n))
        with self.assertRaises(TimeoutError): cli.wait_response(self.root,n,.01)
    def test_response_bound(self):
        self.handlers["status"]=lambda:{"large":"x"*cli.MAX_BYTES}
        d=cli.Dispatcher(self.root,clock=lambda:self.now,**self.handlers); n=self.req(); d.poll()
        self.assertEqual(cli.read_response(self.root,n)["error"],"invalid_handler_result")
    def test_non_request_files_ignored(self):
        (self.root/"random.txt").write_text("hello"); self.assertEqual(self.d.poll(),0)

    def test_main_entry_point_with_dispatcher(self):
        def dispatch_and_wait(root, nonce, timeout):
            self.d.poll()
            return cli.read_response(root,nonce)
        # CLI entry point uses real submit and response parser; only wait and
        # wall clock are injected so it cannot touch the live mailbox.
        out=io.StringIO()
        with patch.object(cli,"ROOT",self.root), patch.object(cli,"wait_response",side_effect=dispatch_and_wait), patch.object(cli.time,"time",return_value=self.now), redirect_stdout(out):
            self.assertEqual(cli.main(["status","--timeout","5"]),0)
        self.assertTrue(json.loads(out.getvalue())["ok"])
        self.assertEqual(self.calls,["status"])

class TestOfflinePlan(unittest.TestCase):
    def test_validate_task_never_contacts_mailbox(self):
        from test_elite_task_plan import fixture
        with tempfile.TemporaryDirectory() as td:
            f=Path(td)/"plan.json"
            f.write_text(json.dumps(fixture(2)),encoding="utf-8")
            out=io.StringIO()
            with patch.object(cli,"submit",side_effect=AssertionError("No live dispatch")), redirect_stdout(out):
                self.assertEqual(cli.main(["validate-task","--task",str(f)]),0)
            report=json.loads(out.getvalue())
            self.assertEqual(report["total_stages"],26)
            self.assertFalse(report["execution_supported"])
            self.assertEqual(report["mode"],"offline_validation")

    def test_invalid_task_never_contacts_mailbox(self):
        with tempfile.TemporaryDirectory() as td:
            f=Path(td)/"plan.json"; f.write_text('{"version":1}',encoding="utf-8")
            err=io.StringIO()
            with patch.object(cli,"submit",side_effect=AssertionError("No live dispatch")), redirect_stderr(err):
                self.assertEqual(cli.main(["validate-task","--task",str(f)]),2)
            self.assertFalse(json.loads(err.getvalue())["ok"])


if __name__=="__main__": unittest.main()
