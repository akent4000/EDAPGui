"""Bounded simultaneous keyboard pulses for the Elite Dangerous game adapter."""
import time

KEYS={('pitch',1):'PitchUpButton',('pitch',-1):'PitchDownButton',('yaw',1):'YawRightButton',('yaw',-1):'YawLeftButton',('roll',1):'RollRightButton',('roll',-1):'RollLeftButton'}

def apply_pulses(keys,pulses,context_ok,monotonic=time.monotonic,sleep=time.sleep):
    if not pulses or len(pulses)>3 or len({p.axis for p in pulses})!=len(pulses):
        return False
    if getattr(keys,'activate_window',True):return False
    plan=[]; seen=set()
    for p in pulses:
        name=KEYS.get((p.axis,p.sign));binding=keys.keys.get(name)
        if not binding or binding.get('mods') or binding.get('hold') or not (.04<=p.duration<=.24):return False
        code=binding['key']
        if code in seen:return False
        seen.add(code);plan.append((name,p.duration))
    held={}
    try:
        for name,duration in plan:
            if not context_ok():return False
            # Record before send; an interrupt after PressKey still releases it.
            held[name]=monotonic()+duration
            keys.send(name,state=1,repeat_delay=.005)
        while held:
            if not context_ok():return False
            now=monotonic()
            for name in sorted(list(held),key=held.get):
                if monotonic()>=held[name]:
                    keys.send(name,state=0,repeat_delay=.005)
                    del held[name]
            if held:sleep(min(.015,max(.001,min(held.values())-monotonic())))
        return True
    finally:
        for name in tuple(held):
            keys.send(name,state=0,repeat_delay=.005)
