"""Offline candidate faster bounded JSON snapshot read for Elite Dangerous.

No capture/control, no caching, no retry, no waiting, no live-game read on
import. Retains every before/after/open-path identity comparison in the current
reader, adds exact byte-count verification, and leaves freshness/flags/target
checks to the same existing caller. Never accepts concurrent mutation. Uses the
observed file size to avoid reserving an eight-megabyte read for a tiny snapshot.
No claim of true filesystem atomicity: metadata checks cannot rule out every
possible same-size/mtime ABA writer. No locks that could block the game writer.
"""
import json,os,time
from trade_snapshot_adapter import Rejected,MAX_SNAPSHOT
from jump_runtime_adapter import TransientSnapshot


def stable_json_sized(path):
    """One read, same transient/hard error policy; no cached values or retry."""
    try:
        with path.open('rb',buffering=0) as f:
            before=os.fstat(f.fileno())
            # Keep original maximum. Read one extra byte to detect growth even
            # if metadata looks unchanged; don't trust a size without checking.
            raw=f.read(min(before.st_size+1,MAX_SNAPSHOT+1))
            after=os.fstat(f.fileno())
        current=path.stat()
        identity=lambda s:(s.st_ino,s.st_size,s.st_mtime_ns)
        if identity(before)!=identity(after) or identity(after)!=identity(current):raise TransientSnapshot(f'{path.name} changed while reading')
        if len(raw)>MAX_SNAPSHOT or before.st_size>MAX_SNAPSHOT:raise Rejected(f'{path.name} oversized')
        if len(raw)!=before.st_size:raise TransientSnapshot(f'{path.name} changed while reading')
        try:data=json.loads(raw.decode('utf-8-sig'))
        except (UnicodeError,json.JSONDecodeError) as exc:
            if 0<=time.time()-current.st_mtime<=.35:raise TransientSnapshot(f'{path.name} incomplete during recent write') from exc
            raise Rejected(f'{path.name} invalid JSON') from exc
    except TransientSnapshot:raise
    except (OSError,ValueError,TypeError) as exc:raise Rejected(f'{path.name} unavailable or invalid') from exc
    if not isinstance(data,dict):raise Rejected(f'{path.name} must be a JSON object')
    return data,current.st_mtime
