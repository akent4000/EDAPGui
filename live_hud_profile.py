"""Resolve a previously calibrated HUD profile from exact current local evidence.
No control, screen capture, network or configuration writes.
"""
import json
from pathlib import Path
from ship_hud_calibration import read_graphics_layout,select_profile,PROFILE_FILE
from jump_runtime_adapter import JumpEvidenceAdapter,_latest_session_cursor
from trade_snapshot_adapter import read_events,Rejected

def resolve_profile(directory,graphics,shape):
    directory=Path(directory)
    adapter=JumpEvidenceAdapter(directory);context=adapter.initialize()
    batch=read_events(directory,_latest_session_cursor(directory))
    if batch.cursor!=adapter.cursor or batch.pending_line or batch.capped:raise Rejected('changed journal while resolving HUD profile')
    rows=[r.data for r in batch.records]
    session_idx=max(i for i,d in enumerate(rows) if d.get('event')=='LoadGame')
    header=next((d for d in reversed(rows[:session_idx]) if d.get('event')=='Fileheader'),None)
    current=[d for d in rows[session_idx:] if d.get('event')=='Loadout']
    if not header or not current:raise Rejected('missing exact locale/loadout')
    d=current[-1]
    if context.loadout is None or d.get('ShipID')!=context.ship_id or d.get('Ship')!=context.loadout.ship or not d.get('ShipIdent'):
        raise Rejected('HUD ship identity unverified')
    ship={'type':d['Ship'],'id':d['ShipID'],'ident':d['ShipIdent']}
    layout=read_graphics_layout(Path(graphics),header.get('language'))
    if (layout['height'],layout['width'])!=tuple(shape):raise Rejected('HUD live geometry mismatch')
    p=select_profile(json.loads(PROFILE_FILE.read_text(encoding='utf-8-sig')),ship,layout)
    return p['profile_id'] if p is not None else None
