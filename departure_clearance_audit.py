"""Read-only, supervised post-native ADC station-clearance audit.
No movement/zero/throttle/steering/flight input. Native handoff inside masslock
is never complete; separate explicitly supervised clearance is observed.
"""
from dataclasses import dataclass,asdict
from enum import Enum
from math import isfinite,floor
from departure_task_runtime import Checkpoint,Phase as NativePhase,View,DepartureProof,_view,CHANGES,require
from departure_native_recognition import IndependentClearance
from trade_snapshot_adapter import Batch,Rejected
from multi_jump_sequence import _contiguous
from EDAP_data import FlagsDocked,FlagsLandingGearDown,FlagsFsdMassLocked,FlagsIsInDanger

class Phase(str,Enum):
    SUPERVISED='supervised_clearance'
    WAIT_SETTLED='wait_settled'
    PAUSED_DANGER='paused_danger_read_only'
    COMPLETE='complete'
    UNCERTAIN='uncertain'

class ClearanceAudit:
    def __init__(self,cp,v,p,independent,now,*,wall_time,operator_confirmed,max_seconds=60):
        require(isinstance(cp,Checkpoint) and cp.phase==NativePhase.HANDOFF and cp.native_active_seen and cp.undocked_event and cp.undocked_time is not None,'exact active native handoff and Undocked required')
        require(operator_confirmed is True and type(max_seconds) in (float,int) and isfinite(max_seconds) and 5<=max_seconds<=120,'explicit supervised bounded clearance required')
        require(cp.last_now<=now and v.cursor==cp.cursor,'stale handoff cursor')
        flags,stamp=_view(cp.baseline,v,now,wall_time,docked=False)
        require(not flags&FlagsLandingGearDown and flags&FlagsFsdMassLocked and self._destination(cp,v),'handoff must still be masslocked with exact destination')
        require(self._proof(p,v,'handoff') and p.station_clear is False,'positive same-frame native handoff proof required')
        require(self._independent(independent,v),'independent forward/outer/native release proof required')
        self.native=cp;self.cursor=cp.cursor;self.started=now;self.deadline=now+max_seconds
        self.last_now=now;self.last_wall=wall_time;self.last_event_time=cp.last_event_time
        self.phase=Phase.SUPERVISED;self.reason='';self.masslock_released_at=None
        self.clear_since=None;self.clear_frame=None;self.danger_pauses=0

    @staticmethod
    def _destination(cp,v):
        d=v.status.get('Destination')
        t=cp.baseline.target.next_system
        return isinstance(d,dict) and type(d.get('Body')) is int and d['Body']==0 and d.get('System')==t.address and d.get('Name')==t.name

    @staticmethod
    def _proof(p,v,mode):
        return isinstance(p,DepartureProof) and p.mode==mode and p.frame_id==v.frame_id and p.captured_at==v.captured_at and p.verified is True and bool(p.source)
    @staticmethod
    def _independent(p,v):
        return isinstance(p,IndependentClearance) and p.frame_id==v.frame_id and p.captured_at==v.captured_at and p.outside_station is True and p.forward_clear is True and p.native_control_released is True and p.verified is True and bool(p.source)

    def checkpoint(self):
        return {'phase':self.phase.value,'reason':self.reason,'native_handoff':self.native.to_dict(),
            'cursor':asdict(self.cursor),'started':self.started,'masslock_released_at':self.masslock_released_at,
            'clear_since':self.clear_since,'danger_pauses':self.danger_pauses,'automatic_resume':False,
            'supervised_clearance_only':True,'autonomous_clearance_verified':False}

    def observe(self,v,batch,independent,now,*,wall_time,clear_proof=None):
        """Evidence only. During post-release transient danger flags wait
        read-only and reset settled samples. Never issues movement or retries.
        A new masslock, dangerous session event, changed focus or deadline is
        terminal uncertainty."""
        if self.phase in (Phase.COMPLETE,Phase.UNCERTAIN):return False
        try:
            require(type(now) in (float,int) and isfinite(now) and self.last_now<=now<self.deadline and isfinite(wall_time) and wall_time>=self.last_wall,'clearance_deadline_or_clock')
            flags,stamp=_view(self.native.baseline,v,now,wall_time,docked=False,allow_danger=True)
            require(not flags&FlagsLandingGearDown and self._independent(independent,v) and self._destination(self.native,v),'clearance_view_or_gear_unverified')
            _contiguous(self.cursor,batch)
            require(not batch.pending_line and not batch.capped and batch.cursor.file==self.cursor.file and v.cursor==batch.cursor,'clearance_journal_discontinuity')
            for r in batch.records:
                require(self.last_event_time<=r.time<=floor(wall_time)+1,'clearance_journal_time_disagreement')
                self.last_event_time=r.time
                require(r.data.get('event') not in CHANGES|{'Interdicted','Interdiction','EscapeInterdiction','NavRoute','NavRouteClear','FSDTarget'} and 'Cost' not in r.data,'unexpected_clearance_event')
            self.cursor=batch.cursor;self.last_now=now;self.last_wall=wall_time
            locked=bool(flags&FlagsFsdMassLocked);danger=bool(flags&FlagsIsInDanger)
            if locked:
                require(self.masslock_released_at is None and not danger,'masslock_reentered_or_danger_during_clearance')
                self.clear_since=self.clear_frame=None;self.phase=Phase.SUPERVISED
                return True
            if self.masslock_released_at is None:self.masslock_released_at=now
            if danger:
                if self.phase!=Phase.PAUSED_DANGER:self.danger_pauses+=1
                self.phase=Phase.PAUSED_DANGER;self.clear_since=self.clear_frame=None
                return True
            self.phase=Phase.WAIT_SETTLED
            if clear_proof is None:
                self.clear_since=self.clear_frame=None
                return True
            require(self._proof(clear_proof,v,'clear') and clear_proof.station_clear is True and clear_proof.settled is True,'exact settled clear proof missing')
            if self.clear_since is None:
                self.clear_since=now;self.clear_frame=v.frame_id;return True
            if v.frame_id!=self.clear_frame and now-self.clear_since>=.5:
                self.phase=Phase.COMPLETE
            return True
        except (Rejected,ValueError,TypeError,AttributeError,KeyError) as exc:
            self.phase=Phase.UNCERTAIN;self.reason=str(exc);return False
