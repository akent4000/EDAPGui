"""Pure lease planner for HUD alignment in the Elite Dangerous video game.
No capture, wall clock, threads, or key input. Independent adapter must enforce
leases and release on cancellation, invalid observations, or context loss.
"""
from math import isfinite, log, hypot
from statistics import median
from alignment_lab_candidate import Marker, Pulse, Decision

class SmoothAlignmentLab:
    MAX_LEASE=.35
    MAX_FRAME_AGE=.25
    MAX_FRAME_TO_EXPIRY=.50
    ENTER=3.0
    EXIT=2.2
    NEAR=12.0
    SETTLE_TIME=.24   # wait after command expiry before a new near-center pulse
    SETTLE_SPEED=2.0
    STABLE_SPEED=1.5

    def __init__(self,max_bad_frames=12,enter=3.0,exit=2.2,calibration=None,prior_rates=None):
        if not (0.25 <= exit < enter <= 5):raise ValueError('bad tolerance')
        self.ENTER=float(enter);self.EXIT=float(exit)
        self.max_bad_frames=max(3,min(20,int(max_bad_frames)))
        self.bad=self.stable=self.steps=0
        self.done=False
        self.progress={}
        self.active={}
        self.samples={}
        self.behind_axis=None
        self.last_observed=None
        self.coast_until={}
        self.pending={}
        self.rate={'pitch':40.,'yaw':40.}
        self.tau={'pitch':.18,'yaw':.18}
        self.rate_count={'pitch':0,'yaw':0}
        self.tau_count={'pitch':0,'yaw':0}
        self.live_count={'pitch':0,'yaw':0}
        self.rate_history={'pitch':[],'yaw':[]}
        self.run_start={};self.lease_end={};self.release_at={};self.last_speed={};self.last_direction={}
        if isinstance(prior_rates,dict):
            for axis in ('pitch','yaw'):
                value=prior_rates.get(axis)
                if type(value) in (int,float) and isfinite(value) and .8<=value<=80:self.rate[axis]=float(value)
        self._load_calibration(calibration)

    def _load_calibration(self,value):
        """Strict schema, bounded values; malformed data yields safe defaults."""
        if not isinstance(value,dict) or value.get('schema_version')!=1:return
        axes=value.get('axes')
        if not isinstance(axes,dict):return
        for a in ('pitch','yaw'):
            record=axes.get(a)
            if not isinstance(record,dict):continue
            r,ta=record.get('rate'),record.get('tau')
            rn,tn=record.get('rate_samples'),record.get('tau_samples')
            if type(r) in (int,float) and isfinite(r) and .8<=r<=80 and type(rn) is int and rn>=2:
                self.rate[a]=float(r);self.rate_count[a]=min(rn,10000)
            if type(ta) in (int,float) and isfinite(ta) and .04<=ta<=.65 and type(tn) is int and tn>=2:
                self.tau[a]=float(ta);self.tau_count[a]=min(tn,10000)

    def export_calibration(self):
        return {'schema_version':1,'axes':{a:{'rate':round(self.rate[a],5),'tau':round(self.tau[a],5),'rate_samples':self.rate_count[a],'tau_samples':self.tau_count[a]} for a in ('pitch','yaw')}}

    def _learn_rate(self,axis,measured,*,pulse=False):
        if not isfinite(measured) or not .4<=measured<=100:return
        measured=max(.8,min(80.,measured))
        hist=self.rate_history[axis];hist.append(measured);del hist[:-5]
        if len(hist)<2 and measured<=self.rate[axis]*1.3:return
        estimate=float(median(hist))
        # Clean and repeated observations can reduce an over-conservative gain;
        # observed high motion raises gain immediately to guard overshoot.
        alpha=.65 if estimate>self.rate[axis] else (.65 if pulse else .45)
        self.rate[axis]=max(.8,min(80.,(1-alpha)*self.rate[axis]+alpha*estimate))
        self.rate_count[axis]=min(10000,self.rate_count[axis]+1)
        self.live_count[axis]+=1

    def _control_rate(self,axis):
        r=self.rate[axis]
        if self.live_count[axis]<2:
            return max(r,8.) # persisted small gain must be verified this session
        return max(.8,r)

    def _settle_delay(self,axis):
        return max(.10,min(.45,self.tau[axis]*1.3))

    def _drop(self,axis,now):
        end=min(now,self.lease_end.get(axis,now))
        self.release_at[axis]=end
        self.last_direction[axis]=self.active.get(axis,self.last_direction.get(axis))
        self.run_start.pop(axis,None)
        self.lease_end.pop(axis,None)
        self.coast_until[axis]=max(self.coast_until.get(axis,0),end+self._settle_delay(axis))
        pending=self.pending.get(axis)
        if pending and end+0.02<pending[3]:self.pending.pop(axis,None)


    @staticmethod
    def valid(m,min_confidence=.55):
        return m is not None and not m.occluded and isfinite(m.confidence) and m.confidence>=min_confidence and all(isfinite(x) and abs(x)<=180 for x in (m.pitch,m.yaw))

    def _release(self,status,source='',now=None):
        if now is not None:
            for axis in self.active:self._drop(axis,now)
        self.active={}
        if status=='abort':self.done=True
        return Decision(status,source=source)

    def _invalid(self,reason,now=None):
        self.stable=0
        self.bad+=1
        return self._release('abort' if self.bad>=self.max_bad_frames else 'hold',reason,now)

    def hold_for_target(self,now):
        """Release motion while a fresh same-frame target ROI is required."""
        if self.done:return self._release('stopped')
        self.steps+=1;self.stable=0
        if not isfinite(now) or self.steps>400:return self._release('abort','context_changed',now)
        return self._release('hold','target_roi_required',now)
    def _motion(self,key,err,t):
        """Keep observing residual motion after release; reject stale velocity."""
        prior=self.samples.get(key)
        raw=None
        if prior is not None:
            dt=t-prior[0]
            if .025<=dt<=.55:
                raw=max(-100,min(100,(err-prior[1])/dt))
        axis=key[0]
        before=self.last_speed.get(key)
        if not key[2] and raw is not None and before is not None and prior is not None:
            prev_t,prev_v,prev_start=before
            # Both velocity intervals are entirely after a confirmed release.
            release=self.release_at.get(axis)
            if release is not None and prior[0]>=release and prev_start>=release and raw*prev_v>0 and abs(prev_v)>2 and .5<abs(raw)<abs(prev_v)*.95:
                ratio=abs(raw/prev_v)
                if .08<ratio<.95:
                    estimate=-(t-prev_t)/log(ratio)
                    if .04<=estimate<=.65:
                        self.tau[axis]=.75*self.tau[axis]+.25*estimate
                        self.tau_count[axis]=min(10000,self.tau_count[axis]+1)
        if raw is not None:self.last_speed[key]=(t,raw,prior[0])
        self.samples[key]=(t,err)
        return raw

    def step(self,nav,target=None,*,age=0.0,observed_at=None,confirmed_context=True,require_target=True):
        if self.done:return self._release('stopped')
        self.steps+=1
        if not confirmed_context or self.steps>400:
            return self._release('abort','context_changed' if not confirmed_context else 'step_limit')
        if not isfinite(age) or age<0 or age>self.MAX_FRAME_AGE or (observed_at is not None and not isfinite(observed_at)):
            return self._invalid('stale_compass_frame',self.last_observed)
        t=observed_at if observed_at is not None else ((self.last_observed or 0)+.15)
        if self.last_observed is not None and t<=self.last_observed:
            return self._invalid('non_monotonic_frame',self.last_observed+age)
        self.last_observed=t; now=t+age
        pair=self.valid(nav,.50) and not nav.behind and self.valid(target,.80) and not target.behind and max(abs(nav.pitch-target.pitch),abs(nav.yaw-target.yaw))<=5
        if not self.valid(nav) and not pair:return self._invalid('missing_or_weak_compass',now)
        chosen,source=nav,'compass'
        disagreement=float('inf')
        if not nav.behind and self.valid(target) and not target.behind:
            disagreement=max(abs(nav.pitch-target.pitch),abs(nav.yaw-target.yaw))
            if disagreement<=15: chosen,source=target,'target'
            elif max(abs(nav.pitch),abs(nav.yaw))<=12:return self._invalid('compass_target_disagreement',now)

        self.bad=0
        velocity={a:self._motion((a,source,nav.behind),getattr(chosen,a),t) for a in ('pitch','yaw')}
        old_active=self.active
        near_complete=not nav.behind and max(abs(chosen.pitch),abs(chosen.yaw))<=self.ENTER
        if near_complete:
            if require_target and (source!='target' or max(abs(nav.pitch),abs(nav.yaw))>6 or disagreement>4):
                return self._invalid('unconfirmed_forward_target',now)
            # Never count a passing-through center as stable. Velocity remains
            # measured during all release frames. Near pulses must expire/coast.
            if not old_active and all(t>=self.coast_until.get(a,0) and velocity[a] is not None and abs(velocity[a])<=self.STABLE_SPEED for a in ('pitch','yaw')):
                self.stable+=1
                if self.stable>=3:
                    self.done=True
                    return self._release('aligned',source,now)
            else:self.stable=0
            return self._release('settle',source,now)
        self.stable=0
        axes=('pitch','yaw')
        if nav.behind:
            strongest=max(axes,key=lambda a:abs(getattr(chosen,a)))
            if self.behind_axis not in axes or abs(getattr(chosen,strongest))-abs(getattr(chosen,self.behind_axis))>15:self.behind_axis=strongest
            axes=(self.behind_axis,)
        else:self.behind_axis=None

        leases=[]
        for axis in axes:
            err=getattr(chosen,axis);key=axis,source,nav.behind
            speed=velocity[axis]
            sign=1 if err>0 else -1
            was_active=old_active.get(axis)
            continuous=self.run_start.get(axis)
            if not nav.behind and speed is not None and was_active==sign and continuous is not None and t-continuous>=max(.25,self.tau[axis]*1.5) and self.last_speed[key][2]>=continuous and t<=self.lease_end.get(axis,0)+.015 and speed*sign<0:
                self._learn_rate(axis,abs(speed))
            control_rate=self._control_rate(axis)
            near_limit=max(self.ENTER*2.7,min(self.NEAR,control_rate*(min(age,.20)+self.tau[axis]*1.25)+self.ENTER*1.8))
            near=not nav.behind and abs(err)<=near_limit
            settle_speed=max(.85,min(self.SETTLE_SPEED,control_rate*.3))
            # A large correction can run continuously; never renew an impulse
            # inside the fine zone. Require samples taken after release and coast.
            # A valid far observation may immediately resume the same direction
            # after a confidence dropout; no reverse while residual motion remains.
            resume_far=not near and self.last_direction.get(axis)==sign and (speed is None or speed*sign<=0)
            if (t<self.coast_until.get(axis,0) and not resume_far) or (near and axis in self.coast_until and (speed is None or abs(speed)>settle_speed)):
                continue
            if axis in self.coast_until:self.coast_until.pop(axis,None)
            pending=self.pending.pop(axis,None)
            if pending is not None and pending[0]==key:
                _,previous,duration,_=pending
                displacement=(previous-err)*(1 if previous>0 else -1)
                if displacement>.10:
                    self._learn_rate(axis,displacement/duration,pulse=True)
                    control_rate=self._control_rate(axis)
            if was_active is not None and was_active!=sign:
                self.progress.pop(key,None)
                self.coast_until[axis]=now+self._settle_delay(axis)
                continue
            if abs(err)<=(self.EXIT if was_active==sign else self.ENTER):
                self.progress.pop(key,None)
                if was_active is not None:self.coast_until[axis]=now+self._settle_delay(axis)
                continue
            if not nav.behind and speed is not None and was_active==sign and abs(speed)>self.rate[axis]*1.25:
                self._learn_rate(axis,abs(speed))
                control_rate=self._control_rate(axis)
            projected=abs(err)
            if speed is not None and speed*sign<0 and not nav.behind:
                # Extrapolate capture delay + visible residual coast. Stop far
                # steering before it crosses into the fine correction zone.
                projected=max(0.,abs(err)+speed*sign*(min(age,.20)+self.tau[axis]))
            if not nav.behind and ((was_active is not None and near) or (not near and projected<=near_limit*.5)):
                self.coast_until[axis]=now+self._settle_delay(axis)
                continue
            if near and speed is not None and abs(speed)>settle_speed:
                self.coast_until[axis]=now+.10
                continue
            previous=self.progress.get(key)
            threshold=.10 if near else .25
            # Behind the ship, radial compass components can grow even while
            # the real total angular error shrinks. Track that total instead.
            metric=hypot(chosen.pitch,chosen.yaw) if nav.behind else abs(err)
            if previous is None or previous[0]!=sign or previous[1]-metric>=threshold:
                best,stalls,held=metric,0,0.
            else:
                best,stalls,held=previous[1],previous[2]+1,previous[3]
                if nav.behind and was_active==sign:
                    # Count only time requested by the prior still-valid lease.
                    # Never count a hold without an active lease, or a gap
                    # after lease expiration. This is planned, not OS-confirmed, time.
                    held+=max(0.,min(now,self.lease_end.get(axis,now))-
                              max(previous[4],self.run_start.get(axis,now)))
            self.progress[key]=(sign,best,stalls,held,now)
            if (nav.behind and stalls>=3 and held>=1.8-1e-9) or (not nav.behind and stalls>=12):
                return self._release('abort','no_progress',now)
            if nav.behind:
                duration=self.MAX_LEASE
            elif near:
                # Conservative, non-renewed pulse. Its complete displacement is
                # learned from settled observations, not in-flight noisy motion.
                cap=min(self.MAX_LEASE,max(.10,5.5/max(.8,control_rate)))
                duration=max(.04,min(cap,(abs(err)-self.EXIT*.45)/max(.8,control_rate*1.18)+.014*(stalls//2)))
            else:
                duration=max(.04,min(self.MAX_LEASE,(projected-near_limit*.40)/max(.8,control_rate*1.10)))
            duration=min(duration,self.MAX_FRAME_TO_EXPIRY-age)
            if near:
                self.coast_until[axis]=now+duration+self._settle_delay(axis)
                self.pending[axis]=(key,err,duration,now+duration)
            leases.append(Pulse(axis,sign,duration))
        new_active={l.axis:l.sign for l in leases}
        # A dropped far lease (including axis/source transitions) initiates coast.
        for axis in old_active:
            if axis not in new_active:self._drop(axis,now)
        for p in leases:
            if old_active.get(p.axis)!=p.sign or now>self.lease_end.get(p.axis,-1)+.015:self.run_start[p.axis]=now
            self.release_at.pop(p.axis,None)
            self.lease_end[p.axis]=now+p.duration
        self.active=new_active
        return Decision('pulse' if leases else 'settle',tuple(leases),source)
