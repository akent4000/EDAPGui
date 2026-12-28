"""Read-only Type-9 current dock quick-service label review. Never an authorization."""
import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import time

import cv2
import numpy as np
from game_hud_diagnostic import Window,validate_window
from jump_runtime_adapter import _latest_session_cursor,_stable_json
from trade_snapshot_adapter import read_events,journal_files,timestamp
from live_hud_profile import resolve_profile
from type9_full_service_candidate import Type9FullProofCandidate,ACTIONS,profile_matches
from station_service_runtime import FullProof,frame_digest,DOCKED,MAIN,UNSAFE
from station_service_recognition import already_full

MAX_RECORDS=5000
MAX_AGE=1.5
SHAPE=(1600,2560)
HEX=re.compile(r'[a-f0-9]{64}')
# Any of these after the actual Docked event breaks the uninterrupted visit.
INTERRUPT=frozenset(('LoadGame','Commander','Shutdown','Undocked','SupercruiseEntry',
    'SupercruiseExit','StartJump','FSDJump','CarrierJump','Died','Resurrect','ShipyardSwap',
    'ShipyardBuy','ShipyardNew','Liftoff','Touchdown','Embark','Disembark'))
UNSAFE_FLAGS=UNSAFE|(1<<6)|(1<<10)|(1<<20)|(1<<25)|(1<<26)
UNSAFE_FLAGS2=sum(1<<n for n in (0,1,2,3,4,12,13,14,15,17,18,19,20,21))

class ReviewBlocked(RuntimeError):
    """Fixed diagnostic codes only; never raw file, OCR or journal content."""

def require(condition,reason):
    if not condition:raise ReviewBlocked(reason)

@dataclass(frozen=True)
class Scope:
    profile_id:str
    system:str
    address:int
    station:str
    market:int

def scope_from(raw):
    require(type(raw) is dict and set(raw)=={'schema_version','profile_id','system','system_address','station','market_id'}
            and type(raw['schema_version']) is int and raw['schema_version']==1,
            'review_calibration_missing_or_invalid')
    require(type(raw['profile_id']) is str and HEX.fullmatch(raw['profile_id']) is not None
            and all(type(raw[k]) is str and 0<len(raw[k])<=128 and raw[k].strip()==raw[k] for k in ('system','station'))
            and all(type(raw[k]) is int and raw[k]>0 for k in ('system_address','market_id')),
            'review_calibration_missing_or_invalid')
    return Scope(raw['profile_id'],raw['system'],raw['system_address'],raw['station'],raw['market_id'])

def meta(directory,start):
    """Whole current session file identities; detect rotation/changes, no raw export."""
    paths=journal_files(directory)
    idx=next((i for i,p in enumerate(paths) if p.name==start.file),None)
    require(idx is not None,'journal_session_changed')
    out=[]
    for p in paths[idx:]:
        st=p.stat()
        out.append((p.name,st.st_ino,st.st_size,st.st_mtime_ns))
    return tuple(out)

def dock_matches(d,s):
    return (d.get('SystemAddress')==s.address and d.get('StarSystem')==s.system
            and d.get('StationName')==s.station and d.get('MarketID')==s.market
            and not any(d.get(k) for k in ('Taxi','Multicrew','OnFoot')))

@dataclass(frozen=True)
class DockContext:
    start:object
    cursor:object
    files:tuple
    dock_stamp:int
    ship_id:int
    ship_ident:str

def dock_context(directory,scope,wall):
    start=_latest_session_cursor(directory)
    files=meta(directory,start)
    batch=read_events(directory,start,max_records=MAX_RECORDS)
    require(not batch.capped and not batch.pending_line and batch.records
            and files==meta(directory,start) and _latest_session_cursor(directory)==start,
            'journal_incomplete_or_changed')
    session_idx=max((i for i,r in enumerate(batch.records) if r.data.get('event')=='LoadGame'),default=-1)
    require(session_idx>=0,'current_session_unverified')
    rows=batch.records[session_idx:]
    dock_i=max((i for i,r in enumerate(rows) if r.data.get('event')=='Docked'),default=-1)
    require(dock_i>0,'actual_current_dock_missing')
    dock=rows[dock_i]
    require(dock_matches(dock.data,scope),'dock_station_mismatch')
    require(0<=wall-dock.time and rows[0].time<=dock.time,'dock_clock_unverified')
    # Bind the actual visit to a known Type9 loadout from *before* Docked.
    loadout_i=max((i for i,r in enumerate(rows[:dock_i]) if r.data.get('event')=='Loadout'),default=-1)
    require(loadout_i>=0,'type9_loadout_missing')
    loadout=rows[loadout_i].data
    sid=loadout.get('ShipID');ident=loadout.get('ShipIdent')
    require(loadout.get('Ship')=='type9' and type(sid) is int and sid>=0
            and type(ident) is str and bool(ident),'type9_ship_unverified')
    require(not any(r.data.get('event') in ('ShipyardSwap','ShipyardBuy','ShipyardNew','Shutdown','Died','Resurrect')
                    for r in rows[loadout_i+1:dock_i]),'type9_ship_changed')
    for r in rows[dock_i+1:]:
        d=r.data;k=d.get('event')
        require(k not in INTERRUPT,'dock_visit_interrupted')
        if k=='Location':
            require(d.get('Docked') is True and dock_matches(d,scope),'dock_visit_interrupted')
        if k=='Loadout':
            require((d.get('Ship'),d.get('ShipID'),d.get('ShipIdent'))==('type9',sid,ident),
                    'type9_ship_changed')
    return DockContext(start,batch.cursor,files,dock.time,sid,ident)

