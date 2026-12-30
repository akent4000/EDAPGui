"""User-operated, offline archive screen diagnostic. No capture, game input or control imports."""
from __future__ import annotations
import argparse,ctypes,hashlib,json,math,os,pathlib,re,stat,struct,subprocess,sys,threading,time,uuid
from ctypes import wintypes
BASE=pathlib.Path(__file__).resolve().parent
BENCH=BASE/'runs'/'ui-perception-benchmark-20261230'
DATASET=(BENCH/'dataset').resolve()
RUNS=BASE/'runs'/'archive-diagnostics-user'
STAGING=DATASET/'user-diagnostic-inputs'
CPU={9:(BENCH/'middleware/stage9_edap_archive_adapter/edap_archive_adapter.py','5044830e331c30cac243f06674f9e13412f3514b81f6c6b44d51a48b6634889d','51e8476a475ed305b4590bd1705e28cfc084aa978193b30f25539cef1980b1ac','edap.ui.screen_observation.stage7.v1','stage7_ocr_screen_classifier'),10:(BENCH/'middleware/stage10_screens/edap_archive_adapter.py','4564195a312b00da3b3947bd2e44d0738d6c57c20dda5c06b36b4a0ce5873b41','d74a5c37f7da89a5895eda7980c18ef42681fc0e1434fe23fe848db2211a2c04','edap.ui.screen_observation.stage10.v1','stage10_ocr_screen_classifier')}
PAIR=BENCH/'middleware/stage12_ocr_contract/paired_screen_run.py'
PAIR_FREEZE=BENCH/'middleware/stage12_ocr_contract/freeze.json'
PAIR_FREEZE_SHA='bd77e89985abd6a2dfe1664fa277ec7d7bb467b4b837de0b5c97253ef1db5078'
PAIR_SHA='3f7f9bb3cf0ba6a6a702d1f7382274ac01cf0c3369fbbc9636fa66d34e1ae24e'
CANDIDATE_FREEZE_SHA='f036374bba20153d308fce4f59733db27b3f7b07eb36b245fdbfee130216935b'
PAIR13=BENCH/'middleware/stage13_user_diagnostic/paired_screen_run.py'
PAIR13_SHA='4903ede088a7c4a05e2908fe7fbf62f14dccb69c4b967ed8c0d206447d7f1370'
STAGE13_DIR=BENCH/'middleware/stage13_precision_ocr'
STAGE13_FREEZE_SHA='8331b97ed292dec2de6571569367d3f4f67b3070f6ade315c44d8d139fbde86d'
STAGE13_READER_SHA='52dbf57acfc396d8758fa60208200df0f30bf7357fe3d94347d96ef3083ca89d'
BACKENDS=('cpu','paired-experimental','paired-stage13')
SCHEMA='edap.archive.user_diagnostic.v1'
V2_SCHEMA_PATH=BENCH/'middleware/stage6_contract_v2/screen-observation-v2.schema.json'
V2_SCHEMA_SHA='cc6f714f388ee76e1e41d08092603a836239e2fb8579318f91b527888cbc7355'
MAX_PNG=64*1024*1024;MAX_MANIFEST=4*1024*1024;MAX_ROWS=500;MAX_OUTPUT=64*1024*1024;MAX_TIMEOUT=180.0
class Refused(ValueError):pass
class Cancelled(Refused):pass

def need(ok,reason):
 if not ok:raise Refused(reason)
def sha(raw):return hashlib.sha256(raw).hexdigest()
def valid_sha(v):return isinstance(v,str) and re.fullmatch('[a-f0-9]{64}',v) is not None
def json_dump(d):return json.dumps(d,ensure_ascii=False,indent=2,allow_nan=False)
def strict_json(raw):
 def pairs(xs):
  out={}
  for k,v in xs:need(k not in out,'duplicate JSON key');out[k]=v
  return out
 def invalid(_):raise Refused('nonfinite JSON value')
 return json.loads(raw,object_pairs_hook=pairs,parse_constant=invalid)
def source_path(path):
 p=pathlib.Path(path).absolute();need('..' not in p.parts,'non-canonical path')
 for q in (p,*p.parents):
  st=q.lstat();need(not q.is_symlink() and not(getattr(st,'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',1024)),'symlink or reparse point refused')
 need(p.resolve(strict=True)==p,'path resolves elsewhere');return p
def stable_bytes(path,limit):
 p=source_path(path);before=p.stat();need(stat.S_ISREG(before.st_mode) and 0<before.st_size<=limit,'unsupported file or size limit exceeded');raw=p.read_bytes();after=p.stat()
 need((before.st_size,before.st_mtime_ns,before.st_ino,before.st_dev)==(after.st_size,after.st_mtime_ns,after.st_ino,after.st_dev) and len(raw)==before.st_size,'source changed while reading');return p,raw

