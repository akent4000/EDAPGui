"""Telemetry-only candidate for local game alignment release. No input/IO.
An observed release receipt is not a motion permit or physical proof.
"""
from dataclasses import asdict
from trade_snapshot_adapter import Batch,Cursor
import math

def snapshot_release(manager, *, run_id, destination, window, probe, now_mono, now_wall):
    if not isinstance(run_id,str) or not run_id or type(destination) is not tuple or len(destination)!=3:
        return None
    if not isinstance(probe,dict) or not all(k in probe for k in ("reason","kind","detail","elapsed")):
        return None
    if not all(type(v) in (float,int) and math.isfinite(v) for v in (now_mono,now_wall)):
        return None
    # Never block the engine/UI on a possibly hung watchdog lock.
    if manager.thread.is_alive() or not manager.leases.lock.acquire(False):
        return None
    try:
        # Count tracked keys only: an empty mapping is not OS/physical proof.
        if not manager.leases.closed or manager.leases.held or manager.error is not None or not manager.stop.is_set():
            return None
        return {"schema":1,"run_id":run_id,"destination":destination,"window":window,
                "probe":dict(probe),"lease_closed":True,"tracked_keys_empty":True,
                "watchdog_joined":True,"watchdog_error":False,"release_mono":now_mono,
                "release_wall":now_wall,"authorizes_input":False}
    finally:manager.leases.lock.release()

def finalize_idle(receipt, batch, tail, *, helper_idle, other_assists, mode, now_mono, now_wall):
    if not isinstance(receipt,dict) or receipt.get("authorizes_input") is not False:
        return None
    if helper_idle is not True or other_assists is not False or mode is not None:
        return None
    if not isinstance(batch,Batch) or batch.pending_line or batch.capped or not batch.records:
        return None
    if not isinstance(tail,Batch) or tail.pending_line or tail.capped or tail.records or tail.cursor!=batch.cursor:
        return None
    r=batch.records[-1]
    if r.file!=batch.cursor.file or r.sequence!=batch.cursor.sequence or r.offset>=batch.cursor.offset:
        return None
    if not all(type(v) in (float,int) and math.isfinite(v) for v in (now_mono,now_wall)) or now_mono<receipt["release_mono"]:
        return None
    return {**receipt,"helper_idle":True,"other_assists":False,"idle_mono":now_mono,"idle_wall":now_wall,
            "journal_cursor":asdict(batch.cursor),"authorizes_input":False}