def journal_unchanged(directory,context):
    require(_latest_session_cursor(directory)==context.start
            and meta(directory,context.start)==context.files,'journal_advanced_or_rotated')
    tail=read_events(directory,context.cursor,max_records=1)
    require(not tail.records and not tail.pending_line and not tail.capped
            and tail.cursor==context.cursor and meta(directory,context.start)==context.files,
            'journal_advanced_or_rotated')

def status_checked(snapshot,scope,context,wall):
    require(type(snapshot) is tuple and len(snapshot)==2,'status_unavailable')
    d,mtime=snapshot
    require(type(d) is dict and type(mtime) in (float,int) and math.isfinite(mtime),
            'status_unavailable')
    flags=d.get('Flags');f2=d.get('Flags2');dest=d.get('Destination');bal=d.get('Balance')
    require(type(flags) is int and type(f2) is int and flags&DOCKED and flags&MAIN
            and not flags&UNSAFE_FLAGS and not f2&UNSAFE_FLAGS2
            and type(d.get('GuiFocus')) is int and d['GuiFocus']==0
            and type(dest) is dict and dest.get('System')==scope.address and dest.get('Name')==scope.station
            and type(bal) is int and bal>=0,'status_dock_or_cockpit_mismatch')
    stamp=timestamp(d.get('timestamp'))
    # No arbitrary freshness age on stable docked Status.json: it may remain
    # unchanged for hours. Both authentic timestamp and mtime must postdate the
    # actual visit, not be in the future, and remain exact across the review.
    require(context.dock_stamp<=stamp<=wall and context.dock_stamp<=mtime<=wall,
            'status_predates_dock_or_future')
    return snapshot

def diagnostic(action,reason,*,age=None):
    out={'diagnostic_only':True,'authorization':False,'selected_full_label':reason=='selected_full_label_observed',
         'action':action if action in ACTIONS else None,'result':reason}
    if age is not None:out['age_ms']=round(age*1000)
    return out

