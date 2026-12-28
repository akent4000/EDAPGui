"""Warm read-only in-memory Type9 observation adapter (no sender or game action).

Explicit capture/window adapters only; importing or warming never captures. Real
monotonic and wall clocks, real existing profile and dock validators, no fake
profile resolver option. A failed attestation permanently blocks this instance.
"""
from collections import deque
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time
import uuid

import cv2
import numpy as np
import live_hud_profile
from ship_hud_calibration import read_graphics_layout,select_profile
from trade_snapshot_adapter import read_events,Cursor,anchor,timestamp
from jump_runtime_adapter import _stable_json
from type9_service_review_cli import (scope_from,dock_context,journal_unchanged,status_checked,
    dock_matches,MAX_RECORDS,SHAPE,ReviewBlocked,require)
from game_hud_diagnostic import validate_window
from docking_validation_lab import Station
from station_service_runtime import frame_digest
from type9_full_service_candidate import ACTIONS,profile_matches
from repair_only_line_adapter import RepairOnlyDiagnostic
from type9_service_neutral import recognize_neutral
from type9_service_navigation import (DockIdentity,ContextWitness,neutral_observation,
    full_observation,finite,AGE)

GRAPHICS_FILES=('Settings.xml','DisplaySettings.xml','Custom.4.5.fxcfg','GraphicsConfigurationOverride.xml')

def semantic_digest(snapshot):
    """Fingerprint ALL status fields except timestamp, not a few selected flags."""
    d,_=snapshot
    raw=json.dumps({k:v for k,v in d.items() if k!='timestamp'},sort_keys=True,
                   ensure_ascii=True,separators=(',',':'),allow_nan=False).encode('ascii')
    return hashlib.sha256(raw).hexdigest()


def graphics_generations(directory):
    out=[]
    for name in GRAPHICS_FILES:
        s=(directory/name).stat()
        out.append((name,s.st_ino,s.st_size,s.st_mtime_ns))
    return tuple(out)


def actual_dock_cursor(directory,scope,context):
    """Derive exact original Docked line end + locale from unchanged actual session."""
    b=read_events(directory,context.start,max_records=MAX_RECORDS)
    require(not b.pending_line and not b.capped and b.cursor==context.cursor,'journal_changed')
    rows=b.records
    session_idx=max((i for i,r in enumerate(rows) if r.data.get('event')=='LoadGame'),default=-1)
    require(session_idx>=0,'current_session_unverified')
    header=next((r.data for r in reversed(rows[:session_idx]) if r.data.get('event')=='Fileheader'),None)
    require(header is not None and type(header.get('language')) is str,'session_locale_unverified')
    i=max((i for i,r in enumerate(rows) if i>session_idx and r.data.get('event')=='Docked'),default=-1)
    require(i>=0,'actual_dock_missing')
    r=rows[i]
    require(dock_matches(r.data,scope) and r.time==context.dock_stamp and r.file==b.cursor.file,'dock_cursor_unverified')
    require(i+1==len(rows) or rows[i+1].file==r.file,'dock_cursor_rotated')
    end=rows[i+1].offset if i+1<len(rows) else b.cursor.offset
    require(end>r.offset,'dock_cursor_invalid')
    with (directory/r.file).open('rb') as f:
        c=Cursor(r.file,end,r.sequence,anchor(f,end))
    journal_unchanged(directory,context)
    return c,header['language']


@dataclass(frozen=True)
class Timing:
    stage:str
    elapsed_ms:float


