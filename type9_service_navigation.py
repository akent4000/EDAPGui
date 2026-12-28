"""Pure diagnostic service navigation intent sequence for a current Type-9 dock visit.

No input, capture, game IO, sender, purchase, or ServiceGate. A consumed intent
is only an in-memory diagnostic transition, never permission to drive the game.
"""
from dataclasses import dataclass
import hashlib
import math
import re

from docking_validation_lab import Station,normalized
from game_hud_diagnostic import Window,validate_window
from trade_snapshot_adapter import Cursor
from station_service_runtime import FullProof
from station_service_recognition import already_full,Text
from type9_full_service_candidate import ACTIONS,profile_matches

AGE=1.5
MAX_MOVES=4 # one up; at most 3 adjacent moves covering three quick tiles
NEUTRAL_LABEL="\u0421\u043b\u0443\u0436\u0431\u044b \u043a\u043e\u0441\u043c\u043e\u043f\u043e\u0440\u0442\u0430"
HEX64=re.compile(r'[a-f0-9]{64}')
HEX32=re.compile(r'[a-f0-9]{32}')

def finite(value):
    if type(value) not in (float,int):
        return False
    try:return math.isfinite(value)
    except (OverflowError,ValueError,TypeError):return False

def valid_hash(value,regex=HEX64):
    return type(value) is str and regex.fullmatch(value) is not None

def exact_text(value):
    return type(value) is str and 0<len(value)<=128 and value.strip()==value

def cursor_ok(c):
    return (type(c) is Cursor and exact_text(c.file)
            and type(c.sequence) is int and c.sequence>0
            and type(c.offset) is int and c.offset>0 and valid_hash(c.anchor))

@dataclass(frozen=True)
class DockIdentity:
    station:Station
    system_address:int
    ship_type:str
    ship_id:int
    profile_id:str
    dock_cursor:Cursor
    tail_cursor:Cursor
    status_fingerprint:str # private fingerprint of exact stable status generation (including mtime)
    window:Window

@dataclass(frozen=True)
class ContextWitness:
    identity:DockIdentity
    checked_at:float
    actual_dock_visit_verified:bool
    docked:bool
    journal_unchanged:bool
    status_verified:bool
    profile_verified:bool
    gui_focus:int

@dataclass(frozen=True)
class NeutralProof:
    """Independent positive selected neutral row proof; no built-in visual detector."""
    label:Text
    frame_sha256:str
    selected_verified:bool
    no_quick_tile_selected:bool

@dataclass(frozen=True)
class Observation:
    context:ContextWitness
    capture_id:str # caller-issued unique capture instance, never a reusable screenshot ID
    captured_at:float
    frame_sha256:str
    selection:str
    neutral:NeutralProof|None=None
    full:FullProof|None=None
    payable_or_conflicting:bool=False

def neutral_observation(*,context,capture_id,captured_at,frame_sha256,proof):
    return Observation(context,capture_id,captured_at,frame_sha256,'station_services',neutral=proof)

def full_observation(*,context,capture_id,captured_at,frame_sha256,recognition,proof):
    """Adapt exact current private candidate recognition+one-shot FullProof.
    The public redacted CLI JSON is deliberately insufficient here.
    """
    r=recognition if type(recognition) is dict else {}
    paid=(r.get('verified') is True or r.get('quote_candidate') is not None
          or (type(r.get('cost')) is int and r['cost']>0))
    action=r.get('action')
    selection='unknown'
    if (r.get('full_verified') is True and r.get('verified') is False and not paid
            and type(action) is str and action in ACTIONS and type(r.get('cost')) is int and r['cost']==0
            and type(r.get('highlight')) is int and r.get('highlight')==ACTIONS.index(action) and r.get('frame_sha256')==frame_sha256):
        selection=action
    elif r.get('highlight')==3:
        selection='hangar_or_fourth'
    return Observation(context,capture_id,captured_at,frame_sha256,selection,
                       full=proof if selection in ACTIONS else None,payable_or_conflicting=paid)

