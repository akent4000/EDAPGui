"""Independent entrypoint, archive receipt and Windows containment tests; no game/GPU."""
import ast,copy,json,pathlib,subprocess,sys,tempfile,threading,time,unittest
from unittest.mock import patch
import edap_archive_diagnostics as a

class ArchiveInputTests(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  cls.manifest=a.BENCH/'middleware/stage10_screens/development.jsonl'
  if not cls.manifest.is_file():
   raise unittest.SkipTest('Private archived benchmark fixtures intentionally excluded from public checkout')
  cls.manifest_sha='bcf6173ff026c00dc9b12f6f859f83d72349ed16590bb17a944fe7cbdb0e61b6';cls.expected=a.prepare_input(cls.manifest,cls.manifest_sha,'stage9-new-launch-04-0065');cls.smoke=a.BENCH/'middleware/stage10_screens/cli-dev-outfit-smoke';cls.receipt=a.load_json_file(cls.smoke/'diagnostic.json');cls.raw=(cls.smoke/'raw-prediction.json').read_bytes();cls.v2=a.load_json_file(cls.smoke/'v2-observation.json')
 def test_valid_existing_locked_manifest_receipt(self):self.assertEqual(a.safe_receipt(self.receipt,self.raw,self.v2,self.expected,10),('outfitting','new_screen_independent_anchors',True))
 def test_wrong_manifest_expected_sha(self):
  with self.assertRaises(a.Refused):a.read_manifest(self.manifest,'a'*64)
 def test_multirow_manifest_needs_frame_id(self):
  with self.assertRaisesRegex(a.Refused,'multiple frames'):a.prepare_input(self.manifest,self.manifest_sha)
 def test_wrong_frame_id(self):
  with self.assertRaisesRegex(a.Refused,'not found'):a.prepare_input(self.manifest,self.manifest_sha,'not-a-frame')
 def test_duplicate_manifest_id(self):
  row=next(x for x in map(json.loads,self.manifest.read_text(encoding='utf-8-sig').splitlines()) if x['id']=='z1-025')
  with tempfile.TemporaryDirectory() as d:
   m=pathlib.Path(d)/'dup.jsonl';m.write_text(json.dumps(row)+'\n'+json.dumps(row)+'\n',encoding='utf8')
   with self.assertRaisesRegex(a.Refused,'duplicate'):a.read_manifest(m)
 def test_manifest_with_live_claim(self):
  row=next(x for x in map(json.loads,self.manifest.read_text(encoding='utf-8-sig').splitlines()) if x['id']=='z1-025');row['archive_only']=False
  with tempfile.TemporaryDirectory() as d:
   m=pathlib.Path(d)/'live.jsonl';m.write_text(json.dumps(row)+'\n',encoding='utf8')
   with self.assertRaisesRegex(a.Refused,'not archive-only'):a.read_manifest(m)
 def test_non_png_extension(self):
  with self.assertRaisesRegex(a.Refused,'choose archived'):a.prepare_input(a.BASE/'Start-EDAPGui.cmd')
 def test_invalid_png_header(self):
  with self.assertRaisesRegex(a.Refused,'not a PNG'):a.check_png(b'not an image')
 def test_wrong_png_resolution(self):
  import struct
  raw=b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'+struct.pack('>II',320,200)+b'\x00'*9
  with self.assertRaisesRegex(a.Refused,'unsupported image resolution'):a.check_png(raw)
 def test_receipt_authority_claim_refuses(self):
  d=copy.deepcopy(self.receipt);d['action_permission']=True
  with self.assertRaisesRegex(a.Refused,'unsafe diagnostic'):a.safe_receipt(d,self.raw,self.v2,self.expected,10)
 def test_receipt_wrong_sha_refuses(self):
  d=copy.deepcopy(self.receipt);d['source_sha256']='a'*64
  with self.assertRaisesRegex(a.Refused,'source identity'):a.safe_receipt(d,self.raw,self.v2,self.expected,10)
 def test_receipt_raw_mutation_refuses(self):
  with self.assertRaisesRegex(a.Refused,'digest mismatch'):a.safe_receipt(self.receipt,self.raw+b' ',self.v2,self.expected,10)
 def test_rehashed_raw_action_claim_refuses(self):
  r=a.strict_json(self.raw);r['action_permission']=True;raw=json.dumps(r).encode();d=copy.deepcopy(self.receipt);d['prediction_sha256']=a.sha(raw)
  with self.assertRaisesRegex(a.Refused,'raw producer source mismatch or authority'):a.safe_receipt(d,raw,self.v2,self.expected,10)
 def test_rehashed_raw_extra_authority_refuses(self):
  r=a.strict_json(self.raw);r['identity_scope']='LIVE_ACTION_READY';raw=json.dumps(r).encode();d=copy.deepcopy(self.receipt);d['prediction_sha256']=a.sha(raw)
  with self.assertRaisesRegex(a.Refused,'contradictory raw diagnostic authority'):a.safe_receipt(d,raw,self.v2,self.expected,10)
 def test_rehashed_v2_live_remint_refuses(self):
  r=a.strict_json(self.raw);v=r['v2_projection'];v['frame']['captured_at']=100;raw=json.dumps(r).encode();d=copy.deepcopy(self.receipt);d['prediction_sha256']=a.sha(raw);d['v2_observation']=v
  with self.assertRaisesRegex(a.Refused,'reminted archive frame'):a.safe_receipt(d,raw,v,self.expected,10)
 def test_rehashed_v2_control_injection_refuses(self):
  r=a.strict_json(self.raw);v=r['v2_projection'];v['controls']=[{'click':True}];raw=json.dumps(r).encode();d=copy.deepcopy(self.receipt);d['prediction_sha256']=a.sha(raw);d['v2_observation']=v
  with self.assertRaisesRegex(a.Refused,'visual-shell authority'):a.safe_receipt(d,raw,v,self.expected,10)
 def test_pair_refused_report_is_unknown_without_raw(self):
  d=copy.deepcopy(self.receipt);d.update(status='REFUSED',screen='UNKNOWN',reason='paired_crop_disagreement',prediction_sha256=None,v2_observation=None)
  self.assertEqual(a.safe_receipt(d,None,None,self.expected,10),('UNKNOWN','paired_crop_disagreement',False))
 def test_pair_no_silent_fallback(self):
  d=copy.deepcopy(self.receipt);d.update(status='REFUSED',screen='UNKNOWN',reason='paired_crop_disagreement',prediction_sha256=None,v2_observation=None)
  with tempfile.TemporaryDirectory() as dd:
   o=pathlib.Path(dd);(o/'engine').mkdir();(o/'stage10').mkdir();(o/'summary.json').write_text(json.dumps({'failure':None,'worker_close_failure':None,'manifest_sha256':self.expected['manifest_sha'],'candidate_freeze_sha256':a.CANDIDATE_FREEZE_SHA,'frames_completed_total':1,'action_permission':False}),encoding='utf8');(o/'engine'/'reader-meta.json').write_text(json.dumps({'worker_final':{'closed':True},'archive_only':True,'action_permission':False,'candidate_freeze_sha256':a.CANDIDATE_FREEZE_SHA}),encoding='utf8');(o/'stage10'/'candidate-diagnostics.jsonl').write_text(json.dumps(d)+'\n',encoding='utf8');(o/'stage10'/'candidate-raw-predictions.jsonl').write_bytes(b'');(o/'comparisons.jsonl').write_text(json.dumps({'frame_id':self.expected['id'],'source_sha256':self.expected['source_sha256'],'action_permission':False,'temporal_readiness':'UNKNOWN','strict_full_parity':False})+'\n',encoding='utf8');r,_=a.verify_backend_output(o,self.expected,10,'paired-experimental');self.assertEqual(r,('UNKNOWN','paired_crop_disagreement',False))
 def test_backend_paths_fixed_and_cpu_default(self):
  cp=a.backend_args(10,'cpu',self.manifest,self.manifest_sha,self.expected['id'],a.RUNS/'synthetic'/'backend');self.assertEqual(pathlib.Path(cp[2]),a.CPU[10][0]);self.assertNotIn(str(a.PAIR),cp)
  paired=a.backend_args(10,'paired-experimental',self.manifest,self.manifest_sha,self.expected['id'],a.RUNS/'synthetic'/'backend');self.assertEqual(pathlib.Path(paired[2]),a.PAIR);self.assertIn(a.CANDIDATE_FREEZE_SHA,paired)
 def test_optional_stage13_backend_is_pinned_and_not_default(self):
  argv=a.backend_args(10,'paired-stage13',self.manifest,self.manifest_sha,self.expected['id'],a.RUNS/'synthetic'/'backend');self.assertEqual(pathlib.Path(argv[2]),a.PAIR13);self.assertIn(a.STAGE13_FREEZE_SHA,argv)
  default=a.backend_args(10,'cpu',self.manifest,self.manifest_sha,self.expected['id'],a.RUNS/'synthetic'/'backend');self.assertNotIn(str(a.PAIR13),default)
 def test_stage13_refusal_and_provider_guard(self):
  d=copy.deepcopy(self.receipt);d.update(status='REFUSED',screen='UNKNOWN',reason='paired_crop_disagreement',prediction_sha256=None,v2_observation=None)
  with tempfile.TemporaryDirectory() as dd:
   o=pathlib.Path(dd);(o/'engine').mkdir();(o/'stage10').mkdir();(o/'summary.json').write_text(json.dumps({'failure':None,'worker_close_failure':None,'manifest_sha256':self.expected['manifest_sha'],'candidate_freeze_sha256':a.STAGE13_FREEZE_SHA,'frames_completed_total':1,'action_permission':False}),encoding='utf8');mf=o/'engine'/'reader-meta.json';meta={'worker_final':{'closed':True,'meta':{'rec':{'options':{'CUDAExecutionProvider':{'use_tf32':'0'}},'profile_node_event_provider_counts':{'CUDAExecutionProvider':3}}}},'archive_only':True,'action_permission':False,'candidate_freeze_sha256':a.STAGE13_FREEZE_SHA,'route':'rec_strict_router'};mf.write_text(json.dumps(meta),encoding='utf8');(o/'stage10'/'candidate-diagnostics.jsonl').write_text(json.dumps(d)+'\n',encoding='utf8');(o/'stage10'/'candidate-raw-predictions.jsonl').write_bytes(b'');(o/'comparisons.jsonl').write_text(json.dumps({'frame_id':self.expected['id'],'source_sha256':self.expected['source_sha256'],'action_permission':False,'temporal_readiness':'UNKNOWN','strict_full_parity':False,'actual_candidate_det_routes':{'cpu':2},'actual_candidate_rec_routes':{'cpu':1,'cuda_tf32_off':1}})+'\n',encoding='utf8');r,_=a.verify_backend_output(o,self.expected,10,'paired-stage13');self.assertEqual(r,('UNKNOWN','paired_crop_disagreement',False))
   meta['worker_final']['meta']['rec']['options']['CUDAExecutionProvider']['use_tf32']='1';mf.write_text(json.dumps(meta),encoding='utf8')
   with self.assertRaisesRegex(a.Refused,'provider proof missing'):a.verify_backend_output(o,self.expected,10,'paired-stage13')
 def test_experimental_cli_requires_explicit_opt_in(self):
  with self.assertRaises(SystemExit) as e:a.main(['--file',str(self.manifest),'--backend','paired-experimental','--id',self.expected['id']]);self.assertEqual(e.exception.code,2)
 def test_host_button_launches_only_standalone_picker(self):
  with patch.object(a.subprocess,'Popen',return_value='mock') as call:self.assertEqual(a.launch_gui_process(),'mock')
  argv=call.call_args.args[0];self.assertEqual(pathlib.Path(argv[2]),pathlib.Path(a.__file__).resolve());self.assertEqual(argv[-1],'--gui');self.assertNotIn('EDAPGui.py',argv)
 def test_standalone_module_no_game_imports(self):
  tree=ast.parse(pathlib.Path(a.__file__).read_text(encoding='utf-8-sig'));names=[]
  for n in ast.walk(tree):
   if isinstance(n,ast.Import):names.extend(z.name for z in n.names)
   elif isinstance(n,ast.ImportFrom):names.append(n.module)
  self.assertFalse(any(n in ('ED_AP','EDAPGui','EDKeys','keyboard','pyautogui','game_hud_diagnostic') for n in names))
 def test_isolated_tk_widget_construction(self):
  import tkinter as tk
  original=tk.Tk
  def factory(*x,**k):
   root=original(*x,**k);root.withdraw();root.after(50,root.destroy);return root
  with patch.object(tk,'Tk',side_effect=factory):self.assertEqual(a.gui(),0)

class JobTests(unittest.TestCase):
 def marker_case(self,cancelled):
  # Inert helper receives token, spawns harmless child with delayed marker. Kill-on-close must stop descendants.
  with tempfile.TemporaryDirectory() as dd:
   p=pathlib.Path(dd);spawned=p/'spawned';marker=p/'grandchild-marker';tok='a'*32
   child="import time,pathlib,sys;time.sleep(1.0);pathlib.Path(sys.argv[1]).write_text('should not survive')"
   helper="import sys,subprocess,pathlib,time;assert sys.stdin.readline().strip()==sys.argv[1];p=subprocess.Popen([sys.executable,'-B','-c',sys.argv[4],sys.argv[3]]);pathlib.Path(sys.argv[2]).write_text('child launched');p.wait()"
   args=[sys.executable,'-B','-c',helper,tok,str(spawned),str(marker),child];event=threading.Event();timer=threading.Timer(.5,event.set) if cancelled else None
   if timer:timer.start()
   try:
    with self.assertRaisesRegex(a.Refused,'cancelled' if cancelled else 'timeout'):a.run_contained(args,tok,p/'log.txt',3 if cancelled else .5,event if cancelled else None)
   finally:
    if timer:timer.cancel()
   self.assertTrue(spawned.is_file(),'test child did not launch');time.sleep(1.2);self.assertFalse(marker.exists(),'grandchild survived containment')
 def test_direct_worker_cannot_authenticate_job(self):self.assertFalse(a.worker_in_named_job('f'*32))
 def test_timeout_kills_descendant(self):self.marker_case(False)
 def test_cancel_kills_descendant(self):self.marker_case(True)
if __name__=='__main__':unittest.main(verbosity=2)
