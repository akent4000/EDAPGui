"""Offline-only synthetic EDAPGui telemetry research trace, never a live evidence source."""
from dataclasses import dataclass
import json
from pathlib import Path
import tempfile
import math

from trade_snapshot_adapter import read_events, Cursor, Rejected, timestamp
from jump_runtime_adapter import _stable_json, TransientSnapshot

SCHEMA = 'edap.synthetic-telemetry.v1'
MAX_FRAMES = 512
MAX_BYTES = 1_000_000
MAX_DURATION_NS = 600_000_000_000
MAX_EVENTS = 128
FIXTURE_EPOCH = 946684800  # 2000-01-01 UTC, only synthetic timestamps
SNAPSHOTS = ('Status.json', 'NavRoute.json', 'Cargo.json', 'Market.json')
EVENTS = frozenset(('LoadGame','Location','Docked','Undocked','FSDTarget','StartJump',
                    'FSDJump','SupercruiseEntry','SupercruiseExit','Market','MarketBuy',
                    'MarketSell','NavRoute','NavRouteClear','RefuelAll','RepairAll',
                    'RestockVehicle','Cargo','Shutdown','Interdicted'))
# This is a reduced research schema, not a byte-for-byte export or replay of the
# live evidence gate. Neither arbitrary strings, cursor anchors nor real IDs are saved.
NUMBERS = frozenset(('Flags','Flags2','GuiFocus','Cargo','FuelMain','FuelReservoir',
                     'Count','FuelUsed','FuelLevel','JumpDist','BuyPrice','SellPrice',
                     'Stock','Demand','TotalCost','TotalSale'))
IDS = {'SystemAddress':'system-id','MarketID':'market-id','ShipID':'ship-id','BodyID':'body-id'}
NAMES = {'StarSystem':'system','StationName':'station','Name':'name','Type':'commodity',
         'Ship':'ship','Body':'body'}
BOOLEANS = frozenset(('Docked','Stolen'))
OBJECTS = frozenset(('Destination','Fuel'))
ARRAYS = frozenset(('Route','Inventory','Items'))

@dataclass(frozen=True)
class Frame:
    tick_ns: int
    outcome: str
    payload: dict

class Aliases:
    def __init__(self):
        self.map = {}
    def get(self, kind, value):
        # IDs opaque but comparable; never hash real strings into public identifiers.
        key = (kind,type(value).__name__,value)
        if key not in self.map:
            self.map[key] = 1 + sum(k[0] == kind for k in self.map)
        return self.map[key] if kind.endswith('-id') else f'{kind}-{self.map[key]}'
    def project(self, node, *, depth=0):
        if depth > 4 or not isinstance(node, dict):
            raise Rejected('invalid projected structure')
        result = {}
        for k,v in sorted(node.items()):
            if k in NUMBERS and type(v) in (int,float) and math.isfinite(v):
                result[k] = v
            elif k in BOOLEANS and type(v) is bool:
                result[k] = v
            elif k in IDS and type(v) is int:
                result[k] = self.get(IDS[k], v)
            elif k in NAMES and type(v) is str and len(v) <= 256:
                # Name means commodity in market/cargo rows; fixture uses that convention.
                result[k] = self.get('commodity' if k == 'Name' else NAMES[k], v)
            elif k == 'timestamp':
                relative = timestamp(v) - FIXTURE_EPOCH
                if not 0 <= relative <= MAX_DURATION_NS // 1_000_000_000:
                    raise Rejected('timestamp outside synthetic fixture clock')
                result['event_offset_s'] = relative
            elif k == 'event' and type(v) is str:
                result[k] = v if v in EVENTS else 'Other'
            elif k in OBJECTS and isinstance(v,dict):
                result[k] = self.project(v,depth=depth+1)
            elif k in ARRAYS and isinstance(v,list):
                if len(v) > 1024:
                    raise Rejected('projection array limit')
                result[k] = [self.project(n,depth=depth+1) for n in v]
        return result

def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                      allow_nan=False).encode('ascii')