def check_png(raw):
 need(len(raw)>=33 and raw[:8]==b'\x89PNG\r\n\x1a\n' and raw[8:16]==b'\x00\x00\x00\rIHDR','not a PNG image');w,h=struct.unpack('>II',raw[16:24]);need((w,h)==(2560,1600),'unsupported image resolution: required 2560x1600');return w,h

def mkdir_unique(parent,tag):
 parent.mkdir(parents=True,exist_ok=True);source_path(parent);p=parent/f'{tag}-{time.strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex[:12]}';p.mkdir();return p

def read_manifest(path,expected_sha=None):
 p,raw=stable_bytes(path,MAX_MANIFEST);need(p.suffix.casefold()=='.jsonl','select a JSONL archive manifest');digest=sha(raw)
 if expected_sha is not None:need(valid_sha(expected_sha) and digest==expected_sha,'manifest SHA256 mismatch')
 lines=raw.decode('utf-8-sig').splitlines();need(1<=len(lines)<=MAX_ROWS and all(x.strip() for x in lines),'manifest empty, blank line, or row limit exceeded');out={};digests=set()
 for ordinal,line in enumerate(lines,1):
  r=strict_json(line);need(type(r)is dict,'manifest row must be an object');rid=r.get('id');h=r.get('source_sha256');session=r.get('session_group')
  need(type(rid)is str and rid and rid==rid.strip() and rid not in out and valid_sha(h) and h not in digests,'duplicate or invalid frame identity')
  need(type(session)is str and session.startswith('archive:') and len(session)>8 and not session.startswith('archive:archive:') and r.get('archive_only',True) is True and r.get('action_permission',False) is False,'manifest row is not archive-only')
  need(type(r.get('width'))is int and type(r.get('height'))is int and (r['width'],r['height'])==(2560,1600),'unsupported archive resolution')
  image=r.get('image');need(type(image)is str and image,'archive image path missing');image_path=(p.parent/image).absolute();need(DATASET in image_path.parents and '..' not in image_path.parts and image_path.suffix.casefold()=='.png','manifest images must be PNGs in diagnostic dataset')
  out[rid]={'id':rid,'source_sha256':h,'session':session,'sequence':ordinal,'width':2560,'height':1600,'image':image_path};digests.add(h)
 return p,digest,out

def prepare_input(path,manifest_sha=None,frame_id=None):
 p=pathlib.Path(path);suffix=p.suffix.casefold()
 if suffix=='.png':
  need(manifest_sha is None and frame_id is None,'PNG selection does not use manifest options');original,raw=stable_bytes(p,MAX_PNG);check_png(raw);digest=sha(raw);folder=mkdir_unique(STAGING,'selected');copy=folder/'image.png';copy.write_bytes(raw);need(sha(copy.read_bytes())==digest,'staged PNG SHA mismatch');rid='selected-image'
  sess='archive:user-selected-'+folder.name;row={'id':rid,'image':str(copy),'source_sha256':digest,'session_group':sess,'width':2560,'height':1600,'archive_only':True,'action_permission':False,'readiness':'unknown','source':'explicit user-selected archived PNG'}
  manifest=folder/'manifest.jsonl';manifest.write_text(json.dumps(row,ensure_ascii=True)+'\n',encoding='utf-8');mp,msha,frames=read_manifest(manifest);expected=frames[rid];expected.update(original_path=original,original_sha=digest,manifest=mp,manifest_sha=msha,source_kind='user_selected_png');return expected
 need(suffix=='.jsonl','choose archived PNG or JSONL manifest');mp,msha,frames=read_manifest(p,manifest_sha)
 if frame_id is None:need(len(frames)==1,'manifest contains multiple frames: specify --id or choose a frame in GUI');frame_id=next(iter(frames))
 need(frame_id in frames,'frame ID not found in manifest');expected=frames[frame_id];image,raw=stable_bytes(expected['image'],MAX_PNG);check_png(raw);need(sha(raw)==expected['source_sha256'],'selected archive SHA256 mismatch');expected.update(image=image,original_path=image,original_sha=expected['source_sha256'],manifest=mp,manifest_sha=msha,source_kind='selected_manifest_frame');return expected

def verify_dependencies(stage,backend):
 need(sha(V2_SCHEMA_PATH.read_bytes())==V2_SCHEMA_SHA,'frozen V2 schema changed')
 need(stage in CPU,'unsupported CPU stage');script,digest,freeze,*_=CPU[stage];need(sha(script.read_bytes())==digest and sha((script.parent/('freeze.json' if stage==10 else '../stage7_screens/freeze.json')).read_bytes())==freeze,'frozen CPU diagnostic changed')
 if backend=='paired-experimental':
  need(sha(PAIR_FREEZE.read_bytes())==PAIR_FREEZE_SHA and sha(PAIR.read_bytes())==PAIR_SHA,'experimental paired runner changed; use CPU')
  need(sha((BENCH/'middleware/stage12_hybrid_ocr/candidate-freeze.json').read_bytes())==CANDIDATE_FREEZE_SHA,'experimental OCR candidate changed; use CPU')
 elif backend=='paired-stage13':
  need(sha(PAIR13.read_bytes())==PAIR13_SHA and sha((STAGE13_DIR/'candidate-freeze.json').read_bytes())==STAGE13_FREEZE_SHA and sha((STAGE13_DIR/'precision_reader.py').read_bytes())==STAGE13_READER_SHA,'Stage13 precision candidate changed; use CPU')
  need(sha(PAIR_FREEZE.read_bytes())==PAIR_FREEZE_SHA,'base Stage12 contract changed; use CPU')
 else:need(backend=='cpu','unsupported OCR backend')

