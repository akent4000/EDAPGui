"""Offline HUD capture planning candidate, no capture, detector, or game input.

When a compass observation is absent, a windshield target cannot influence the
existing planner: production discards candidate target unless nav is present
and forward. Keeping next capture narrow avoids repeated full union/target
inference, while the actual missing/stale observation still counts against the
existing planner limit. Nothing changes freshness, evidence, or target proof.
"""
from dataclasses import dataclass

@dataclass(frozen=True)
class CapturePlan:
    next_target_region:bool
    hold_for_target:bool
    use_existing_planner_step:bool
    reason:str
    authorizes_input:bool=False


def next_capture(nav,*,target_captured,far):
    """Only change absent compass case; all non-None observations remain unchanged.

    Call ordinary planner.step even on missing compass, with its original age
    and context. This prevents a repeated narrow miss from consuming only the
    permissive target-hold budget. Existing planner validates confidence/age.
    A subsequent observed compass that needs target still causes the previous
    hold/release and a fresh paired frame; never reuse an old target or fabricate.
    """
    if type(target_captured) is not bool or type(far) is not bool:raise ValueError('capture evidence must be explicit')
    if nav is None:return CapturePlan(False,False,True,'missing_compass_use_existing_invalid_step_and_reacquire_narrow')
    need_target=not far
    hold=not target_captured and need_target
    return CapturePlan(need_target,hold,not hold,'fresh_target_region_required' if hold else 'unchanged_existing_path')
