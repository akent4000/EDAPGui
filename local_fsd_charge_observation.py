"""Pure read-only local Supercruise charge observation for Elite Dangerous.
Status mass-lock and other-ship FSD inhibition are different game evidence.
No capture, commands, FSD toggles, cancellation or retry authorization.
The caller must supply independently calibrated, exact HUD evidence; merely
not seeing the mass-inhibition message never establishes an uninhibited charge.
"""
from dataclasses import dataclass
from enum import Enum
import math,re,unicodedata
from trade_snapshot_adapter import timestamp,Rejected
from jump_validation_lab import System,UNSAFE,UNSAFE2
from EDAP_data import FlagsInMainShip,FlagsSupercruise,FlagsFsdMassLocked,FlagsFsdCharging,FlagsFsdCooldown,FlagsFsdJump,Flags2FsdHyperdriveCharging,Flags2FsdScoActive,Flags2GlideMode

class Phase(str,Enum):
    UNKNOWN='unknown'
    NORMAL_SPACE='normal_space_not_charging'
    STATION_MASSLOCK='station_masslock_observed'
    WAIT_EVIDENCE='charging_without_positive_visual_progress'
    PROGRESS='charging_progress_observed'
    INHIBITED='other_ship_mass_inhibition_observed'
    HEAT_REVIEW='heat_review'
    HAZARD='unsafe_state'
    CHARGE_ENDED='charge_bit_cleared_no_arrival_proof'
    SC_OBSERVED='supercruise_flag_observed_no_journal_receipt'
    TIME_REVIEW='charge_duration_review'

@dataclass(frozen=True)
class Hud:
    captured_at:float
    frame_id:str
    profile:str
    calibrated:bool
    confidence:float
    warning_text:str=''
    mass_inhibition_factor:int|None=None
    # independently recognized complete charge widget and bounded progress
    charge_widget_verified:bool=False
    progress:float|None=None
    heat_pct:float|None=None
    heat_verified:bool=False

@dataclass(frozen=True)
class Observation:
    current:System
    raw_status:dict
    captured_at:float
    foreground:bool
    hud:Hud|None=None

@dataclass(frozen=True)
class Result:
    phase:Phase
    reason:str
    charging:bool=False
    masslock:bool=False
    mass_factor:int|None=None
    progress:float|None=None
    heat_pct:float|None=None
    charge_age:float|None=None
    review_required:bool=True
    inhibition_clear_verified:bool=False
    input_authorized:bool=False
    automatic_retry:bool=False


def finite(v):return type(v) in (float,int) and math.isfinite(v)
def literal(text):return ' '.join(unicodedata.normalize('NFC',text).split()) if isinstance(text,str) else ''

# Exact Russian HUD label family provided by the observing caller. Do not
# treat approximate OCR fragments or a numeric factor alone as proof. Any
# future spelling/layout variant requires separate calibration and test.
MASS_RE=re.compile(r'FSD \u043c\u0435\u0448\u0430\u0435\u0442 \u0444\u0430\u043a\u0442\u043e\u0440 ([1-9][0-9]?): \u043f\u0440\u043e\u0431\u0438\u0432\u043d\u0430\u044f \u043c\u0430\u0441\u0441\u0430')


def mass_factor(h):
    if not isinstance(h,Hud) or h.calibrated is not True or not finite(h.confidence) or not .9<=h.confidence<=1:return None
    m=MASS_RE.fullmatch(literal(h.warning_text))
    if m is None or type(h.mass_inhibition_factor) is not int or int(m.group(1))!=h.mass_inhibition_factor:return None
    return h.mass_inhibition_factor