def backend_args(stage,backend,manifest,manifest_sha,rid,out):
 verify_dependencies(stage,backend);need(valid_sha(manifest_sha) and isinstance(rid,str) and bool(rid),'invalid archive identity');common=['--manifest',str(manifest),'--manifest-sha',manifest_sha,'--out',str(out)]
 if backend=='cpu':return [sys.executable,'-B',str(CPU[stage][0]),*common,'--id',rid]
 runner,freeze=(PAIR13,STAGE13_FREEZE_SHA) if backend=='paired-stage13' else (PAIR,CANDIDATE_FREEZE_SHA)
 return [sys.executable,'-B',str(runner),*common,'--stages',str(stage),'--ids',rid,'--max-seconds','180','--candidate-freeze-sha',freeze]

# Windows Job Object owns the inert helper BEFORE the helper starts its backend.
# Kill-on-close covers descendants on timeouts, cancellation and parent exit.
class _BasicLimit(ctypes.Structure):
 _fields_=[('PerProcessUserTimeLimit',ctypes.c_longlong),('PerJobUserTimeLimit',ctypes.c_longlong),('LimitFlags',wintypes.DWORD),('MinimumWorkingSetSize',ctypes.c_size_t),('MaximumWorkingSetSize',ctypes.c_size_t),('ActiveProcessLimit',wintypes.DWORD),('Affinity',ctypes.c_size_t),('PriorityClass',wintypes.DWORD),('SchedulingClass',wintypes.DWORD)]
class _IO(ctypes.Structure):
 _fields_=[(x,ctypes.c_ulonglong) for x in ('ReadOperationCount','WriteOperationCount','OtherOperationCount','ReadTransferCount','WriteTransferCount','OtherTransferCount')]
class _ExtendedLimit(ctypes.Structure):
 _fields_=[('BasicLimitInformation',_BasicLimit),('IoInfo',_IO),('ProcessMemoryLimit',ctypes.c_size_t),('JobMemoryLimit',ctypes.c_size_t),('PeakProcessMemoryUsed',ctypes.c_size_t),('PeakJobMemoryUsed',ctypes.c_size_t)]
def job_name(token):
 need(type(token)is str and re.fullmatch('[a-f0-9]{32}',token) is not None,'invalid launch token');return 'Local\\EDAPArchiveDiagnostic_'+token

def worker_in_named_job(token):
 k=ctypes.WinDLL('kernel32',use_last_error=True);k.OpenJobObjectW.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.LPCWSTR];k.OpenJobObjectW.restype=wintypes.HANDLE;k.GetCurrentProcess.restype=wintypes.HANDLE;k.IsProcessInJob.argtypes=[wintypes.HANDLE,wintypes.HANDLE,ctypes.POINTER(wintypes.BOOL)];k.IsProcessInJob.restype=wintypes.BOOL;k.CloseHandle.argtypes=[wintypes.HANDLE];k.CloseHandle.restype=wintypes.BOOL
 h=k.OpenJobObjectW(0x0004,False,job_name(token))
 if not h:return False
 try:
  yes=wintypes.BOOL();return bool(k.IsProcessInJob(k.GetCurrentProcess(),h,ctypes.byref(yes)) and yes.value)
 finally:k.CloseHandle(h) # child never retains the job handle; parent kill-on-close remains effective

class Job:
 def __init__(self,token):
  need(os.name=='nt','Windows job containment unavailable');k=ctypes.WinDLL('kernel32',use_last_error=True);self.k=k
  k.CreateJobObjectW.argtypes=[ctypes.c_void_p,wintypes.LPCWSTR];k.CreateJobObjectW.restype=wintypes.HANDLE;k.SetInformationJobObject.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD];k.SetInformationJobObject.restype=wintypes.BOOL;k.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];k.OpenProcess.restype=wintypes.HANDLE;k.AssignProcessToJobObject.argtypes=[wintypes.HANDLE,wintypes.HANDLE];k.AssignProcessToJobObject.restype=wintypes.BOOL;k.CloseHandle.argtypes=[wintypes.HANDLE];k.CloseHandle.restype=wintypes.BOOL
  self.handle=k.CreateJobObjectW(None,job_name(token))
  if not self.handle:raise OSError(ctypes.get_last_error(),'CreateJobObject failed')
  try:
   info=_ExtendedLimit();info.BasicLimitInformation.LimitFlags=0x2000 # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
   if not k.SetInformationJobObject(self.handle,9,ctypes.byref(info),ctypes.sizeof(info)):raise OSError(ctypes.get_last_error(),'Job kill-on-close unavailable')
  except BaseException:self.close();raise
 def assign(self,pid):
  h=self.k.OpenProcess(0x100|0x1,False,pid) # SET_QUOTA | TERMINATE
  if not h:raise OSError(ctypes.get_last_error(),'OpenProcess failed')
  try:
   if not self.k.AssignProcessToJobObject(self.handle,h):raise OSError(ctypes.get_last_error(),'Cannot contain diagnostic worker; refused')
  finally:self.k.CloseHandle(h)
 def close(self):
  if self.handle:
   h=self.handle;self.handle=None;self.k.CloseHandle(h)