class Recorder:
    """Explicit synthetic fixture runner. No default live path, sleep, poll or input."""
    def __init__(self, directory, cursor, *, fixture_root, clock_ns, stable=_stable_json,
                 events=read_events, max_frames=MAX_FRAMES, max_bytes=MAX_BYTES,
                 max_duration_ns=MAX_DURATION_NS):
        self.directory = Path(directory).resolve(strict=True)
        allowed = Path(fixture_root).resolve(strict=True)
        # Both path and marker intentionally explicit; this is not a general capture CLI.
        temp_root = Path(tempfile.gettempdir()).resolve(strict=True)
        if (self.directory == temp_root or not self.directory.is_relative_to(temp_root)
            or self.directory != allowed or (self.directory/'.synthetic-fixture').read_text(encoding='ascii') != SCHEMA):
            raise ValueError('only explicitly marked synthetic fixture directory is supported')
        if not (1 <= max_frames <= MAX_FRAMES and 256 <= max_bytes <= MAX_BYTES
                and 0 <= max_duration_ns <= MAX_DURATION_NS):
            raise ValueError('invalid trace budgets')
        self.cursor = cursor
        self.clock = clock_ns
        self.start = clock_ns()
        self.stable = stable
        self.events = events
        self.aliases = Aliases()
        self.max_frames, self.max_bytes, self.duration = max_frames,max_bytes,max_duration_ns
        self.frames = []
        self.bytes = len(_encoded({'schema':SCHEMA,'frames':[]}))
    def _safe_inputs(self):
        # Disallow links/junction escapes. Only explicitly named game-shaped fixture files.
        for p in list(self.directory.glob('Journal.*.log')) + [self.directory/n for n in SNAPSHOTS]:
            if p.resolve().parent != self.directory or p.is_symlink():
                raise Rejected('fixture path escape')
    def capture(self):
        if len(self.frames) >= self.max_frames:
            raise Rejected('trace frame limit')
        tick = self.clock()-self.start
        if type(tick) is not int or tick < 0 or tick > self.duration or (self.frames and tick < self.frames[-1]['tick_ns']):
            raise Rejected('trace clock or duration')
        next_cursor, next_aliases = self.cursor, self.aliases
        try:
            self._safe_inputs()
            batch = self.events(self.directory,self.cursor,max_records=MAX_EVENTS)
            if batch.capped:
                outcome,payload = 'journal_cap',{}
            elif batch.pending_line:
                outcome,payload = 'journal_pending',{}
            else:
                first = {n:self.stable(self.directory/n) for n in SNAPSHOTS}
                second = {n:self.stable(self.directory/n) for n in SNAPSHOTS}
                tail = self.events(self.directory,batch.cursor,max_records=1)
                if first != second or tail.cursor != batch.cursor or tail.records or tail.pending_line or tail.capped:
                    outcome,payload = 'generation_changed',{}
                else:
                    # Aliasing is transactional; rejected samples cannot influence later aliases.
                    next_aliases = Aliases()
                    next_aliases.map = self.aliases.map.copy()
                    payload = {'snapshots':{n:next_aliases.project(first[n][0]) for n in SNAPSHOTS},
                               'events':[{'sequence':r.sequence,'data':next_aliases.project(r.data)}
                                         for r in batch.records]}
                    outcome = 'ok'
                    next_cursor = batch.cursor
        except TransientSnapshot:
            outcome,payload = 'transient_snapshot',{}
        except (OSError,ValueError,TypeError,OverflowError):
            # Do not publish exception strings or path components.
            outcome,payload = 'rejected',{}
            next_aliases = self.aliases
        completed = self.clock()-self.start
        if type(completed) is not int or not tick <= completed <= self.duration:
            raise Rejected('trace clock or duration')
        candidate = {'tick_ns':tick,'outcome':outcome,'payload':payload}
        size = len(_encoded(candidate)) + bool(self.frames)
        if self.bytes + size > self.max_bytes:
            raise Rejected('trace byte limit')
        self.frames.append(candidate)
        self.bytes += size
        self.cursor,self.aliases = next_cursor,next_aliases
        return candidate
    def export(self):
        return _encoded({'schema':SCHEMA,'frames':self.frames})

class Replay:
    """Pure virtual-time playback. Consumer may assert callback observations, never input."""
    def __init__(self, blob):
        if type(blob) is not bytes or len(blob) > MAX_BYTES:
            raise ValueError('trace byte limit')
        trace = json.loads(blob)
        if set(trace) != {'schema','frames'} or trace['schema'] != SCHEMA or type(trace['frames']) is not list:
            raise ValueError('bad trace envelope')
        if len(trace['frames']) > MAX_FRAMES:
            raise ValueError('trace frame limit')
        prev = -1
        seq = None
        for f in trace['frames']:
            if (not isinstance(f,dict) or set(f) != {'tick_ns','outcome','payload'}
                or type(f['tick_ns']) is not int or not prev <= f['tick_ns'] <= MAX_DURATION_NS
                or f['tick_ns'] < 0 or f['outcome'] not in
                {'ok','generation_changed','journal_pending','journal_cap','transient_snapshot','rejected'}
                or type(f['payload']) is not dict):
                raise ValueError('bad replay frame')
            prev = f['tick_ns']
            if f['outcome'] != 'ok':
                if f['payload']:
                    raise ValueError('failed sample contains evidence')
                continue
            p = f['payload']
            if set(p) != {'snapshots','events'} or type(p['snapshots']) is not dict or set(p['snapshots']) != set(SNAPSHOTS) or type(p['events']) is not list or len(p['events']) > MAX_EVENTS:
                raise ValueError('bad replay payload')
            for event in p['events']:
                if (type(event) is not dict or set(event) != {'sequence','data'}
                    or type(event['sequence']) is not int or event['sequence'] < 1
                    or type(event['data']) is not dict
                    or (seq is not None and event['sequence'] != seq+1)):
                    raise ValueError('discontinuous replay journal')
                seq = event['sequence']
        self.frames = trace['frames']
        self.tick_ns = 0
    def run(self, observe):
        # Repeated runs deterministic, no sleeps; callback receives an isolated JSON copy.
        self.tick_ns = 0
        for f in self.frames:
            self.tick_ns = f['tick_ns']
            observe(json.loads(_encoded(f)))
