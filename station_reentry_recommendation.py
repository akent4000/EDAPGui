"""Offline recommendation-only post-stop evidence contract for Elite Dangerous.

No capture, game input, commands, restart, or freshness relaxation. This audit
can tell an operator why a *new separately authorized* bounded alignment review
might be appropriate; it never resumes the previous run. A stopped lease is
permanently closed. No result authorizes input or automatically retries.
"""
from dataclasses import dataclass
import math,re
from EDAP_data import FlagsInMainShip,FlagsSupercruise,FlagsHasLatLong,FlagsAverageAltitude,Flags2FsdHyperdriveCharging,Flags2FsdScoActive,Flags2SupercruiseAssistActive
from jump_validation_lab import PRE_BLOCK,UNSAFE2

TRANSIENT={'Status.json changed while reading','Status.json incomplete during recent write'}
EXPIRED_REASON='native SCA not observed during bounded post-release reconciliation'
HEX=re.compile(r'^[0-9a-f]{64}$')

@dataclass(frozen=True)
class Identity:
    system_address:int
    body:int
    name:str
    proof_digest:str  # exact current visit/session/station proof, independently verified
    ship_id:int
    hwnd:int
    layout_id:str

@dataclass(frozen=True)
class Stop:
    run_id:str
    original:Identity
    reason:str
    probe_kind:str
    probe_reason:str
    probe_elapsed:float
    idle_mono:float
    idle_wall:float
    prior_status_sha:str
    prior_status_mtime_ns:int
    prior_frame_sha:str
    keys_released:bool
    watchdog_joined:bool
    helper_idle:bool
    no_fsd:bool

@dataclass(frozen=True)
class Observation:
    identity:Identity
    proof_verified:bool
    foreground:bool
    flags:int
    flags2:int
    gui_focus:int
    status_sha:str
    status_mtime_ns:int
    status_event_wall:float
    status_read_mono:float
    frame_sha:str
    frame_capture_mono:float
    observed_mono:float
    observed_wall:float
    zero_throttle_verified:bool
    speed_km_s:float
    hud_warning:str   # exact independent current warning, not template alone
    compass_confidence:float
    visual_context_verified:bool

@dataclass(frozen=True)
class Recommendation:
    state:str
    reason:str
    evidence_count:int=0
    auto_retry:bool=False
    authorizes_input:bool=False


def finite(v):return type(v) in (float,int) and math.isfinite(v)
def digest(v):return isinstance(v,str) and HEX.fullmatch(v) is not None

def valid_id(v):
    return isinstance(v,Identity) and all(type(n) is int and n>0 for n in (v.system_address,v.body,v.ship_id,v.hwnd)) and isinstance(v.name,str) and bool(v.name) and v.name.strip()==v.name and digest(v.proof_digest) and digest(v.layout_id)


