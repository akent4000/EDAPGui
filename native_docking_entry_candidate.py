"""Native entry-point candidate; deliberately not deployed.
A commissioned evidence adapter must implement the callbacks below.
It must not use a fixed sleep as distance or invent observed values.
"""
from night_docking_guard import *
from dataclasses import dataclass

@dataclass(frozen=True)
class RequestEvidence:
    station: Station
    captured_at: float
    distance_km: float
    selected_exact_request: bool
    exact_range_target: bool
    foreground: bool
    normal_space: bool

def execute(*,station,observe_range,prepare_request,observe_request,
            read_tail,submit_exact_request,read_events,observe_state,
            now,sleep,log,range_timeout=20.,dock_timeout=240.):
    """Call only after an exact normal-space station exit, throttle zero.
    observe_range: exact cockpit station+two distance labels+speed, fresh.
    prepare_request: only non-submitting menu navigation.
    observe_request: fresh contact header + exact selected action + right HUD
    station/distance, no motion; independent status/foreground revalidation.
    submit_exact_request: one action; revalidate capture and journal tail before
    issuance (no retransmission on uncertainty).
    """
    gate=RangeGate(station)
    deadline=now()+range_timeout
    while now()<deadline:
        sample=observe_range()
        if gate.consume(sample,now()):
            break
        if sample and sample.verified and sample.distance_km>7.5:
            raise DockingStop("outside_verified_docking_range; no blind forward motion")
        sleep(.1)
    else:
        raise DockingStop("range_or_speed_unverified; no request")
    # The HUD may disappear inside Contacts, so the final panel distance must
    # be obtained separately rather than carrying the earlier read by faith.
    if not prepare_request():
        raise DockingStop("contacts_preparation_unverified")
    q=observe_request()
    t=now()
    if (not isinstance(q,RequestEvidence) or not same_station(q.station,station)
            or not finite_number(q.captured_at) or not 0<=t-q.captured_at<=.5
            or q.selected_exact_request is not True or q.exact_range_target is not True
            or q.foreground is not True or q.normal_space is not True
            or not finite_number(q.distance_km) or not 0<q.distance_km<=7.5):
        raise DockingStop("final_panel_range_or_action_unverified")
    tail=read_tail()
    if now()-q.captured_at>.5:
        raise DockingStop("final_panel_proof_expired")
    if submit_exact_request(q,tail) is not True:
        raise DockingStop("request_not_confirmed; no retry")
    wait_request_receipt(read_events,tail,station,now,sleep,log)
    # Native ADC takes over. Wait only; no input.
    return bounded_queue_wait(observe_state,now,sleep,timeout=dock_timeout,
                              phase="dock",expected=station,log=log)
