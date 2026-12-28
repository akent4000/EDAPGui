"""Bounded experimental native departure for the explicitly designated Type-6.
Preview by default. No flight/steering/market keys or automatic retry.
Only the already-selected native Auto Launch can be committed once per
journal dock baseline. Route must agree across the fresh game files.
"""
import argparse,json,os,time,hashlib
from pathlib import Path
import cv2
from game_hud_diagnostic import live_frame,windows_reader,validate_window,status_snapshot,record
from trade_snapshot_adapter import initial_cursor,read_events,timestamp,Rejected
from jump_validation_lab import System
from elite_task_plan import Stage
from departure_task_runtime import DepartureTarget,View,LaunchProof,prepare,dispatch_once,read_baseline
from departure_fixture_recognition import frame_digest,launch_proof,LABEL,HENNEPIN_STATION
from nav_fixture_recognition import standalone_ocr
from departure_proof_revalidation import create_reference,refresh_proof
ROOT=Path(__file__).resolve().parent
DIR=Path.home()/'Saved Games'/'Frontier Developments'/'Elite Dangerous'
TARGET=DepartureTarget(System('Pegasi Sector ID-G a12-3',58129697753944),
    "Havilland's Inheritance",4262249475,12,'type6',System('Anandini',5581209342674),'DEMO-T6')
STAGE=Stage('fly_to_system',TARGET.next_system.name)
def route_status():
    raw=json.loads((DIR/'NavRoute.json').read_text(encoding='utf-8-sig'))
    expected=[(TARGET.current.name,TARGET.current.address),(TARGET.next_system.name,TARGET.next_system.address)]
    if raw.get('event')!='NavRoute' or [(r.get('StarSystem'),r.get('SystemAddress')) for r in raw.get('Route',[])]!=expected:
        raise Rejected('exact single-hop route missing')
    s=status_snapshot(); dst=s.get('Destination') or {}
    if s.get('GuiFocus')!=0 or dst.get('System')!=TARGET.next_system.address or dst.get('Name')!=TARGET.next_system.name or timestamp(s.get('timestamp'))<timestamp(raw.get('timestamp')):
        raise Rejected('current exact route/flight focus unconfirmed')
    return raw,s
def baseline():
    batch=read_events(DIR,initial_cursor(DIR))
    return read_baseline(TARGET,STAGE,batch),batch
def capture(ocr,b):
    # Re-check all context around a genuine game-only capture and OCR.
    raw,s=route_status()
    frame,t,w=live_frame(); img=cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR)
    batch=read_events(DIR,b.cursor)
    if batch.cursor!=b.cursor or batch.pending_line or batch.capped: raise Rejected('new journal events during preview')
    v=View(t,frame_digest(img),w.hwnd,w.hwnd,s,TARGET.current,b.ship_id,b.cursor)
    proof=launch_proof(img,ocr,v,b)
    if proof is None: raise Rejected('exact selected Auto Launch OCR missing')
    raw2,s2=route_status()
    if raw2!=raw or s2!=s or windows_reader()!=w: raise Rejected('route/status/window changed during OCR')
    ref=create_reference(img,v,proof,b,raw,time.monotonic(),wall_time=time.time())
    # New actual frame, not a rebadged OCR capture. Retain proof only with
    # independently unique selection and nearly identical glyph geometry.
    # At most four read-only captures, while the original OCR reference
    # remains fresh. Never repeat an input or loosen/circumvent a mask gate.
    failures=[]
    for attempt in range(4):
        raw3,s3=route_status()
        frame2,t2,w2=live_frame()
        img2=cv2.cvtColor(frame2,cv2.COLOR_BGRA2BGR)
        batch2=read_events(DIR,b.cursor)
        if batch2.cursor!=b.cursor or batch2.pending_line or batch2.capped or w2!=w:
            raise Rejected('journal or window changed during revalidation')
        fresh=View(t2,frame_digest(img2),w2.hwnd,w2.hwnd,s3,TARGET.current,b.ship_id,b.cursor)
        refreshed=refresh_proof(ref,img2,fresh,b,raw3,time.monotonic(),wall_time=time.time())
        if refreshed.proof is None:
            failures.append(refreshed.reason)
            if refreshed.reason.startswith('reference_mask_changed:'):
                continue
            raise Rejected('fresh visual proof refused: '+refreshed.reason)
        raw4,s4=route_status()
        if raw4!=raw3 or s4!=s3 or windows_reader()!=w2:
            raise Rejected('route/status/window changed during revalidation')
        now=time.monotonic()
        cp=prepare(b,fresh,refreshed.proof,now,wall_time=time.time(),timeout=120)
        return cp,fresh,refreshed.proof,frame2
    raise Rejected('four read-only frames refused: '+','.join(failures))
