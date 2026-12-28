"""Read-only synthetic-testable raw Status collector; no input or game discovery."""
import hashlib,json,os,uuid
from pathlib import Path
from trade_snapshot_adapter import timestamp,Rejected
from station_transient_pause_candidate import RawProof
from jump_runtime_adapter import TransientSnapshot

def read_status(path,scope,*,clock,wall,owner_reader,journal_verify,
                session_time,location_time):
    """Call with real independent owner/window and journal proof collectors.
    The collector itself never establishes ownership or sends input.
    """
    before_owner=owner_reader()
    if (before_owner.scope!=scope or before_owner.foreground is not True or before_owner.active is not True
        or before_owner.other_assists is not False or before_owner.cancel_requested is not False
        or before_owner.manual_takeover is not False):
        raise Rejected("fast owner guard denied")
    path=Path(path)
    if path.name!="Status.json":raise Rejected("unexpected snapshot path")
    started=clock()
    with path.open("rb",buffering=0) as f:
        pre=os.fstat(f.fileno())
        if not 0<=pre.st_size<=1048576:raise Rejected("oversized Status")
        raw=f.read(pre.st_size+1)
        post=os.fstat(f.fileno())
    cur=path.stat()
    key=lambda st:(st.st_ino,st.st_size,st.st_mtime_ns)
    if key(pre)!=key(post) or key(post)!=key(cur) or len(raw)!=pre.st_size:
        raise TransientSnapshot("Status.json changed while reading")
    w=wall()
    try:obj=json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError,json.JSONDecodeError) as exc:
        if 0<=w-cur.st_mtime<=.35:raise TransientSnapshot("Status.json incomplete during recent write") from exc
        raise Rejected("invalid stale Status") from exc
    if type(obj) is not dict or obj.get("event")!="Status":raise Rejected("invalid Status event")
    d=obj.get("Destination")
    if type(d) is not dict or (d.get("System"),d.get("Body"),d.get("Name"))!=scope.target:
        raise Rejected("exact station destination changed")
    t=timestamp(obj.get("timestamp"))
    if t<session_time or t<location_time or not 0<=w-t<=2 or not 0<=w-cur.st_mtime<=.5:
        raise Rejected("stale or future Status")
    # Independent verifier must validate current session/ship/exact station
    # proof and unchanged original journal tail, not echo Scope assertions.
    if journal_verify(scope)!=scope.journal:raise Rejected("journal proof/tail changed")
    after_owner=owner_reader()
    if after_owner!=before_owner:raise Rejected("owner/window changed during read")
    end=clock()
    if not 0<=end-started<=.15:raise Rejected("status read consumed pause budget")
    return RawProof(scope,uuid.uuid4().hex,cur.st_mtime_ns,hashlib.sha256(raw).hexdigest(),
                    started,w-t,w-cur.st_mtime,obj.get("Flags"),obj.get("Flags2"),obj.get("GuiFocus"),True,True)
