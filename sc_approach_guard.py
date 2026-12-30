"""Fail-closed guard for orbital-station approach in Elite Dangerous.

Pure decisions and bounded read-only Status/Journal evidence; no game input.
A positive obstruction, decreasing planetary altitude, missing exact target or
unexpected exit latches STOP. Restart requires explicit operator action, not an
automatic blind turn toward a planet. An independent recovery controller can
later supply verified outward clearance before restart.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
import json
import os
from time import sleep, time, monotonic

SC=1<<4
MAIN=1<<24
LATLONG=1<<21
AVG_ALT=1<<29
GLIDE=1<<12
SCO=1<<20
UNSAFE= (1<<0)|(1<<1)|(1<<17)|(1<<20)|(1<<23)|(1<<30)
UNSAFE2=(1<<0)|(1<<1)|(1<<2)|(1<<17)|(1<<18)|(1<<19)|SCO|(1<<21)

class ApproachStop(RuntimeError):
    """Stop the current approach and require a reviewed new attempt."""

def number(v):
    return type(v) in (float,int) and isfinite(v)

def epoch(v):
    try:
        dt=datetime.strptime(v,'%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError,TypeError):
        raise ApproachStop('invalid Status timestamp')

def identity(status):
    d=status.get('Destination')
    if not isinstance(d,dict):
        raise ApproachStop('missing station destination')
    k=d.get('System'),d.get('Body'),d.get('Name')
    if (type(k[0]) is not int or k[0]<=0 or type(k[1]) is not int or k[1]<=0
        or not isinstance(k[2],str) or not k[2].strip()):
        raise ApproachStop('invalid station destination')
    return k

def read_status(path,*,wall=time,pause=sleep):
    path=Path(path)
    for attempt in range(3):
        try:
            a=path.stat()
            if a.st_size>65536: raise ApproachStop('oversize Status')
            raw=path.read_bytes()
            b=path.stat()
            if ((a.st_size,a.st_mtime_ns,a.st_ino)!=(b.st_size,b.st_mtime_ns,b.st_ino)
                or len(raw)!=a.st_size):
                raise OSError('Status changed')
            s=json.loads(raw)
            if type(s) is not dict or s.get('event')!='Status':
                raise ApproachStop('invalid Status event')
            t=epoch(s.get('timestamp'))
            now=wall()
            if not -3<=now-t<=12 or not -1<=now-b.st_mtime<=12:
                raise ApproachStop('stale Status')
            return s
        except (OSError,ValueError,UnicodeError):
            if attempt<2:pause(.025)
    raise ApproachStop('Status read failed')

def choose_occluded(solid_score,occluded_score,threshold):
    # A confident dashed marker is never overridden by a stronger solid label.
    return (number(occluded_score) and number(threshold) and occluded_score>=threshold
            and threshold>0) or (number(occluded_score) and occluded_score>0
                and number(solid_score) and occluded_score>solid_score)

@dataclass
class StationApproachGuard:
    destination:tuple
    previous_altitude:float|None=None
    previous_sample:tuple|None=None
    reason:str|None=None
    drop_requested:bool=False
    deadline:float=field(default_factory=lambda:monotonic()+45*60)

    def stop(self,reason):
        if self.reason is None:self.reason=reason
        raise ApproachStop(self.reason)

    def observe(self,s,marker=None,*,moving=False,require_solid=False):
        if self.reason:self.stop(self.reason)
        if monotonic()>=self.deadline:self.stop('station arrival deadline exceeded')
        try:
            if identity(s)!=self.destination:self.stop('exact station changed')
        except ApproachStop as e:self.stop(str(e))
        f=s.get('Flags');f2=s.get('Flags2')
        if type(f) is not int or type(f2) is not int or not f&MAIN or not f&SC:
            self.stop('supercruise not verified')
        if f&UNSAFE or f2&(UNSAFE2|GLIDE) or s.get('GuiFocus')!=0:
            self.stop('unsafe flight state')
        alt=s.get('Altitude')
        if alt is None:
            if f&(LATLONG|AVG_ALT):self.stop('planet altitude unavailable')
            self.previous_altitude=None
            self.previous_sample=None
        else:
            if not number(alt) or alt<0:self.stop('invalid planetary altitude')
            # Presence of planetary altimeter during a station approach is
            # independent evidence of a nearby world. Fail on low altitude or
            # any significant downward movement, before a hazardous drop.
            sample=(s.get('timestamp'),alt,s.get('PlanetRadius'),bool(f&AVG_ALT))
            if alt<=500000:self.stop('planetary altitude at or below 500 km')
            if self.previous_sample is not None and sample!=self.previous_sample:
                if sample[2:]!=self.previous_sample[2:]:
                    self.stop('planet altimeter reference changed')
                if self.previous_altitude-alt>max(50,self.previous_altitude*.0001):
                    self.stop('planetary altitude decreasing')
            self.previous_altitude=alt;self.previous_sample=sample
        if marker is not None and marker.get('tar_occ') is True:
            self.stop('dashed/occluded station marker')
        solid=bool(marker and marker.get('used_tar') is True and marker.get('tar_occ') is False
                   and marker.get('tar_behind') is False)
        if (moving or require_solid) and not solid:
            self.stop('solid forward station marker unverified')
        return solid

    def confirm_drop(self,s,marker):
        if self.drop_requested:self.stop('duplicate SC drop')
        self.observe(s,marker,require_solid=True)
        if not all(number(marker.get(axis)) and abs(marker[axis])<=3.0 for axis in ('pit','yaw')):
            self.stop('station marker not centered for SC drop')
        self.drop_requested=True

def exact_station_exit(path,offset,destination):
    """Only newly appended complete SC exit for exact station identity counts.
    A matching SupercruiseDestinationDrop alone never authorizes docking.
    Return None while no complete exit has arrived, True when verified.
    """
    path=Path(path)
    with path.open('rb') as f:
        f.seek(0,os.SEEK_END);size=f.tell()
        if size<offset or size-offset>1048576:raise ApproachStop('journal evidence rotated or too large')
        f.seek(offset);raw=f.read(size-offset)
    exited=False
    for line in raw.splitlines(keepends=True):
        if not line.endswith(b'\n'):break
        try:event=json.loads(line)
        except (UnicodeError,ValueError):raise ApproachStop('invalid appended journal record')
        t=event.get('event')
        if t in ('Fileheader','LoadGame','Shutdown','Died','Resurrect','Location','FSDJump','SupercruiseEntry'):
            raise ApproachStop('journal context changed: '+t)
        if t=='SupercruiseExit':
            if exited or event.get('BodyType')!='Station' or (event.get('SystemAddress'),event.get('BodyID'),event.get('Body'))!=destination or event.get('Taxi') is True or event.get('Multicrew') is True:
                raise ApproachStop('not an exact new station SC exit')
            exited=True
    return True if exited else None
