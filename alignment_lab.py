"""Offline-only experiment for Elite Dangerous HUD alignment. No input, network, or game APIs."""
from dataclasses import dataclass
from math import isfinite

@dataclass(frozen=True)
class Marker:
    pitch: float
    yaw: float
    confidence: float
    behind: bool = False
    occluded: bool = False

@dataclass(frozen=True)
class Decision:
    status: str
    axis: str = ""
    sign: int = 0
    duration: float = 0.0
    source: str = ""

class AlignmentLab:
    """Returns a plan ONLY, never sends keyboard input. One reading per step."""
    def __init__(self, max_bad_frames=3):
        self.max_bad_frames=max(3,min(20,int(max_bad_frames)))
        self.bad = 0
        self.stable = 0
        self.steps = 0
        self.done = False
        self.last_pulse = None
        self.stalls = 0

    @staticmethod
    def valid(m, min_confidence=.55):
        return m is not None and not m.occluded and m.confidence >= min_confidence and all(isfinite(x) and abs(x)<=180 for x in (m.pitch,m.yaw))

    def step(self, nav, target=None, *, age=0.0, confirmed_context=True, require_target=False):
        if self.done:
            return Decision('stopped')
        self.steps += 1
        if not confirmed_context or self.steps > 400:
            self.done = True
            return Decision('abort',source='context_changed' if not confirmed_context else 'step_limit')
        if not isfinite(age) or age<0 or age>.25:
            return self._invalid('stale_compass_frame')
        strong_pair=(self.valid(nav,.50) and not nav.behind and self.valid(target,.80) and max(abs(nav.pitch-target.pitch),abs(nav.yaw-target.yaw))<=5)
        if not self.valid(nav) and not strong_pair:
            return self._invalid('missing_or_weak_compass')
        chosen,source = nav,'compass'
        # Never use a forward target match to steer while the compass says behind.
        if not nav.behind and self.valid(target):
            if max(abs(nav.pitch-target.pitch),abs(nav.yaw-target.yaw)) <= 15:
                chosen,source=target,'target'
            elif max(abs(nav.pitch),abs(nav.yaw)) <= 12:
                return self._invalid('compass_target_disagreement')
            # Far from the compass center, a visible marker may be a different
            # station or HUD element. Continue on compass alone until near center.
        if require_target and not nav.behind and max(abs(chosen.pitch),abs(chosen.yaw)) <= 3 and source != 'target':
            return self._invalid('unconfirmed_forward_target')
        self.bad=0
        if not nav.behind and max(abs(chosen.pitch),abs(chosen.yaw)) <= 3:
            self.stable+=1
            if self.stable>=3:
                self.done=True
                return Decision('aligned',source=source)
            return Decision('settle',source=source)
        self.stable=0
        axis='pitch' if abs(chosen.pitch)>=abs(chosen.yaw) else 'yaw'
        err=getattr(chosen,axis)
        if abs(err)<1:
            return self._invalid('ambiguous_direction')
        # Approximately 5--10 decisions/second with real HUD inference time;
        # finite pulse, no integral accumulation, no long open-loop holds.
        sign=1 if err>0 else -1
        if self.last_pulse and self.last_pulse[:3]==(axis,sign,source) and self.last_pulse[3]-abs(err)<.25:
            self.stalls+=1
        else:
            self.stalls=0
        self.last_pulse=(axis,sign,source,abs(err))
        if self.stalls>=12:
            self.done=True
            return Decision('abort',source='no_progress')
        minimum=min(.24,.12+.03*(self.stalls//2))
        pulse=max(minimum,min(.18,abs(err)*.55/24))
        return Decision('pulse',axis,sign,pulse,source)

    def _invalid(self, reason):
        self.stable=0
        self.last_pulse=None
        self.stalls=0
        self.bad+=1
        if self.bad>=self.max_bad_frames:
            self.done=True
            return Decision('abort',source=reason)
        return Decision('hold',source=reason)