def run_contained(args,token,log,timeout,cancel=None):
 need(math.isfinite(timeout) and 0<timeout<=MAX_TIMEOUT,'invalid diagnostic timeout');job=Job(token);proc=None;assigned=False;start=time.monotonic()
 env=os.environ.copy();env.update(PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1',HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK='True');env['CUDA_VISIBLE_DEVICES']=''
 try:
  with pathlib.Path(log).open('xb') as f:
   proc=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=f,stderr=subprocess.STDOUT,cwd=str(BASE),env=env,creationflags=subprocess.CREATE_NO_WINDOW)
   job.assign(proc.pid);assigned=True
   proc.stdin.write((token+'\n').encode('ascii'));proc.stdin.flush();proc.stdin.close()
   while proc.poll() is None:
    if cancel is not None and cancel.is_set():raise Cancelled('cancelled; diagnostic worker tree stopped')
    if time.monotonic()-start>=timeout:raise Refused('diagnostic timeout; worker tree stopped')
    time.sleep(.08)
   return proc.returncode
 finally:
  job.close()
  if proc is not None:
   if not assigned and proc.poll() is None:proc.kill() # inert helper never received token
   if proc.stdin is not None and not proc.stdin.closed:proc.stdin.close()
   try:proc.wait(timeout=5)
   except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=5)

def safe_receipt(d,raw_bytes,v2,expected,stage):
 script,digest,freeze,producer_schema,producer_source=CPU[stage];need(type(d)is dict and d.get('schema')=='edap.archive.screen_diagnostic.v1' and d.get('status') in ('CANDIDATE','UNKNOWN','REFUSED'),'invalid diagnostic receipt')
 need(d.get('archive_only') is True and d.get('action_permission') is False and d.get('temporal_readiness')==d.get('independent_observation_state')==d.get('active_pane')==d.get('modal')=='UNKNOWN' and d.get('live_freshness')=='NOT_APPLICABLE_ARCHIVE' and d.get('captured_frames')==0,'unsafe diagnostic receipt claims')
 if stage==10:need(d.get('identity_scope')=='VISUAL_SHELL_CANDIDATE_ONLY','invalid identity scope')
 need(d.get('frame_id')==expected['id'] and d.get('source_sha256')==expected['source_sha256'] and d.get('manifest_sha256')==expected['manifest_sha'] and d.get('producer_freeze_sha256')==freeze,'diagnostic source identity mismatch')
 need(type(d.get('reason'))is str and d['reason'].strip(),'missing diagnostic reason')
 if d['status']=='REFUSED':need(d['screen']=='UNKNOWN' and d.get('prediction_sha256') is None and d.get('v2_observation') is None and raw_bytes is None and v2 is None,'refused diagnostic claims evidence');return 'UNKNOWN',d['reason'],False
 need(raw_bytes is not None and d.get('prediction_sha256')==sha(raw_bytes),'raw prediction digest mismatch');r=strict_json(raw_bytes)
 need(type(r)is dict and r.get('identity_scope','VISUAL_SHELL_CANDIDATE_ONLY')=='VISUAL_SHELL_CANDIDATE_ONLY' and r.get('live_freshness','NOT_APPLICABLE_ARCHIVE')=='NOT_APPLICABLE_ARCHIVE' and r.get('independent_observation_state','UNKNOWN')=='UNKNOWN','contradictory raw diagnostic authority')
 need(type(r)is dict and r.get('schema')==producer_schema and r.get('source_sha256')==expected['source_sha256'] and r.get('archive_only') is True and r.get('action_permission') is False and r.get('temporal_readiness')=='UNKNOWN' and pathlib.Path(r.get('image',''))==expected['image'],'raw producer source mismatch or authority')
 v=r.get('v2_projection');need(type(v)is dict and v==d.get('v2_observation') and v==v2,'diagnostic V2 mismatch')
 keys={'schema','frame','archive_only','profile_id','screen','active_pane','modal','source','confidence','controls','observation_only','independent_observation_state','actionable','classification_state','source_kind','layout_review_state'}
 need(set(v)==keys and v['schema']=='edap.ui.screen_observation.v2' and v['archive_only'] is True and v['observation_only'] is True and v['actionable'] is False and v['controls']==[] and v['independent_observation_state']==v['active_pane']==v['modal']=='UNKNOWN' and v['profile_id'] is None and v['confidence'] is None and v['source_kind']=='archive_model_candidate' and v['source']==producer_source and v['layout_review_state']=='DEV_FRAME_CONTEXT_ONLY','invalid V2 visual-shell authority')
 frame={'session':expected['session'],'window':None,'pid':None,'foreground_window':None,'client_rect':[0,0,2560,1600],'sequence':expected['sequence'],'captured_at':0,'sha256':expected['source_sha256'],'gui_focus':None};need(type(v['frame']) is dict and type(v['frame'].get('sequence')) is int and type(v['frame'].get('captured_at')) is int and v['frame']==frame,'mismatched or reminted archive frame')
 enum=strict_json(V2_SCHEMA_PATH.read_bytes())['properties']['screen']['enum'];s=v['screen'];need(type(s)is str and s in enum and s==d['screen']==r['screen'] and d['reason']==r['reason'] and v['classification_state']==('UNKNOWN' if s=='UNKNOWN' else 'CANDIDATE') and d['status']==('UNKNOWN' if s=='UNKNOWN' else 'CANDIDATE'),'diagnostic decision mismatch');return s,d['reason'],True