def capture_direct_hennepin(model,b):
    # Explicit, calibrated Type6-only experiment. Independent recognition of
    # all selected action and station glyphs on the ACTUAL current frame, not
    # similarity to a saved screenshot or a relaxed freshness threshold.
    from departure_direct_preview import inspect
    if (b.target!=TARGET or b.ship_id!=12 or TARGET.ship_type!='type6' or
        TARGET.station!=HENNEPIN_STATION or TARGET.current.address!=5581209342674 or TARGET.market_id!=3226702336):
        raise Rejected('direct departure calibration only for exact Hennepin Type6')
    raw,s=route_status(); frame,t,w=live_frame(); img=cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR)
    validate_window(w); result=inspect(img,model,TARGET.station)
    digest=frame_digest(img)
    if result.get('verified') is not True or result.get('action')!='native_auto_launch' or result.get('frame_id')!=digest:
        raise Rejected('exact direct departure OCR missing')
    raw2,s2=route_status(); tail=read_events(DIR,b.cursor)
    if raw2!=raw or s2!=s or windows_reader()!=w or tail.cursor!=b.cursor or tail.pending_line or tail.capped:
        raise Rejected('route/status/window/journal changed during direct OCR')
    v=View(t,digest,w.hwnd,w.hwnd,s,b.target.current,b.ship_id,b.cursor)
    proof=LaunchProof(digest,t,LABEL,LABEL,'native_auto_launch',True,True,True,True,'Hennepin Type6 current full action row + two exact independent station word crops, direct Cyrillic oneDNN')
    cp=prepare(b,v,proof,time.monotonic(),wall_time=time.time(),timeout=120)
    return cp,v,proof,frame

def capture_with_retry(o,b):
    # A fresh OCR miss is not an input attempt. At most three independent,
    # complete previews, each with the same exact baseline and its own proof.
    # Any change in state, journal or identity aborts; never retry a dispatch.
    for preview_attempt in range(3):
        try:
            return capture(o,b)
        except Rejected as exc:
            if str(exc)!='exact selected Auto Launch OCR missing' or preview_attempt==2:
                raise
            if baseline()[0]!=b: raise Rejected('departure baseline changed during OCR retry')

def write_once(path,data):
    with open(path,'xb') as f:
        f.write(json.dumps(data,ensure_ascii=True,sort_keys=True).encode());f.flush();os.fsync(f.fileno())
def explicit_target(args):
    fields=(args.origin_system,args.origin_address,args.station,args.market_id,args.next_system,args.next_address)
    if all(x is None for x in fields): return TARGET
    if any(x is None for x in fields): raise Rejected('all six exact route identity fields are required')
    origin,address,station,market,destination,destination_address=fields
    if any(not isinstance(x,str) or not x or x.strip()!=x or len(x)>120 for x in (origin,station,destination)):
        raise Rejected('invalid explicit route label')
    if any(type(x) is not int or x<=0 or x>2**64-1 for x in (address,market,destination_address)) or address==destination_address or origin==destination:
        raise Rejected('invalid explicit route identity')
    return DepartureTarget(System(origin,address),station,market,12,'type6',System(destination,destination_address),'DEMO-T6')