def review(*,action,directory,graphics,scope_reader,capture,window_reader,ocr,
           status_reader=None,profile_resolver=resolve_profile,mono=time.monotonic,wall=time.time,repair_line=None):
    """One explicit review with injectable read-only adapters; no action callbacks."""
    try:
        require(action in ACTIONS,'unsupported_service')
        directory=Path(directory);graphics=Path(graphics)
        scope_snapshot=scope_reader()
        scope=scope_from(scope_snapshot[0])
        status_reader=status_reader or (lambda:_stable_json(directory/'Status.json'))
        w0=window_reader();box=validate_window(w0)
        require((box['height'],box['width'])==SHAPE,'uncalibrated_layout')
        context=dock_context(directory,scope,wall())
        s0=status_checked(status_reader(),scope,context,wall())
        p0=profile_resolver(directory,graphics,SHAPE)
        require(profile_matches(p0,scope.profile_id),'current_profile_unreviewed_or_changed')
        # Heavy initial context/profile work precedes capture; no stale baseline.
        journal_unchanged(directory,context)
        require(scope_reader()==scope_snapshot and status_checked(status_reader(),scope,context,wall())==s0
                and window_reader()==w0,'pre_capture_context_changed')
        started=mono()
        frame,stamp,w=capture()
        require(type(stamp) in (int,float) and math.isfinite(stamp) and started<=stamp<=mono()
                and w==w0,'capture_context_changed')
        validate_window(w)
        require(isinstance(frame,np.ndarray) and frame.ndim==3 and frame.shape[:2]==SHAPE
                and frame.shape[2] in (3,4) and frame.dtype==np.uint8
                and int(frame.max())-int(frame.min())>=2,'invalid_frame')
        bgr=cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR) if frame.shape[2]==4 else frame
        if action=='repair' and repair_line is not None:
            from repair_only_line_adapter import RepairOnlyDiagnostic
            reviewer=RepairOnlyDiagnostic(profile=p0,calibrated_profile=scope.profile_id,line=repair_line)
        else:
            reviewer=Type9FullProofCandidate(profile=p0,calibrated_profile=scope.profile_id)
        rec=reviewer(bgr,ocr)
        require(type(rec) is dict and rec.get('verified') is not True
                and rec.get('quote_candidate') is None,'payable_or_conflicting_quote')
        require(rec.get('full_verified') is True and rec.get('action')==action
                and type(rec.get('cost')) is int and rec['cost']==0,'selected_full_label_unverified')
        proof=reviewer.full_detector(bgr,action)
        require(isinstance(proof,FullProof) and proof.action==action and proof.tile==ACTIONS.index(action)
                and proof.frame_sha256==frame_digest(bgr) and proof.selected_verified is True
                and already_full(action,proof.label,disabled_visual_verified=proof.disabled_visual_verified,
                                 hull_pct=proof.hull_pct),'selected_full_label_unverified')
        # Final independent profile resolution and context after all OCR/proof work.
        p1=profile_resolver(directory,graphics,SHAPE)
        require(p1==p0 and profile_matches(p1,scope.profile_id),'current_profile_unreviewed_or_changed')
        journal_unchanged(directory,context)
        require(scope_reader()==scope_snapshot,'review_calibration_changed')
        require(status_checked(status_reader(),scope,context,wall())==s0,'status_changed')
        w1=window_reader();validate_window(w1);require(w1==w0,'window_changed')
        journal_unchanged(directory,context)
        age=mono()-stamp
        require(math.isfinite(age) and 0<=age<=MAX_AGE,'frame_stale_after_review')
        return diagnostic(action,'selected_full_label_observed',age=age)
    except ReviewBlocked as exc:
        return diagnostic(action,str(exc))
    except Exception:
        # Never leak paths, raw OCR, actual route/ship/window IDs or profile hash.
        return diagnostic(action,'context_or_recognition_unavailable')

def initialize_dpi_awareness():
    """Match game_hud_diagnostic.live_frame before the *first* window read."""
    import ctypes
    try:ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError,OSError):pass


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--live',action='store_true',required=True,
                   help='explicitly request one foreground game-client-only capture')
    p.add_argument('--journal-dir',type=Path,required=True)
    p.add_argument('--graphics-dir',type=Path,required=True)
    p.add_argument('--review-calibration',type=Path,required=True)
    p.add_argument('--action',choices=ACTIONS,required=True)
    p.add_argument('--repair-line-ocr',action='store_true',
                   help='explicit repair-only recognizer experiment; same final freshness limit')
    a=p.parse_args(argv)
    if a.repair_line_ocr and a.action!='repair':
        p.error('--repair-line-ocr requires --action repair')
    try:
        # Existing isolated OCR loader avoids importing EDlogger (which rotates
        # logs). Only known local models already installed are accepted.
        model_root=Path.home()/'.paddlex'/'official_models'
        require(all((model_root/n/'inference.json').is_file() and (model_root/n/'inference.pdiparams').is_file()
                    for n in ('cyrillic_PP-OCRv5_mobile_rec','PP-OCRv5_mobile_det')),
                'local_ocr_models_missing')
        scope_reader=lambda:_stable_json(a.review_calibration)
        scope_from(scope_reader()[0]) # missing expected calibration before OCR init
        import os,contextlib
        from nav_fixture_recognition import standalone_ocr
        from game_hud_diagnostic import live_frame,windows_reader
        # Suppress library chatter, not a persistent log. No frames saved.
        os.environ.setdefault('PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK','True')
        with open(os.devnull,'w') as sink,contextlib.redirect_stdout(sink),contextlib.redirect_stderr(sink):
            initialize_dpi_awareness()
            ocr=standalone_ocr()
            repair_line=None
            if a.repair_line_ocr:
                from trade_dialog_recognition import LocalLineOCR
                repair_line=LocalLineOCR(model_root/'cyrillic_PP-OCRv5_mobile_rec')
            out=review(action=a.action,directory=a.journal_dir,graphics=a.graphics_dir,
                       scope_reader=scope_reader,capture=live_frame,window_reader=windows_reader,ocr=ocr,repair_line=repair_line)
    except ReviewBlocked as exc:
        out=diagnostic(a.action,str(exc))
    except Exception:
        out=diagnostic(a.action,'context_or_recognition_unavailable')
    print(json.dumps(out,ensure_ascii=True))
    return 0 if out['selected_full_label'] else 1

if __name__=='__main__':raise SystemExit(main())