def load_json_file(path):return strict_json(stable_bytes(path,MAX_OUTPUT)[1])
def load_single_row(path):
 raw=stable_bytes(path,MAX_OUTPUT)[1];lines=raw.splitlines();need(len(lines)==1 and bool(lines[0].strip()),'expected exactly one diagnostic JSONL row');return lines[0],strict_json(lines[0])

def verify_backend_output(out,expected,stage,backend):
 if backend=='cpu':
  d=load_json_file(out/'diagnostic.json');rp=out/'raw-prediction.json';vp=out/'v2-observation.json'
  raw=stable_bytes(rp,MAX_OUTPUT)[1] if rp.is_file() else None;v2=load_json_file(vp) if vp.is_file() else None
  return safe_receipt(d,raw,v2,expected,stage),d
 candidate_freeze=STAGE13_FREEZE_SHA if backend=='paired-stage13' else CANDIDATE_FREEZE_SHA
 summary=load_json_file(out/'summary.json');need(summary.get('failure') is None and summary.get('worker_close_failure') is None and summary.get('manifest_sha256')==expected['manifest_sha'] and summary.get('candidate_freeze_sha256')==candidate_freeze and summary.get('frames_completed_total')==1 and summary.get('action_permission') is False,'paired run incomplete or invalid')
 meta=load_json_file(out/'engine'/'reader-meta.json');final=meta.get('worker_final',{});need(final.get('closed') is True and meta.get('archive_only') is True and meta.get('action_permission') is False and meta.get('candidate_freeze_sha256')==candidate_freeze,'paired worker close/source proof missing')
 if backend=='paired-stage13':
  need(meta.get('route')=='rec_strict_router' and final.get('meta',{}).get('rec',{}).get('options',{}).get('CUDAExecutionProvider',{}).get('use_tf32')=='0','Stage13 strict precision provider proof missing')
 folder=out/f'stage{stage}';_,d=load_single_row(folder/'candidate-diagnostics.jsonl');rr=folder/'candidate-raw-predictions.jsonl';raw=None if rr.stat().st_size==0 else load_single_row(rr)[0]
 result=safe_receipt(d,raw,d.get('v2_observation'),expected,stage);_,cmp=load_single_row(out/'comparisons.jsonl')
 need(cmp.get('frame_id')==expected['id'] and cmp.get('source_sha256')==expected['source_sha256'] and cmp.get('action_permission') is False and cmp.get('temporal_readiness')=='UNKNOWN','paired comparison source mismatch')
 if backend=='paired-stage13':
  det=cmp.get('actual_candidate_det_routes');rec=cmp.get('actual_candidate_rec_routes');need(type(det)is dict and type(rec)is dict and set(det)<={'cpu'} and set(rec)<={'cpu','cuda_tf32_off'} and all(type(n)is int and n>=0 for n in list(det.values())+list(rec.values())),'Stage13 actual route counts invalid')
  if rec.get('cuda_tf32_off',0)>0:need(final.get('meta',{}).get('rec',{}).get('profile_node_event_provider_counts',{}).get('CUDAExecutionProvider',0)>0,'Stage13 GPU route missing CUDA profile evidence')
 if result[2]:need(cmp.get('strict_full_parity') is True and cmp.get('paired_crop_refused')==0 and cmp.get('candidate_refusal') is None,'paired candidate divergence')
 else:need(cmp.get('strict_full_parity') is False,'refusal cannot claim strict parity')
 return result,d

