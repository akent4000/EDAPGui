"""Local per-ship calibration cache for the Elite Dangerous game; no game input."""
import hashlib
import json
from pathlib import Path
import math
import os
import tempfile

MAX_CACHE_BYTES=256*1024
MAX_PROFILES=64

def loadout_fingerprint(event):
    modules=event.get('Modules')
    mass=event.get('UnladenMass')
    if not isinstance(modules,list) or not isinstance(mass,(int,float)) or not math.isfinite(mass):return None
    engine=next((m for m in modules if isinstance(m,dict) and m.get('Slot')=='MainEngines'),None)
    if not engine or not isinstance(engine.get('Item'),str):return None
    key=[round(mass,1),engine['Item'],engine.get('Engineering',{})]
    return hashlib.sha256(json.dumps(key,sort_keys=True,separators=(',',':')).encode()).hexdigest()[:20]

def profile_key(ship,status):
    if not isinstance(ship,dict) or not isinstance(status,dict):return None
    kind=ship.get('type');ident=ship.get('ship_id');fingerprint=ship.get('alignment_loadout');flags=status.get('Flags');pips=status.get('pips') or status.get('Pips');cargo=status.get('Cargo');capacity=ship.get('cargo_capacity')
    if not isinstance(kind,str) or not kind or type(ident) is not int or ident<0 or not isinstance(fingerprint,str) or not isinstance(flags,int):return None
    engine=pips.get('engine') if isinstance(pips,dict) else (pips[1]/2 if isinstance(pips,list) and len(pips)==3 and isinstance(pips[1],(int,float)) else None)
    if not isinstance(engine,(int,float)) or not math.isfinite(engine) or not 0<=engine<=4:return None
    if not isinstance(cargo,(int,float)) or not math.isfinite(cargo) or cargo<0 or not isinstance(capacity,(int,float)) or not math.isfinite(capacity) or capacity<0:return None
    # Separate empty, light/medium/heavy/full cargo and normal/supercruise.
    load=0 if cargo==0 else min(4,max(1,math.ceil(cargo/max(1,capacity)*4)))
    return f'{kind}:{ident}:{fingerprint}:{"sc" if flags & 16 else "normal"}:{engine:g}:{load}'

def _read(path):
    try:
        p=Path(path)
        if p.stat().st_size>MAX_CACHE_BYTES:return {}
        obj=json.loads(p.read_text(encoding='utf-8'))
        if isinstance(obj,dict) and obj.get('version')==1 and isinstance(obj.get('profiles'),dict):
            return {k:v for k,v in obj['profiles'].items() if isinstance(k,str) and isinstance(v,dict)}
    except (OSError,ValueError,TypeError):pass
    return {}

def load_calibration(path,key):
    return _read(path).get(key) if key else None

def save_calibration(path,key,calibration):
    if not key or not isinstance(calibration,dict):return False
    p=Path(path);profiles=_read(p);profiles.pop(key,None);profiles[key]=calibration
    profiles=dict(list(profiles.items())[-MAX_PROFILES:])
    data=json.dumps({'version':1,'profiles':profiles},ensure_ascii=False,allow_nan=False,indent=2)
    if len(data.encode())>MAX_CACHE_BYTES:return False
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=p.parent,prefix=p.name+'.',suffix='.tmp',delete=False) as f:
            temporary=f.name;f.write(data);f.flush();os.fsync(f.fileno())
        os.replace(temporary,p);temporary=None;return True
    finally:
        if temporary is not None:
            try:os.unlink(temporary)
            except OSError:pass