@dataclass(frozen=True)
class NavigationIntent:
    token:str
    direction:str # abstract Up/Left/Right; never a game key command
    expected_selection:str|None
    step:int
    diagnostic_only:bool=True
    authorization:bool=False

class ServiceNavigationReview:
    """Fail-closed pure state machine. Local attestation is a separate trust boundary."""
    def __init__(self,*,review_id,expected_profile):
        if not valid_hash(review_id,HEX32) or not valid_hash(expected_profile):
            raise ValueError('review instance and independently reviewed profile required')
        self.review_id=review_id
        self.expected_profile=expected_profile
        self.phase='await_neutral'
        self.reason=''
        self._identity=None
        self._last_now=None
        self._last_obs=None
        self._captures=set()
        self._intent=None
        self._claimed_at=None
        self._step=0
        self._outcomes=set()
    @property
    def results(self):
        # Only actual independently reviewed full labels are reported; no paid
        # service result, receipt or authorization is simulated.
        return tuple((a,'full_observed_noop') for a in ACTIONS if a in self._outcomes)
    @property
    def pending(self):
        return self._intent if self.phase=='intent_pending' else None
    def _fail(self,reason):
        if self.phase not in ('complete','failed'):
            self.phase='failed';self.reason=reason;self._intent=None
        return None
    def _time(self,now):
        if not finite(now) or now<0 or (self._last_now is not None and now<self._last_now):
            self._fail('invalid_monotonic_clock');return False
        self._last_now=now
        return True
    def _context(self,c,now):
        if (type(c) is not ContextWitness or not finite(c.checked_at)
                or not 0<=now-c.checked_at<=AGE or c.actual_dock_visit_verified is not True
                or c.docked is not True or c.journal_unchanged is not True
                or c.status_verified is not True or c.profile_verified is not True
                or type(c.gui_focus) is not int or c.gui_focus!=0):
            return False
        i=c.identity
        if type(i) is not DockIdentity or type(i.station) is not Station:return False
        if (not exact_text(i.station.name) or not exact_text(i.station.system)
                or type(i.station.market_id) is not int or i.station.market_id<=0
                or type(i.system_address) is not int or i.system_address<=0
                or i.ship_type!='type9' or type(i.ship_id) is not int or i.ship_id<0
                or not profile_matches(i.profile_id,self.expected_profile)
                or not cursor_ok(i.dock_cursor) or not cursor_ok(i.tail_cursor)
                or i.dock_cursor.file!=i.tail_cursor.file
                or i.dock_cursor.sequence>i.tail_cursor.sequence
                or i.dock_cursor.offset>i.tail_cursor.offset
                or not valid_hash(i.status_fingerprint) or type(i.window) is not Window):
            return False
        try:
            if (type(i.window.hwnd) is not int or i.window.hwnd<=0 or type(i.window.pid) is not int
                    or i.window.pid<=0 or type(i.window.rect) is not tuple or len(i.window.rect)!=4
                    or not all(type(v) is int for v in i.window.rect)):return False
            box=validate_window(i.window)
            if (box['height'],box['width'])!=(1600,2560):return False
        except Exception:return False
        return self._identity is None or i==self._identity
    def _observe_valid(self,o,now):
        if (type(o) is not Observation or not self._context(o.context,now)
                or not valid_hash(o.capture_id,HEX32) or not valid_hash(o.frame_sha256)
                or not finite(o.captured_at) or not 0<=now-o.captured_at<=AGE
                or not o.captured_at<=o.context.checked_at<=now
                or o.capture_id in self._captures):return False
        if self._last_obs is not None:
            # Consecutive identical pixels after a requested movement are not
            # positive new selection evidence. A previously visited tile can
            # look identical later; unique capture instance and time still required.
            if (o.captured_at<=self._last_obs.captured_at
                    or o.frame_sha256==self._last_obs.frame_sha256):return False
        if self._claimed_at is not None and o.captured_at<=self._claimed_at:return False
        return True
    def _neutral_valid(self,o):
        p=o.neutral
        return (o.selection=='station_services' and o.full is None
                and o.payable_or_conflicting is False and type(p) is NeutralProof
                and type(p.label) is Text and type(p.label.text) is str
                and normalized(p.label.text)==normalized(NEUTRAL_LABEL)
                and finite(p.label.confidence) and .85<=p.label.confidence<=1
                and p.frame_sha256==o.frame_sha256 and p.selected_verified is True
                and p.no_quick_tile_selected is True)
    def _full_valid(self,o):
        p=o.full
        return (o.selection in ACTIONS and o.neutral is None
                and o.payable_or_conflicting is False and type(p) is FullProof
                and p.action==o.selection and type(p.tile) is int and p.tile==ACTIONS.index(o.selection)
                and p.frame_sha256==o.frame_sha256 and p.selected_verified is True
                and p.disabled_visual_verified is True and type(p.label) is Text
                and type(p.label.text) is str and finite(p.label.confidence)
                and .85<=p.label.confidence<=1
                and already_full(o.selection,p.label,disabled_visual_verified=p.disabled_visual_verified,
                                 hull_pct=p.hull_pct))
    def _remember(self,o):
        self._identity=o.context.identity;self._captures.add(o.capture_id);self._last_obs=o
    def _propose(self,direction,expected):
        if self._step>=MAX_MOVES:return self._fail('navigation_move_cap')
        self._step+=1
        data=f'{self.review_id}:{self._step}:{self._last_obs.capture_id}:{direction}'
        token=hashlib.sha256(data.encode('ascii')).hexdigest()
        self._intent=NavigationIntent(token,direction,expected,self._step)
        self.phase='intent_pending'
        return self._intent
    def observe(self,o,now):
        """One new attestation per step. Returns at most one abstract intent."""
        if self.phase in ('complete','failed'):return None
        if not self._time(now):return None
        if self.phase not in ('await_neutral','await_observation'):
            return self._fail('unexpected_observation_before_claim')
        if not self._observe_valid(o,now):return self._fail('stale_repeated_or_changed_context')
        if self.phase=='await_neutral':
            if not self._neutral_valid(o):return self._fail('neutral_row_unverified')
            self._remember(o)
            # Critical: Up restores remembered tile, so target is NOT assumed.
            return self._propose('up',None)
        if not self._full_valid(o):return self._fail('selected_tile_unknown_or_payable')
        expected=self._intent.expected_selection
        if expected is not None and o.selection!=expected:
            return self._fail('unexpected_adjacent_selection')
        self._remember(o)
        self._outcomes.add(o.selection)
        if len(self._outcomes)==len(ACTIONS):
            self.phase='complete';self._intent=None;return None
        idx=ACTIONS.index(o.selection)
        missing=[i for i,a in enumerate(ACTIONS) if a not in self._outcomes]
        # All are verified no-ops; nearest missing tile minimizes movement.
        # Ties choose lower index. Never wrap to the fourth/hangar tile.
        target=min(missing,key=lambda i:(abs(i-idx),i))
        step=-1 if target<idx else 1
        return self._propose('left' if step<0 else 'right',ACTIONS[idx+step])
    def consume(self,token,current_context,now):
        """Acknowledge one local diagnostic intent exactly once. Not a dispatch permit."""
        if self.phase in ('complete','failed'):return False
        if not self._time(now):return False
        if self.phase!='intent_pending' or self._intent is None or token!=self._intent.token:
            self._fail('unknown_or_reused_intent');return False
        if (not self._context(current_context,now) or self._last_obs is None
                or current_context.checked_at<=self._last_obs.context.checked_at
                or not 0<=now-self._last_obs.captured_at<=AGE):
            self._fail('intent_context_or_frame_expired');return False
        self._claimed_at=now;self.phase='await_observation'
        return True