def run_diagnostic(source,*,stage=10,backend='cpu',manifest_sha=None,frame_id=None,timeout=90,cancel=None):
 # Local report folder exists only under this dedicated run tree, even if input refuses.
 run=mkdir_unique(RUNS,'diagnostic');report={'schema':SCHEMA,'status':'REFUSED','screen':'UNKNOWN','reason':'not evaluated','backend':backend,'stage':stage,'identity_scope':'VISUAL_SHELL_CANDIDATE_ONLY','archive_only':True,'action_permission':False,'temporal_readiness':'UNKNOWN','independent_observation_state':'UNKNOWN','controls':[],'live_freshness':'NOT_APPLICABLE_ARCHIVE','captured_frames':0,'report_path':str(run/'report.json')};
 if backend=='paired-experimental':report.update(experimental_backend_version='Stage12 legacy CPU-det/CUDA TF32-default paired diagnostic',experimental_note='Prior paired evaluation refused 16/72 candidate frames; not a production replacement. No fallback.')
 elif backend=='paired-stage13':report.update(experimental_backend_version='Stage13 strict exact-shape TF32-off recognition router, paired reference',experimental_note='Experimental; CPU detector, GPU only measured exact shape allowlist, other shapes CPU. Paired checks mandatory. Cold latency not guaranteed; no fallback or production replacement.')
 started=time.monotonic()
 try:
  need(type(stage)is int and stage in CPU and backend in BACKENDS,'unsupported diagnostic configuration');need(type(timeout)in(float,int) and math.isfinite(timeout) and 5<=timeout<=MAX_TIMEOUT,'timeout must be 5..180 seconds');verify_dependencies(stage,backend);expected=prepare_input(source,manifest_sha,frame_id)
  report.update(source_sha256=expected['source_sha256'],manifest_sha256=expected['manifest_sha'],frame_id=expected['id'],source_kind=expected['source_kind'],session=expected['session'],client_rect=[0,0,2560,1600],original_archive_path=str(expected['original_path']))
  if cancel is not None and cancel.is_set():raise Cancelled('cancelled before launching diagnostic')
  # Only this inert helper starts the fixed backend, after containment and token.
  token=uuid.uuid4().hex;out=run/'backend';argv=[sys.executable,'-B',str(pathlib.Path(__file__).resolve()),'--internal-worker','--token',token,'--stage',str(stage),'--backend',backend,'--manifest',str(expected['manifest']),'--manifest-sha',expected['manifest_sha'],'--id',expected['id'],'--out',str(out)]
  rc=run_contained(argv,token,run/'worker.log',timeout,cancel);report['worker_exit_code']=rc
  if rc!=0:
   # CPU may emit a verified explicit refusal (no raw/V2); expose its reason if available.
   if backend=='cpu' and (out/'diagnostic.json').is_file():
    try:
     (s,reason,accepted),d=verify_backend_output(out,expected,stage,backend)
     if not accepted:raise Refused(reason)
    except Refused:raise
    except Exception:pass
   raise Refused('diagnostic worker refused or failed; see local worker.log')
  (s,reason,accepted),d=verify_backend_output(out,expected,stage,backend)
  # Detect changes to original user selection as well as immutable staged input/manifest.
  need(sha(stable_bytes(expected['manifest'],MAX_MANIFEST)[1])==expected['manifest_sha'] and sha(stable_bytes(expected['image'],MAX_PNG)[1])==expected['source_sha256'] and sha(stable_bytes(expected['original_path'],MAX_PNG)[1])==expected['original_sha'],'source changed after diagnostic')
  if backend=='paired-stage13':
   _,cmp=load_single_row(out/'comparisons.jsonl');report.update(actual_candidate_det_routes=cmp.get('actual_candidate_det_routes',{}),actual_candidate_rec_routes=cmp.get('actual_candidate_rec_routes',{}),paired_crop_count=cmp.get('paired_crop_count'),paired_crop_refused=cmp.get('paired_crop_refused'))
  report.update(status=('CANDIDATE' if s!='UNKNOWN' else 'UNKNOWN') if accepted else 'REFUSED',screen=s if accepted else 'UNKNOWN',reason=reason,backend_receipt_status=d['status'],backend_receipt_sha256=sha(json.dumps(d,sort_keys=True,ensure_ascii=True).encode()),backend_artifact_path=str(out))
 except (Exception,KeyboardInterrupt) as e:report.update(status='REFUSED',screen='UNKNOWN',reason=str(e) or type(e).__name__)
 report['elapsed_seconds']=time.monotonic()-started;(run/'report.json').write_text(json_dump(report),encoding='utf-8');return report

