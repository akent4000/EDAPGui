import os,sys,subprocess,tempfile,unittest,json,hashlib,copy
from pathlib import Path
from unittest.mock import patch
here=Path(__file__).resolve().parent
public=Path(os.environ['EDAP_PUBLIC_SOURCE']).resolve()
worker=Path(os.environ['EDAP_CRASH_WORKER']).resolve()
os.environ['EDAP_PUBLIC_SOURCE']=str(public);sys.path.append(str(public))
from recovery_diagnostic import classify,canonical,sha
from route_registry_candidate import Registry

class Matrix(unittest.TestCase):
    def fixture(self,cut):
        t=tempfile.TemporaryDirectory(prefix='edap-synthetic-');self.addCleanup(t.cleanup);root=Path(t.name)
        result=subprocess.run([sys.executable,'-B',str(worker),'worker',str(root),cut],capture_output=True,timeout=35,text=True)
        self.assertEqual(result.returncode,79,result.stdout+result.stderr)
        return root
    def snapshot(self,p):return {str(f.relative_to(p)):(f.stat().st_size,f.stat().st_mtime_ns,hashlib.sha256(f.read_bytes()).hexdigest()) for f in p.rglob('*') if f.is_file()}
    def check(self,root,expected):
        before=self.snapshot(root);r=classify(root);self.assertEqual(r.verdict,expected,r.detail)
        self.assertIs(r.authorizes_input,False);self.assertIs(r.automatic_resume,False)
        self.assertEqual(before,self.snapshot(root));return r
    def update(self,p,mutate):
        v=json.loads(p.read_bytes());mutate(v);p.write_bytes(canonical(v))
    def rehash_manifest(self,root):
        cp=root/'route-checkpoint.json';self.update(root/'registry.json',lambda s:s['route'].update(checkpoint_digest=sha(cp.read_bytes())))
    def test_existing_process_crash_matrix(self):
        cases=[('admitted','re_review_required'),('prepared','re_review_required'),('issued_before_capture','unknown_external_action'),('effect_before_return','unknown_external_action'),('issued_after_return','unknown_external_action'),('receipt_before_checkpoint','committed_checkpoint_stale'),('checkpoint_before_manifest','checkpoint_manifest_mismatch'),('manifest_before_memory','both_durable'),('complete','both_durable')]
        results=[]
        for cut,expected in cases:
            with self.subTest(cut=cut):results.append(self.check(self.fixture(cut),expected))
        # The external fake-effect file is not consulted: ambiguous issued cases
        # have the same verdict regardless of whether the fake effect exists.
        self.assertTrue(all(x.verdict=='unknown_external_action' and x.receipt_identity is None for x in results[2:5]))
    def test_checkpoint_digest_corruption(self):
        root=self.fixture('admitted');self.update(root/'route-checkpoint.json',lambda v:v['checkpoint'].update(reason='tamper'))
        self.check(root,'inconsistent_or_unsupported')
    def test_rehashed_wrong_owner_still_refused(self):
        root=self.fixture('admitted');self.update(root/'route-checkpoint.json',lambda v:v['checkpoint']['dock_admission'].update(owner_digest='0'*64));self.rehash_manifest(root)
        self.check(root,'inconsistent_or_unsupported')
    def test_rehashed_wrong_task_still_refused(self):
        root=self.fixture('prepared');self.update(root/'route-checkpoint.json',lambda v:v['checkpoint'].update(task_digest='0'*64));self.rehash_manifest(root)
        self.check(root,'inconsistent_or_unsupported')
    def test_rehashed_changed_route_receipt(self):
        root=self.fixture('complete');self.update(root/'route-checkpoint.json',lambda v:v['checkpoint']['trade_commits'][0]['task'].update(actual_quantity=2));self.rehash_manifest(root)
        self.check(root,'inconsistent_or_unsupported')
    def test_rehashed_final_prior_checkpoint_link(self):
        root=self.fixture('complete');self.update(root/'route-checkpoint.json',lambda v:v['checkpoint'].update(started=9.));self.rehash_manifest(root)
        self.check(root,'inconsistent_or_unsupported')
    def test_ledger_wrong_filename_even_with_rewritten_manifest(self):
        root=self.fixture('complete');lp=next((root/'ledgers').iterdir());new=lp.with_name('order-0-'+'f'*64+'.json');lp.rename(new)
        self.update(root/'registry.json',lambda s:s['inventory'][0].update(filename=new.name))
        self.check(root,'inconsistent_or_unsupported')
    def test_deleted_ledger_and_extra_file(self):
        root=self.fixture('prepared');next((root/'ledgers').iterdir()).unlink();self.check(root,'inconsistent_or_unsupported')
        root=self.fixture('admitted');(root/'ledgers'/'unknown.txt').write_text('fake');self.check(root,'inconsistent_or_unsupported')
    def test_registry_lock_and_review(self):
        root=self.fixture('complete');(root/'registry.lock').write_text('stale');self.check(root,'inconsistent_or_unsupported')
        root=self.fixture('admitted');self.update(root/'registry.json',lambda s:s.update(review={'lease_id':'a'*32}));self.check(root,'inconsistent_or_unsupported')
    def test_concurrent_roster_mutation_during_inspection_denied(self):
        root=self.fixture('complete');original=Registry.inspect;calls=0
        def mutate(reg):
            nonlocal calls
            entries=original(reg);calls+=1
            if calls==2:self.update(root/'registry.json',lambda s:s.update(revision=s['revision']+1))
            return entries
        with patch.object(Registry,'inspect',mutate):r=classify(root)
        self.assertEqual(r.verdict,'inconsistent_or_unsupported');self.assertFalse(r.authorizes_input)
    def test_migration_and_write_intent_terminal_diagnoses(self):
        with tempfile.TemporaryDirectory(prefix='edap-synthetic-') as name:
            root=Path(name);(root/'ledgers').mkdir();Registry(root).initialize()
            self.check(root,'migration_required')
        root=self.fixture('prepared')
        self.update(root/'registry.json',lambda s:s.update(pending_write=dict(s['active'],new_revision=1,new_phase='issued')))
        self.check(root,'uncertain_write')
    def test_rehashed_wrong_baseline_account(self):
        root=self.fixture('prepared');self.update(root/'route-checkpoint.json',lambda v:v['checkpoint']['dock_admission'].update(balance=2001))
        self.rehash_manifest(root);self.check(root,'inconsistent_or_unsupported')
    def test_cli_explicit_snapshot_read_only(self):
        root=self.fixture('complete');before=self.snapshot(root)
        env=dict(os.environ,PYTHONPATH=str(public))
        result=subprocess.run([sys.executable,'-B',str(here/'recovery_diagnostic.py'),'--snapshot-dir',str(root)],env=env,capture_output=True,timeout=10,text=True)
        self.assertEqual(result.returncode,0,result.stderr);v=json.loads(result.stdout)
        self.assertEqual(v['verdict'],'both_durable');self.assertFalse(v['authorizes_input']);self.assertEqual(before,self.snapshot(root))
    def test_unsupported_schema_and_duplicate_checkpoint_key(self):
        root=self.fixture('admitted');self.update(root/'route-checkpoint.json',lambda v:v['checkpoint'].pop('dock_admission'));self.rehash_manifest(root);self.check(root,'inconsistent_or_unsupported')
        root=self.fixture('admitted');p=root/'route-checkpoint.json';p.write_bytes(p.read_bytes()[:-1]+b',"revision":1}');self.rehash_manifest(root);self.check(root,'inconsistent_or_unsupported')
if __name__=='__main__':unittest.main()