class ChargeObserver:
    def __init__(self,current,target,*,max_age=1.5,max_charge_seconds=12.,heat_review=55.):
        if not isinstance(current,System) or not isinstance(target,tuple) or len(target)!=3 or target[0]!=current.address or type(target[1]) is not int or target[1]<=0 or not isinstance(target[2],str) or not target[2] or not 0<max_age<=2 or not 5<=max_charge_seconds<=15 or not 45<=heat_review<=60:raise ValueError('invalid local charge observation context')
        self.current=current;self.target=target;self.max_age=max_age;self.max_charge_seconds=max_charge_seconds;self.heat_review=heat_review;self.charge_started=None;self.last_now=None;self.last_capture=None;self.last_stamp=None;self.last_hud=None;self.last_progress=None;self.last_progress_time=None;self.last_heat=None;self.charge_seen=False;self.ended=False;self.review_latched=False
    def _result(self,p,why,now,charging=False,masslock=False,**kw):
        return Result(p,why,charging,masslock,charge_age=now-self.charge_started if self.charge_started is not None and finite(now) else None,**kw)
    def observe(self,o,*,now,wall_time):
        if not isinstance(o,Observation) or not all(finite(v) for v in (o.captured_at,now,wall_time)) or not 0<=now-o.captured_at<=self.max_age or self.last_now is not None and now<self.last_now or self.last_capture is not None and o.captured_at<=self.last_capture:
            self.review_latched=True;return self._result(Phase.UNKNOWN,'stale or invalid observation clock',now)
        self.last_now=now;self.last_capture=o.captured_at
        r=o.raw_status
        if o.foreground is not True or o.current!=self.current or not isinstance(r,dict) or r.get('event')!='Status' or r.get('GuiFocus')!=0:
            self.review_latched=True;return self._result(Phase.UNKNOWN,'unverified current game/foreground/focus',now)
        d=r.get('Destination');identity=(d.get('System'),d.get('Body'),d.get('Name')) if isinstance(d,dict) else None
        if identity!=self.target:
            self.review_latched=True;return self._result(Phase.UNKNOWN,'exact local station changed',now)
        try:s=timestamp(r.get('timestamp'))
        except Rejected:self.review_latched=True;return self._result(Phase.UNKNOWN,'invalid Status timestamp',now)
        if s>wall_time+1 or self.last_stamp is not None and s<self.last_stamp:
            self.review_latched=True;return self._result(Phase.UNKNOWN,'invalid Status clock',now)
        self.last_stamp=s
        f,f2=r.get('Flags'),r.get('Flags2')
        if type(f) is not int or type(f2) is not int or not f&FlagsInMainShip:
            self.review_latched=True;return self._result(Phase.UNKNOWN,'raw flight flags missing',now)
        charging=bool(f&FlagsFsdCharging);locked=bool(f&FlagsFsdMassLocked)
        if f&UNSAFE or f2&(UNSAFE2|Flags2FsdScoActive|Flags2FsdHyperdriveCharging|Flags2GlideMode):
            self.review_latched=True;return self._result(Phase.HAZARD,'unsafe or non-local charge mode',now,charging,locked)
        if f&FlagsSupercruise:
            self.ended=True;return self._result(Phase.SC_OBSERVED,'SC bit only; exact journal SupercruiseEntry still required',now,charging,locked)
        if f&(FlagsFsdCooldown|FlagsFsdJump):
            self.review_latched=True;return self._result(Phase.UNKNOWN,'transitional FSD state',now,charging,locked)
        if locked:
            self.review_latched=True;return self._result(Phase.STATION_MASSLOCK,'ordinary physical mass-lock bit set',now,charging,locked)
        h=o.hud
        valid=(isinstance(h,Hud) and h.calibrated is True and h.profile=='type9_2560x1600_ru' and isinstance(h.frame_id,str) and re.fullmatch('[a-f0-9]{64}',h.frame_id) is not None and h.frame_id!=self.last_hud and finite(h.captured_at) and 0<=now-h.captured_at<=self.max_age and abs(h.captured_at-o.captured_at)<=.5 and finite(h.confidence) and .9<=h.confidence<=1)
        heat=h.heat_pct if valid and h.heat_verified is True and finite(h.heat_pct) and 0<=h.heat_pct<=200 else None
        previous_heat=self.last_heat
        if valid:self.last_hud=h.frame_id
        if heat is not None:self.last_heat=heat
        if not charging:
            if self.charge_seen:self.ended=True;return self._result(Phase.CHARGE_ENDED,'charge stopped; no evidence of SC arrival or retry safety',now,heat_pct=heat)
            # Exact lock bit clear, but no conclusion about inhibition.
            return self._result(Phase.NORMAL_SPACE,'not charging; station masslock clear does not prove nearby ship inhibition absent',now,heat_pct=heat)
        if self.ended:
            self.review_latched=True;return self._result(Phase.UNKNOWN,'second charge after prior ended; no automatic restart',now,charging)
        if not self.charge_seen:self.charge_seen=True;self.charge_started=now
        factor=mass_factor(h) if valid else None
        if factor is not None:
            self.review_latched=True;return self._result(Phase.INHIBITED,'exact independently verified mass-inhibition HUD warning; physical lock bit clear is irrelevant',now,charging,mass_factor=factor,heat_pct=heat)
        if heat is not None and (heat>=self.heat_review or previous_heat is not None and heat-previous_heat>=5):
            self.review_latched=True;return self._result(Phase.HEAT_REVIEW,'conservative heat review band or rapidly rising heat',now,charging,heat_pct=heat)
        if now-self.charge_started>=self.max_charge_seconds:
            self.review_latched=True;return self._result(Phase.TIME_REVIEW,'bounded observational charge interval exhausted',now,charging,heat_pct=heat)
        if not valid or h.warning_text or h.charge_widget_verified is not True or not finite(h.progress) or not 0<=h.progress<=1 or heat is None:
            return self._result(Phase.WAIT_EVIDENCE,'charging, but full fresh visual charge/heat evidence absent or ambiguous',now,charging,heat_pct=heat)
        prev=self.last_progress;prev_t=self.last_progress_time;self.last_progress=h.progress;self.last_progress_time=h.captured_at
        if self.review_latched:return self._result(Phase.WAIT_EVIDENCE,'earlier review state latched; progress cannot clear it',now,charging,progress=h.progress,heat_pct=heat)
        if prev is not None and prev_t is not None and .5<=h.captured_at-prev_t<=3 and h.progress-prev>=.03:
            return self._result(Phase.PROGRESS,'independently observed charge widget progressing; inhibition absence still unverified',now,charging,progress=h.progress,heat_pct=heat,review_required=False)
        return self._result(Phase.WAIT_EVIDENCE,'need a second increasing independent charge-widget observation',now,charging,progress=h.progress,heat_pct=heat)