def review(stop,observations=(),*,now_mono=None):
    """Pure review of externally collected immutable evidence, never authority.

    Positive review requires exact transient torn-write stop and completed 4s
    bounded post-release Idle, joined watchdog/all keys released/no FSD; two
    distinct subsequent Status generation+event timestamps and fresh distinct
    HUD frames bound to original, separately revalidated identity. Existing
    unsafe/SC rules preserved; orbit flags conservatively block manual review.
    Caller must independently verify snapshots/leases/foreground/proof, not
    derive booleans from mere log text. Later action is a *new* operation.
    """
    if not isinstance(stop,Stop) or not valid_id(stop.original) or not isinstance(stop.run_id,str) or not stop.run_id:return Recommendation('hold_unknown_stop','missing exact original attempt proof')
    if stop.reason not in TRANSIENT:return Recommendation('hold_hard_stop','stop is not an exact recognized transient Status read')
    if stop.probe_kind=='native_sca_handoff':return Recommendation('observe_native_sca_only','post-release proof already confirmed native assist')
    if stop.probe_kind!='align' or stop.probe_reason!=EXPIRED_REASON or not finite(stop.probe_elapsed) or not 3.95<=stop.probe_elapsed<=5.:return Recommendation('hold_unknown_transition','bounded post-release reconciliation not proven')
    if not all(v is True for v in (stop.keys_released,stop.watchdog_joined,stop.helper_idle,stop.no_fsd)):return Recommendation('hold_unknown_transition','release/Idle/watchdog/no-FSD proof incomplete')
    if not all(finite(v) for v in (stop.idle_mono,stop.idle_wall)) or not digest(stop.prior_status_sha) or not digest(stop.prior_frame_sha) or type(stop.prior_status_mtime_ns) is not int:return Recommendation('need_post_stop_evidence','prior generation/monotonic provenance missing')
    if not isinstance(observations,(tuple,list)) or not 2<=len(observations)<=2:return Recommendation('need_post_stop_evidence','two fresh independent post-Idle observations required')
    if not finite(now_mono):return Recommendation('need_post_stop_evidence','decision time missing')
    prev_mtime=stop.prior_status_mtime_ns;prev_event=stop.idle_wall;prev_frame=stop.idle_mono;prev_observed=stop.idle_mono;prev_read=stop.idle_mono;prev_wall=stop.idle_wall
    status_hashes={stop.prior_status_sha};frame_hashes={stop.prior_frame_sha};active=[]
    for i,o in enumerate(observations):
        if not isinstance(o,Observation):return Recommendation('need_post_stop_evidence','invalid observation',i)
        if o.identity!=stop.original or o.proof_verified is not True or o.foreground is not True:return Recommendation('hold_hard_stop','exact current visit/station/ship/window/layout proof changed or unverified',i)
        if type(o.flags) is not int or type(o.flags2) is not int or type(o.gui_focus) is not int or o.gui_focus!=0 or not o.flags&FlagsInMainShip or not o.flags&FlagsSupercruise or o.flags&(PRE_BLOCK|FlagsHasLatLong|FlagsAverageAltitude) or o.flags2&(UNSAFE2|Flags2FsdHyperdriveCharging|Flags2FsdScoActive):return Recommendation('hold_hard_stop','unsafe, non-SC, orbital, glide or focus transition',i)
        times=(o.status_event_wall,o.status_read_mono,o.frame_capture_mono,o.observed_mono,o.observed_wall)
        if not all(finite(v) for v in times) or type(o.status_mtime_ns) is not int or not digest(o.status_sha) or not digest(o.frame_sha):return Recommendation('need_post_stop_evidence','snapshot/frame provenance invalid',i)
        # Never accept reused hashes or old or future generations just because a
        # retry returned well-formed JSON. Status event precision is whole sec;
        # waiting for a genuinely newer timestamp may be necessary.
        if o.status_sha in status_hashes or o.frame_sha in frame_hashes or o.status_mtime_ns<=prev_mtime or o.status_event_wall<=prev_event or o.status_mtime_ns<=round(stop.idle_wall*1e9) or o.status_read_mono<=prev_read or o.frame_capture_mono<=prev_frame or o.observed_mono<=prev_observed or o.observed_wall<=prev_wall:return Recommendation('need_post_stop_evidence','reused, nonmonotonic or pre-Idle Status/frame',i)
        mtime=o.status_mtime_ns/1e9
        if not -1.<=o.observed_wall-o.status_event_wall<=2. or not -1.<=o.observed_wall-mtime<=2. or not 0<=o.observed_mono-o.status_read_mono<=.25 or not 0<=o.observed_mono-o.frame_capture_mono<=.25:return Recommendation('need_post_stop_evidence','status or frame freshness unverified',i)
        if o.visual_context_verified is not True or o.zero_throttle_verified is not True or not finite(o.speed_km_s) or not 0<=o.speed_km_s<=32:return Recommendation('hold_unknown_transition','HUD context or settled measured low speed/zero command unverified',i)
        if o.hud_warning=='WARN_OCCLUDED':return Recommendation('hold_hard_stop','current exact warning indicates target line-of-sight blocked',i)
        active.append(bool(o.flags2&Flags2SupercruiseAssistActive))
        if not active[-1] and (o.hud_warning!='WARN_CENTER' or not finite(o.compass_confidence) or not .55<=o.compass_confidence<=1.):return Recommendation('need_post_stop_evidence','current exact centering warning and valid compass not proven',i)
        prev_mtime=o.status_mtime_ns;prev_event=o.status_event_wall;prev_frame=o.frame_capture_mono;prev_observed=o.observed_mono;prev_read=o.status_read_mono;prev_wall=o.observed_wall;status_hashes.add(o.status_sha);frame_hashes.add(o.frame_sha)
    if not 0<=now_mono-prev_observed<=.25 or not 0<=now_mono-prev_frame<=.25 or not 0<=now_mono-prev_read<=.25:return Recommendation('need_post_stop_evidence','latest processed observation already stale',2)
    if active[0]!=active[1]:return Recommendation('hold_unknown_transition','native SCA status changed between fresh observations',2)
    if active[0]:return Recommendation('observe_native_sca_only','two distinct exact current observations show native assist active',2)
    return Recommendation('review_new_alignment_attempt','separate new bounded attempt may be reviewed by operator; no resumption, no automatic retry',2)