def main():
    global TARGET,STAGE
    a=argparse.ArgumentParser(description=__doc__);a.add_argument('--execute',action='store_true')
    a.add_argument('--direct-hennepin',action='store_true',help='Use strictly calibrated Hennepin Type6 direct OCR path');a.add_argument('--origin-system');a.add_argument('--origin-address',type=int);a.add_argument('--station');a.add_argument('--market-id',type=int);a.add_argument('--next-system');a.add_argument('--next-address',type=int)
    args=a.parse_args(); TARGET=explicit_target(args); STAGE=Stage('fly_to_system',TARGET.next_system.name)
    route_status()
    if args.direct_hennepin:
        from departure_direct_preview import model_factory,inspect
        if TARGET.station!=HENNEPIN_STATION or TARGET.current.address!=5581209342674 or TARGET.market_id!=3226702336:
            raise Rejected('direct departure calibration only for exact Hennepin Type6')
        o=model_factory(True)
        frame,t,w=live_frame(); warm=inspect(cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR),o,TARGET.station)
    else:
        o=standalone_ocr()
        frame,t,w=live_frame()
        from departure_fixture_recognition import inspect_launch
        warm=inspect_launch(cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR),o,TARGET.station)
    if not warm.get('verified'): raise Rejected('initial preview did not verify Auto Launch')
    b,_=baseline()
    cp,v,proof,frame=capture_direct_hennepin(o,b) if args.direct_hennepin else capture_with_retry(o,b)
    print(json.dumps({'preview':True,'execute':args.execute,'age_s':round(time.monotonic()-v.captured_at,3),'phase':cp.phase.value,'route':TARGET.next_system.name,'ship_id':b.ship_id}),flush=True)
    if not args.execute: return
    root=ROOT/'runs'/'departure-live';root.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256((b.location_event+':'+str(b.ship_id)).encode()).hexdigest()
    marker=root/(identity+'.issued.json')
    def cas(expected,replacement):
        # only one physical action per dock baseline: leave durable marker on every outcome
        try:write_once(marker,replacement.to_dict());return True
        except FileExistsError:return False
    def launch(token):
        from directinput import PressKey,ReleaseKey,SCANCODE
        validate_window(windows_reader())
        n,s=route_status()
        if s!=v.status or read_events(DIR,b.cursor).cursor!=b.cursor: raise Rejected('changed before single input')
        if time.monotonic()-v.captured_at>.5: raise Rejected('stale proof before single input')
        k=SCANCODE['Key_Space']; PressKey(k)
        try:time.sleep(.15)
        finally:ReleaseKey(k)
    issued=dispatch_once(cp,v,proof,time.monotonic(),wall_time=time.time(),cas=cas,launch_once=launch)
    print(json.dumps({'phase':issued.phase.value,'reason':issued.reason,'marker':str(marker)}),flush=True)
    if issued.phase.value!='issued':return
    # Observe only. Gather native auto-launch and clear-cockpit game frames; no further commands.
    start=time.monotonic(); idx=0; raw_cursor=b.cursor
    while time.monotonic()-start<70:
        try:
            frame,t,w=live_frame(); s=status_snapshot(); batch=read_events(DIR,raw_cursor)
            if batch.pending_line or batch.capped: raise Rejected('incomplete journal')
            raw_cursor=batch.cursor
            fname=record(frame)
            print(json.dumps({'elapsed':round(t-start,2),'file':fname,'status':s,'events':[r.data for r in batch.records if r.data.get('event') in ('Undocked','Docked','Died','SupercruiseEntry','FSDJump')]}),flush=True)
            idx+=1
        except Exception as e:
            print(json.dumps({'observation_error':str(e)}),flush=True);break
        time.sleep(2.5)
if __name__=='__main__':
    try:main()
    except Exception as e:
        print(json.dumps({'blocked':str(e),'type':type(e).__name__}),flush=True);raise SystemExit(1)