class WarmType9Observer:
    """One current verified dock visit. No automatic capture, control or retry.

    line/ocr are already initialized local OCR readers. capture and window_reader
    must be explicitly supplied trusted independent game-client adapters.
    Public/redacted CLI results are never accepted as inputs.
    """
    def __init__(self,*,directory,graphics,scope_reader,capture,window_reader,line,ocr):
        self.directory=Path(directory);self.graphics=Path(graphics)
        self.scope_reader=scope_reader;self.capture=capture;self.window_reader=window_reader
        self.line=line;self.ocr=ocr
        self._blocked=False;self._status=None;self._semantic=None;self._last_stamp=None;self._last_checked=None
        self._metrics=deque(maxlen=32)
        t=time.perf_counter()
        try:
            self._scope_raw=scope_reader()
            self.scope=scope_from(self._scope_raw[0])
            self.window=self.window_reader();self._check_window(self.window)
            self.context=dock_context(self.directory,self.scope,time.time())
            self.profile_file=Path(live_hud_profile.PROFILE_FILE)
            self._registry=_stable_json(self.profile_file)
            self._graphics=graphics_generations(self.graphics)
            # Original independent current profile resolver called exactly once.
            resolved=live_hud_profile.resolve_profile(self.directory,self.graphics,SHAPE)
            require(profile_matches(resolved,self.scope.profile_id),'current_profile_unreviewed_or_changed')
            self.dock_cursor,self.language=actual_dock_cursor(self.directory,self.scope,self.context)
            self.ship={'type':'type9','id':self.context.ship_id,'ident':self.context.ship_ident}
            self._current_profile()
            self._status_read()
            self._witness()
        except Exception:
            self._blocked=True
            raise ReviewBlocked('warm_context_unavailable') from None
        self._metrics.append(Timing('warm_context',round((time.perf_counter()-t)*1000,3)))
    @property
    def blocked(self):return self._blocked
    def timings(self):return tuple(self._metrics)
    def _check_window(self,w):
        b=validate_window(w)
        require((b['height'],b['width'])==SHAPE and w==self.window,'game_window_changed')
    def _current_profile(self):
        # The actual locale/ship from initial independently validated session
        # can be reused ONLY while journal, files and anchored tail are unchanged.
        require(Path(live_hud_profile.PROFILE_FILE)==self.profile_file,'profile_registry_changed')
        require(self.scope_reader()==self._scope_raw and _stable_json(self.profile_file)==self._registry,
                'profile_registry_or_scope_changed')
        require(graphics_generations(self.graphics)==self._graphics,'graphics_generation_changed')
        layout=read_graphics_layout(self.graphics,self.language)
        require((layout['height'],layout['width'])==SHAPE,'uncalibrated_layout')
        selected=select_profile(self._registry[0],self.ship,layout)
        require(selected is not None and profile_matches(selected['profile_id'],self.scope.profile_id),
                'current_profile_unreviewed_or_changed')
        require(graphics_generations(self.graphics)==self._graphics
                and _stable_json(self.profile_file)==self._registry,'profile_generation_changed')
    def _status_read(self):
        snap=_stable_json(self.directory/'Status.json')
        now=time.time()
        status_checked(snap,self.scope,self.context,now)
        semantic=semantic_digest(snap)
        if self._status is not None:
            require(semantic==self._semantic,'status_semantics_changed')
            if snap!=self._status:
                # A genuine coherent rewrite is permitted ONLY if all semantic
                # fields match, mtime advances, actual timestamp never regresses
                # and both newly observed times are within original age budget.
                stamp=timestamp(snap[0].get('timestamp'))
                old_stamp=timestamp(self._status[0].get('timestamp'))
                require(snap[1]>self._status[1] and stamp>=old_stamp
                        and 0<=now-stamp<=AGE and 0<=now-snap[1]<=AGE,
                        'status_generation_not_fresh')
        self._status=snap
        self._semantic=semantic
    def _witness(self):
        require(not self._blocked,'observer_blocked')
        # Windows monotonic tick granularity can make two real independent
        # checks share a timestamp. Wait at most 50ms for actual clock progress,
        # never manufacture a newer timestamp or extend frame freshness.
        metric_started=time.perf_counter()
        deadline=metric_started+.05
        while self._last_checked is not None and time.monotonic()<=self._last_checked:
            require(time.perf_counter()<deadline,'monotonic_clock_not_progressing')
            time.sleep(.001)
        t=time.monotonic()
        journal_unchanged(self.directory,self.context)
        self._check_window(self.window_reader())
        self._status_read()
        self._current_profile()
        self._status_read()
        self._check_window(self.window_reader())
        journal_unchanged(self.directory,self.context)
        # One exact semantic fingerprint is stable across independent coherent
        # rewrites; raw generation itself is checked above and never spoofed.
        identity=DockIdentity(Station(self.scope.system,self.scope.station,self.scope.market),
            self.scope.address,'type9',self.context.ship_id,self.scope.profile_id,
            self.dock_cursor,self.context.cursor,self._semantic,self.window)
        checked=time.monotonic()
        require(finite(checked) and 0<=checked-t<=AGE,'context_attestation_stale')
        self._last_checked=checked
        self._metrics.append(Timing('context_witness',round((time.perf_counter()-metric_started)*1000,3)))
        return ContextWitness(identity,checked,True,True,True,True,True,0)
    def current_context(self):
        """Independent fresh context for diagnostic token consumption; no frame."""
        try:return self._witness()
        except Exception:
            self._blocked=True
            raise ReviewBlocked('current_context_unavailable') from None
    def observation(self,kind):
        """Exactly one new same-frame attested observation, never live control."""
        try:
            require(kind in ('neutral','full'),'unknown_review_kind')
            before=self._witness()
            started=time.monotonic()
            frame,stamp,w=self.capture()
            now=time.monotonic()
            require(finite(stamp) and started<=stamp<=now
                    and (self._last_stamp is None or stamp>self._last_stamp)
                    and w==self.window,'capture_not_current')
            self._check_window(w)
            require(isinstance(frame,np.ndarray) and frame.ndim==3 and frame.shape[:2]==SHAPE
                    and frame.shape[2] in (3,4) and frame.dtype==np.uint8
                    and int(frame.max())-int(frame.min())>=2,'invalid_frame')
            img=cv2.cvtColor(frame,cv2.COLOR_BGRA2BGR) if frame.shape[2]==4 else frame.copy()
            digest=frame_digest(img)
            start_ocr=time.perf_counter()
            if kind=='neutral':
                proof=recognize_neutral(img,self.line,profile=self.scope.profile_id,
                                        calibrated_profile=self.scope.profile_id)
                require(proof is not None and proof.frame_sha256==digest,'neutral_unverified')
                rec=None
            else:
                # Exact existing visual + label proof; repair alone may use
                # already-tested fixed line adapter, with no result fallback.
                reviewer=RepairOnlyDiagnostic(profile=self.scope.profile_id,
                               calibrated_profile=self.scope.profile_id,line=self.line)
                rec=reviewer(img,self.ocr)
                require(type(rec) is dict and rec.get('full_verified') is True
                        and rec.get('verified') is False and rec.get('quote_candidate') is None
                        and rec.get('action') in ACTIONS,'full_label_unverified_or_payable')
                proof=reviewer.full_detector(img,rec['action'])
                require(proof is not None and proof.frame_sha256==digest,'full_proof_unverified')
            self._metrics.append(Timing('recognition',round((time.perf_counter()-start_ocr)*1000,3)))
            after=self._witness()
            age=time.monotonic()-stamp
            require(after.identity==before.identity and 0<=age<=AGE,'frame_stale_or_context_changed')
            capture_id=uuid.uuid4().hex
            if kind=='neutral':
                obs=neutral_observation(context=after,capture_id=capture_id,captured_at=stamp,
                                        frame_sha256=digest,proof=proof)
            else:
                obs=full_observation(context=after,capture_id=capture_id,captured_at=stamp,
                                     frame_sha256=digest,recognition=rec,proof=proof)
                require(obs.selection in ACTIONS,'full_observation_unverified')
            # Final age includes construction; no private data is printed.
            final_age=time.monotonic()-stamp
            require(0<=final_age<=AGE,'frame_stale_after_review')
            self._last_stamp=stamp
            self._metrics.append(Timing('frame_age',round(final_age*1000,3)))
            return obs
        except Exception:
            self._blocked=True
            raise ReviewBlocked('observation_unavailable') from None
