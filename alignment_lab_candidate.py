"""Offline-only dual-axis planner for Elite Dangerous HUD alignment."""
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
class Pulse:
    axis: str
    sign: int
    duration: float

@dataclass(frozen=True)
class Decision:
    status: str
    pulses: tuple = ()
    source: str = ""

    @property
    def release_schedule(self):
        """Absolute times relative to simultaneous onset, paired with axis."""
        return tuple(sorted((p.duration, p.axis) for p in self.pulses))

class AlignmentLab:
    """Pure planner: no capture/input. Preserve per-axis observation state."""
    def __init__(self, max_bad_frames=3):
        self.max_bad_frames=max(3,min(20,int(max_bad_frames)))
        self.bad=0
        self.stable=0
        self.steps=0
        self.done=False
        self.progress={}

    @staticmethod
    def valid(m,min_confidence=.55):
        return m is not None and not m.occluded and isfinite(m.confidence) and m.confidence>=min_confidence and all(isfinite(x) and abs(x)<=180 for x in (m.pitch,m.yaw))

    def step(self,nav,target=None,*,age=0.0,confirmed_context=True,require_target=False):
        if self.done:
            return Decision('stopped')
        self.steps+=1
        if not confirmed_context or self.steps>400:
            self.done=True
            return Decision('abort',source='context_changed' if not confirmed_context else 'step_limit')
        if not isfinite(age) or age<0 or age>.25:
            return self._invalid('stale_compass_frame')
        pair=self.valid(nav,.50) and not nav.behind and self.valid(target,.80) and not target.behind and max(abs(nav.pitch-target.pitch),abs(nav.yaw-target.yaw))<=5
        if not self.valid(nav) and not pair:
            return self._invalid('missing_or_weak_compass')
        chosen,source=nav,'compass'
        disagreement=float('inf')
        if not nav.behind and self.valid(target) and not target.behind:
            disagreement=max(abs(nav.pitch-target.pitch),abs(nav.yaw-target.yaw))
            if disagreement<=15:
                chosen,source=target,'target'
            elif max(abs(nav.pitch),abs(nav.yaw))<=12:
                return self._invalid('compass_target_disagreement')
        if not nav.behind and max(abs(chosen.pitch),abs(chosen.yaw))<=3:
            if require_target and (source!='target' or max(abs(nav.pitch),abs(nav.yaw))>6 or disagreement>4):
                return self._invalid('unconfirmed_forward_target')
            self.bad=0
            self.stable+=1
            if self.stable>=3:
                self.done=True
                return Decision('aligned',source=source)
            return Decision('settle',source=source)
        self.bad=0
        self.stable=0
        axes=('pitch','yaw')
        # Behind compass geometry is ambiguous near the antipode. Turn the
        # dominant axis until forward before allowing independent dual corrections.
        if nav.behind:
            axes=(max(axes,key=lambda a:abs(getattr(chosen,a))),)
        pulses=[]
        for axis in axes:
            err=getattr(chosen,axis)
            key=axis,source,nav.behind
            if abs(err)<=3:
                self.progress.pop(key,None)
                continue
            sign=1 if err>0 else -1
            previous=self.progress.get(key)
            if previous is None or previous[0]!=sign or previous[1]-abs(err)>=.25:
                best,stalls=abs(err),0
            else:
                best,stalls=previous[1],previous[2]+1
            self.progress[key]=(sign,best,stalls)
            if stalls>=12:
                self.done=True
                return Decision('abort',source='no_progress')
            minimum=min(.24,.12+.03*(stalls//2))
            duration=max(minimum,min(.18,abs(err)*.55/24))
            pulses.append(Pulse(axis,sign,duration))
        if not pulses:
            return self._invalid('ambiguous_direction')
        return Decision('pulse',tuple(pulses),source)

    def _invalid(self,reason):
        self.stable=0
        self.bad+=1
        if self.bad>=self.max_bad_frames:
            self.done=True
            return Decision('abort',source=reason)
        return Decision('hold',source=reason)