def internal_worker(argv):
 p=argparse.ArgumentParser(add_help=False);p.add_argument('--token',required=True);p.add_argument('--stage',type=int,choices=[9,10],required=True);p.add_argument('--backend',choices=BACKENDS,required=True);p.add_argument('--manifest',type=pathlib.Path,required=True);p.add_argument('--manifest-sha',required=True);p.add_argument('--id',required=True);p.add_argument('--out',type=pathlib.Path,required=True);a=p.parse_args(argv);need(re.fullmatch('[a-f0-9]{32}',a.token) is not None and sys.stdin.readline().strip()==a.token,'worker launch token missing');need(worker_in_named_job(a.token),'worker not in its diagnostic job; refused');need(RUNS.resolve() in a.out.parent.resolve().parents or a.out.parent.resolve()==RUNS.resolve(),'worker output outside diagnostic runs');args=backend_args(a.stage,a.backend,a.manifest,a.manifest_sha,a.id,a.out);return subprocess.call(args,cwd=str(BASE),creationflags=subprocess.CREATE_NO_WINDOW)


def gui():
 import tkinter as tk
 import queue
 from tkinter import ttk,filedialog,messagebox
 root=tk.Tk();root.title('EDAPGui — архивная диагностика (только чтение)');root.geometry('750x490');root.minsize(630,430)
 panel=ttk.Frame(root,padding=14);panel.pack(fill='both',expand=True);panel.columnconfigure(1,weight=1);panel.rowconfigure(8,weight=1)
 ttk.Label(panel,text='Диагностика архивного интерфейса',font=('Segoe UI',15,'bold')).grid(row=0,column=0,columnspan=3,sticky='w',pady=(0,8))
 ttk.Label(panel,text='PNG 2560×1600 или JSONL. Без подключения к игре, без управления.',wraplength=650).grid(row=1,column=0,columnspan=3,sticky='w',pady=(0,10))
 selection=tk.StringVar();frame_id=tk.StringVar();stage_var=tk.StringVar(value='10');backend_var=tk.StringVar(value='cpu');status=tk.StringVar(value='Выберите архивный файл.');manifest_pin=None;cancel=threading.Event();results=queue.Queue();active=False;closing=False;last_report=None
 ttk.Label(panel,text='Архив').grid(row=2,column=0,sticky='w');entry=ttk.Entry(panel,textvariable=selection,state='readonly');entry.grid(row=2,column=1,sticky='ew',padx=5)
 ttk.Label(panel,text='Кадр').grid(row=3,column=0,sticky='w');combo=ttk.Combobox(panel,textvariable=frame_id,state='disabled');combo.grid(row=3,column=1,columnspan=2,sticky='ew',padx=5,pady=4)
 ttk.Label(panel,text='Профиль').grid(row=4,column=0,sticky='w');stage_box=ttk.Combobox(panel,textvariable=stage_var,values=('10','9'),state='readonly',width=8);stage_box.grid(row=4,column=1,sticky='w',padx=5)
 ttk.Label(panel,text='OCR').grid(row=5,column=0,sticky='w');backend_box=ttk.Combobox(panel,textvariable=backend_var,values=BACKENDS,state='readonly');backend_box.grid(row=5,column=1,sticky='w',padx=5,pady=4)
 ttk.Label(panel,text='CPU — основной; paired-stage13 — эксперимент с точными формами и CPU для остальных; paired-experimental — старый Stage12.',wraplength=650).grid(row=6,column=0,columnspan=3,sticky='w',pady=4)
 ttk.Label(panel,textvariable=status,wraplength=660).grid(row=7,column=0,columnspan=3,sticky='w',pady=6)
 output=tk.Text(panel,height=9,wrap='word',state='disabled');output.grid(row=8,column=0,columnspan=3,sticky='nsew')
 def show(msg):output.config(state='normal');output.delete('1.0','end');output.insert('1.0',msg);output.config(state='disabled')
 def choose():
  nonlocal manifest_pin
  path=filedialog.askopenfilename(title='Выберите архивный PNG или JSONL',filetypes=[('Архивные изображения и манифесты','*.png *.jsonl'),('PNG','*.png'),('JSONL','*.jsonl')]);
  if not path:return
  try:
   pin=None;ids=[]
   if pathlib.Path(path).suffix.casefold()=='.jsonl':_,pin,rows=read_manifest(path);ids=list(rows)
   else:need(pathlib.Path(path).suffix.casefold()=='.png','выберите PNG или JSONL')
   selection.set(path);manifest_pin=pin;combo.config(values=ids,state='readonly' if ids else 'disabled');frame_id.set(ids[0] if ids else '');status.set('Файл выбран. Нажмите «Проверить архив».');show('')
  except Exception as e:status.set('Отказ: '+str(e))
 def done(result):
  nonlocal active,last_report
  active=False;last_report=result;status.set('Готово: '+result['status']);show('Экран: '+result['screen']+'\nПричина: '+result['reason']+'\nГотовность к действию: UNKNOWN\nУправляющих полномочий нет.\n\n'+result['report_path']);open_btn.config(state='normal' if result.get('report_path') else 'disabled');browse.config(state='normal');start_btn.config(state='normal');stage_box.config(state='readonly');backend_box.config(state='readonly');combo.config(state='readonly' if manifest_pin else 'disabled');cancel_btn.config(state='disabled')
  if closing:root.destroy()
 def start():
  nonlocal active,last_report
  if not selection.get():status.set('Сначала выберите архив.');return
  if backend_var.get()!='cpu':
   note=('Stage13: CPU для неизвестных форм, холодная задержка не гарантируется.' if backend_var.get()=='paired-stage13' else 'Старый Stage12: 16 отказов из 72.')+' Парная проверка обязательна; при расхождении UNKNOWN/отказ. CPU остаётся основным.'
   if not messagebox.askyesno('Экспериментальный OCR',note):return
  args=(selection.get(),int(stage_var.get()),backend_var.get(),manifest_pin,frame_id.get() or None);cancel.clear();active=True;last_report=None;browse.config(state='disabled');start_btn.config(state='disabled');stage_box.config(state='disabled');backend_box.config(state='disabled');combo.config(state='disabled');open_btn.config(state='disabled');cancel_btn.config(state='normal');status.set('Архивная проверка… лимит 120 секунд.');show('')
  def work():
   try:r=run_diagnostic(args[0],stage=args[1],backend=args[2],manifest_sha=args[3],frame_id=args[4],timeout=120,cancel=cancel)
   except Exception as e:r={'status':'REFUSED','screen':'UNKNOWN','reason':str(e),'report_path':''}
   # Worker never touches Tk; main thread polls queue.
   results.put(r)
  threading.Thread(target=work,daemon=False).start()
 def poll_results():
  try:r=results.get_nowait()
  except queue.Empty:root.after(100,poll_results);return
  done(r)
  if not closing:root.after(100,poll_results)
 def request_cancel():cancel.set();status.set('Остановка диагностического процесса…')
 def close():
  nonlocal closing
  if active:closing=True;request_cancel()
  else:root.destroy()
 def open_report():
  if last_report and last_report.get('report_path') and pathlib.Path(last_report['report_path']).is_file():os.startfile(last_report['report_path'])
 browse=ttk.Button(panel,text='Обзор…',command=choose);browse.grid(row=2,column=2,sticky='e');bar=ttk.Frame(panel);bar.grid(row=9,column=0,columnspan=3,sticky='w',pady=(10,0));start_btn=ttk.Button(bar,text='Проверить архив',command=start);start_btn.pack(side='left');cancel_btn=ttk.Button(bar,text='Отменить',command=request_cancel,state='disabled');cancel_btn.pack(side='left',padx=6);open_btn=ttk.Button(bar,text='Открыть отчёт',command=open_report,state='disabled');open_btn.pack(side='left');root.protocol('WM_DELETE_WINDOW',close);root.after(100,poll_results);root.mainloop();return 0

