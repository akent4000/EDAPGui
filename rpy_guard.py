"""Pure safety calculations for native closed-loop ship alignment.

A curve is untrusted calibration input. Never extrapolate it past the last
measured point or turn an implausible rate into a key hold. This module has
no game I/O. All observations must be obtained by the calling controller.
"""
from dataclasses import dataclass
import math
from collections.abc import Mapping
from numbers import Real

MAX_CLOSED_LOOP_HOLD = 3.0
MAX_OPEN_LOOP_HOLD = 60.0
DEFAULTS = {"roll": 80.0, "pitch": 33.0, "yaw": 8.0}
OFFSET = {"roll": "roll", "pitch": "pit", "yaw": "yaw"}


def finite(value):
    # ONNX detections may supply numpy real scalars; reject bools, arrays,
    # non-finite numbers and oversized integers without leaking exceptions.
    try:
        return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)
    except (TypeError, ValueError, OverflowError):
        return False


def plausible_rate(angle, rate, nominal, *, training=False):
    if not all(finite(v) for v in (angle, rate, nominal)):
        return False
    if not 0 < angle <= 180 or not 1 <= nominal <= 180:
        return False
    # The measured large-angle Type-9 yaw anomalies (.45, 201.78 deg/s)
    # must not enter or be used as plausible curve control points.
    lower = .4 if angle >= 30 else (.2 if training else .05)
    return nominal * lower <= rate <= nominal * 3 and rate > 0


def observation_source(observation):
    """Distinguish a solid visual target from compass-only reacquisition."""
    if not isinstance(observation, Mapping):
        return None
    if any(not finite(observation.get(k)) or abs(observation[k]) > 180
           for k in ("roll", "pit", "yaw")):
        return None
    if observation.get("tar_occ") is not False:
        return None
    behind = observation.get("tar_behind")
    if type(behind) is not bool:
        return None
    nav, tar = observation.get("used_nav"), observation.get("used_tar")
    if nav is False and tar is True and not behind:
        return "target"
    if nav is True and tar is False:
        return "compass"
    return None


def target_verified(observation):
    return observation_source(observation) == "target"


def safe_curve_points(curve, nominal):
    """Validate the entire curve, without mutating it."""
    if not isinstance(curve, Mapping) or not curve:
        return None
    points = []
    try:
        for raw_angle, rate in curve.items():
            if isinstance(raw_angle, bool):
                return None
            angle = float(raw_angle)
            if not plausible_rate(angle, rate, nominal):
                return None
            points.append((angle, float(rate)))
    except (TypeError, ValueError, OverflowError):
        return None
    points.sort()
    if any(a[0] == b[0] for a, b in zip(points, points[1:])):
        return None
    return tuple(points)


@dataclass(frozen=True)
class MotionPlan:
    seconds: float
    rate: float
    clipped: bool
    fallback: bool
    reason: str


def plan_motion(angle, nominal, curve, *, closed_loop):
    if not finite(angle) or not finite(nominal) or not 1 <= nominal <= 180:
        return MotionPlan(0.0, 0.0, False, False, "invalid_input")
    amount = float(abs(angle))
    if amount > (180 if closed_loop else 360):
        return MotionPlan(0.0, 0.0, False, False, "invalid_angle")
    if amount == 0:
        return MotionPlan(0.0, nominal, False, False, "already_aligned")

    points = safe_curve_points(curve, nominal)
    fallback = points is None
    rate = nominal
    if points:
        if amount <= points[0][0]:
            rate = points[0][1]
        elif amount >= points[-1][0]:
            # Clamp the last learned value instead of extrapolating.
            rate = points[-1][1]
        else:
            for (lo, lv), (hi, hv) in zip(points, points[1:]):
                if lo <= amount <= hi:
                    rate = lv + (hv - lv) * (amount - lo) / (hi - lo)
                    break
        if not plausible_rate(min(amount, 180), rate, nominal):
            rate = nominal
            fallback = True
    requested = amount / rate
    if not math.isfinite(requested) or requested <= 0:
        return MotionPlan(0.0, 0.0, False, fallback, "invalid_hold")
    if closed_loop:
        clipped = requested > MAX_CLOSED_LOOP_HOLD
        return MotionPlan(min(requested, MAX_CLOSED_LOOP_HOLD), rate, clipped, fallback,
                          "bounded_reobserve" if clipped else "reobserve")
    # Open-loop callers request an intentional physical angle; silently
    # truncating it would falsely tell departure/reposition code it finished.
    if requested > MAX_OPEN_LOOP_HOLD:
        return MotionPlan(0.0, rate, False, fallback, "open_loop_hold_too_long")
    return MotionPlan(requested, rate, False, fallback, "open_loop")


def validated_sample(axis, before, after, commanded_angle, plan, nominal, *, prior, context_stable):
    """Return one measured (angle, rate) or refuse training entirely."""
    if (axis not in OFFSET or context_stable is not True or not finite(commanded_angle)
            or not target_verified(prior) or not target_verified(before)
            or not target_verified(after) or not isinstance(plan, MotionPlan)
            or plan.clipped or plan.fallback or not 0 < plan.seconds <= MAX_CLOSED_LOOP_HOLD):
        return None
    key = OFFSET[axis]
    # Roll about the target is undefined when pitch/yaw are near centre.
    if axis == "roll" and any(max(abs(o["pit"]), abs(o["yaw"])) < 8
                              for o in (before, after)):
        return None
    delta = before[key] - after[key]
    # Reject missing progress, wrong direction, wraparound and tiny noise.
    if delta * commanded_angle <= 0 or not .25 <= abs(delta) <= 180:
        return None
    # A large demand that achieved only a tiny angle is not a small,
    # intentional measurement. Do not poison any point with that failure.
    if abs(delta) < abs(commanded_angle) * .2:
        return None
    rate = abs(delta) / plan.seconds
    if not plausible_rate(abs(delta), rate, nominal, training=True):
        return None
    return abs(delta), rate