def launch_gui_process():
 """Optional host GUI button helper: only spawn the standalone archive picker."""
 exe=BASE/'venv'/'Scripts'/'python.exe';need(exe.is_file(),'EDAPGui Python missing');return subprocess.Popen([str(exe),'-B',str(pathlib.Path(__file__).resolve()),'--gui'],cwd=str(BASE),creationflags=subprocess.CREATE_NO_WINDOW)

def main(argv=None):
 argv=sys.argv[1:] if argv is None else argv
 if argv and argv[0]=='--internal-worker':
  try:return internal_worker(argv[1:])
  except Exception as e:print('Diagnostic worker refused:',e,file=sys.stderr);return 2
 p=argparse.ArgumentParser(description='EDAPGui read-only archive screen diagnostics. No capture, game input or live action path.');m=p.add_mutually_exclusive_group();m.add_argument('--gui',action='store_true',help='open separate archive picker');m.add_argument('--file',type=pathlib.Path,help='explicit archived PNG (2560x1600) or JSONL manifest');p.add_argument('--manifest-sha',help='optional externally pinned manifest SHA256');p.add_argument('--id',help='frame ID when manifest has multiple frames');p.add_argument('--stage',type=int,choices=[9,10],default=10,help='screen profile (default 10)');p.add_argument('--backend',choices=BACKENDS,default='cpu',help='CPU default; paired-stage13 is optional strict-shape precision pair; paired-experimental is legacy Stage12; both fail closed');p.add_argument('--confirm-experimental',action='store_true',help='required explicit opt-in for paired CPU+GPU experimental backend');p.add_argument('--timeout',type=float,default=90,help='bounded seconds, 5..180');a=p.parse_args(argv)
 if a.file is None:
  if any((a.manifest_sha,a.id,a.confirm_experimental,a.backend!='cpu',a.stage!=10,a.timeout!=90)):p.error('CLI options require --file')
  return gui()
 if a.backend!='cpu' and not a.confirm_experimental:p.error('paired experimental backend requires --confirm-experimental')
 r=run_diagnostic(a.file,stage=a.stage,backend=a.backend,manifest_sha=a.manifest_sha,frame_id=a.id,timeout=a.timeout);print(json_dump(r));return 2 if r['status']=='REFUSED' else 0
if __name__=='__main__':raise SystemExit(main())
