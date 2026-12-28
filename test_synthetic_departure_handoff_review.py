"""Explicit synthetic lineage fixture and read-only handoff reviewer tests."""
from dataclasses import replace,asdict
from copy import deepcopy
import unittest

import test_route_departure_contract as fixture
from departure_task_runtime import claim,observe,DepartureProof,Phase,Checkpoint
from trade_snapshot_adapter import Batch,Record
from route_task_orchestrator import Resources
from EDAP_data import FlagsInMainShip as MAIN,FlagsDocked as DOCK,FlagsLandingGearDown as GEAR,FlagsFsdMassLocked as MASS
from synthetic_departure_handoff_review import (SCHEMA,PreparedSample,ClaimedSample,ObservedSample,
    SyntheticLineage,SyntheticCurrent,review_synthetic)

class Artificial:
    """Only public fixture-generated records; no actual journal or game access."""
    def __init__(self):
        h=fixture.DepartureContractTests()
        route,tx,wall=h.committed()
        ev=list(h.evidence(route,tx,wall))
        # The existing synthetic departure fixture filled service receipt slots
        # with Music. Supply richer explicitly artificial event values from the
        # published deterministic route fixture's synthetic stage definitions;
        # never reconstruct missing actual live evidence.
        details={
            22:dict(event='RefuelAll',timestamp='2026-12-27T19:43:36Z',Cost=224,Amount=4.463666),
            23:dict(event='RepairAll',timestamp='2026-12-27T19:44:03Z',Cost=11022),
            24:dict(event='BuyAmmo',timestamp='2026-12-27T19:44:27Z',Cost=25),
            25:dict(event='Market',timestamp=fixture.stamp(wall),MarketID=fixture.f.MARKET,
                    StationName=fixture.f.NAME,StarSystem=fixture.f.C.name),
        }
        rows=[]
        for r in ev[0].records:
            if r.sequence==2:r=replace(r,data=dict(r.data,FuelCapacity={'Main':64}))
            if r.sequence in details:r=replace(r,data=details[r.sequence])
            rows.append(r)
        ev[0]=replace(ev[0],records=tuple(rows))
        hand=route.prepare_departure(*ev,477,wall_time=wall+3)
        assert hand is not None,route.reason
        self.route=route;self.task=route.task;self.snapshot=route.checkpoint();self.handoff=hand
        self.wall=wall+3;v,p=ev[4],ev[5]
        prepared=PreparedSample(v,p,477,self.wall,hand.checkpoint)
        v=self.view(hand.checkpoint,v,477.1,MAIN|DOCK|GEAR|MASS,'synthetic-claim')
        p=replace(p,frame_id=v.frame_id,captured_at=v.captured_at)
        cp=claim(hand.checkpoint,v,p,477.1,wall_time=self.wall+.1)
        issued=ClaimedSample(v,p,477.1,self.wall+.1,cp)
        observations=[]
        def sample(t,flags,frame,mode,events=()):
            nonlocal cp,v
            b=Batch(events,replace(cp.cursor,sequence=cp.cursor.sequence+len(events),
                                  offset=cp.cursor.offset+100*len(events)))
            v=self.view(cp,v,t,flags,frame,b.cursor)
            proof=DepartureProof(frame,t,mode,True,'synthetic proof',mode=='clear',mode=='clear')
            cp=observe(cp,v,b,proof,t,wall_time=self.wall+t-477)
            observations.append(ObservedSample(v,b,proof,t,self.wall+t-477,cp))
        sample(478,MAIN|DOCK|GEAR|MASS,'synthetic-active','active')
        undock=Record(cp.cursor.file,cp.cursor.offset,cp.cursor.sequence+1,
                     dict(event='Undocked',timestamp=fixture.stamp(self.wall+2),
                          StationName=cp.baseline.target.station,MarketID=cp.baseline.target.market_id,
                          Taxi=False,Multicrew=False))
        sample(479,MAIN|GEAR|MASS,'synthetic-undocked','active',(undock,))
        sample(480,MAIN,'synthetic-clear-1','clear')
        sample(480.7,MAIN,'synthetic-clear-2','clear')
        assert cp.phase==Phase.COMPLETE,cp.reason
        self.lineage=SyntheticLineage(SCHEMA,ev[0],prepared,issued,tuple(observations))
        cur_view=self.view(cp,v,481,MAIN,'synthetic-current')
        full=Batch(ev[0].records+(undock,),cp.cursor)
        r=Resources(481,cur_view.status['Balance'],cur_view.status['Fuel']['FuelMain'],cur_view.ship_id)
        self.current=SyntheticCurrent(cur_view,full,ev[3],r,481,self.wall+4)
    def view(self,cp,v,t,flags,frame,cursor=None):
        return replace(v,captured_at=t,frame_id=frame,cursor=cursor or cp.cursor,
                       status=dict(v.status,Flags=flags,GuiFocus=0,timestamp=fixture.stamp(self.wall+t-477)))
    def check(self,**changes):
        kwargs=dict(route_snapshot=self.snapshot,task=self.task,handoff=self.handoff,
                    lineage=self.lineage,current=self.current)
        kwargs.update(changes)
        return review_synthetic(**kwargs)

class Tests(unittest.TestCase):
    def assert_no_authority(self,r):
        self.assertTrue(r.synthetic_only)
        self.assertFalse(r.durable_lineage_verified or r.live_context_verified or r.dispatch_available
                         or r.automatic_resume or r.authorization)
        self.assertNotIn('token',asdict(r))
    def assert_bad_lineage(self,r):
        self.assertFalse(r.synthetic_completion_verified)
        self.assertFalse(r.synthetic_current_context_verified)
        self.assert_no_authority(r)
    def assert_bad_current(self,r):
        self.assertTrue(r.synthetic_completion_verified,r)
        self.assertFalse(r.synthetic_current_context_verified)
        self.assert_no_authority(r)
    def test_exact_published_synthetic_handoff_read_only(self):
        f=Artificial();before=deepcopy((f.snapshot,f.handoff,f.lineage,f.current))
        r=f.check()
        self.assertTrue(r.synthetic_completion_verified,r)
        self.assertTrue(r.synthetic_current_context_verified,r)
        self.assertEqual(r.next_pending_index,4);self.assert_no_authority(r)
        self.assertEqual((f.snapshot,f.handoff,f.lineage,f.current),before)
        self.assertEqual(f.route.checkpoint(),f.snapshot)
        self.assertEqual(f.check(),r) # read-only repeated check; no new action or token
    def test_missing_current_and_lineage_are_distinct(self):
        f=Artificial();self.assert_bad_current(f.check(current=None))
        self.assert_bad_lineage(f.check(lineage=None))
        self.assert_bad_lineage(f.check(lineage=replace(f.lineage,schema='unknown')))
    def test_missing_service_receipt_cannot_be_inferred(self):
        f=Artificial();session=f.lineage.session
        rows=tuple(replace(x,data=dict(event='Music',timestamp=x.data['timestamp'])) if x.sequence==22 else x for x in session.records)
        self.assert_bad_lineage(f.check(lineage=replace(f.lineage,session=replace(session,records=rows))))
    def test_tampered_route_snapshot_or_prior_trade(self):
        f=Artificial()
        for change in (
            lambda s:s.update(phase='jump_ready'),
            lambda s:s.update(index=5),
            lambda s:s.update(task_digest='different'),
            lambda s:s['trade_commits'][-1]['task'].update(actual_quantity=2),
            lambda s:s['trade_commits'][-1]['task'].update(event_id='wrong'),
            lambda s:s['station']['servicing']['results']['repair'].update(cost=9999),
            lambda s:s.update(pending_jump={}),
        ):
            s=deepcopy(f.snapshot);change(s)
            self.assert_bad_lineage(f.check(route_snapshot=s))
    def test_tampered_prepared_handoff_and_matching_snapshot_still_fails_pure_check(self):
        f=Artificial();cp=replace(f.handoff.checkpoint,token='tampered')
        h=replace(f.handoff,checkpoint=cp);s=deepcopy(f.snapshot);s['departure_handoff']=asdict(h)
        lineage=replace(f.lineage,prepared=replace(f.lineage.prepared,checkpoint=cp))
        self.assert_bad_lineage(f.check(route_snapshot=s,handoff=h,lineage=lineage))
    def test_tampered_issued_checkpoint_token_revision_cursor_and_ship(self):
        f=Artificial();i=f.lineage.issued
        for cp in (replace(i.checkpoint,token='tampered'),replace(i.checkpoint,revision=3),
                   replace(i.checkpoint,cursor=replace(i.checkpoint.cursor,sequence=99)),
                   replace(i.checkpoint,baseline=replace(i.checkpoint.baseline,ship_id=123))):
            self.assert_bad_lineage(f.check(lineage=replace(f.lineage,issued=replace(i,checkpoint=cp))))
    def test_tampered_observation_checkpoint_and_uncertainty(self):
        f=Artificial();lst=list(f.lineage.observations);orig=lst[-1]
        for cp in (replace(orig.checkpoint,undocked_event='forged'),
                   replace(orig.checkpoint,phase=Phase.UNCERTAIN),
                   replace(orig.checkpoint,revision=100)):
            lst[-1]=replace(orig,checkpoint=cp)
            self.assert_bad_lineage(f.check(lineage=replace(f.lineage,observations=tuple(lst))))
    def test_duplicate_or_wrong_undocked_event_rejected(self):
        f=Artificial();lst=list(f.lineage.observations);orig=lst[1];r=orig.batch.records[0]
        for batch in (replace(orig.batch,records=(r,r)),
                      replace(orig.batch,records=(replace(r,data=dict(r.data,MarketID=987)),))):
            lst[1]=replace(orig,batch=batch)
            self.assert_bad_lineage(f.check(lineage=replace(f.lineage,observations=tuple(lst))))
    def test_expired_or_repeated_observation(self):
        f=Artificial();lst=list(f.lineage.observations)
        self.assert_bad_lineage(f.check(lineage=replace(f.lineage,observations=tuple(lst+[lst[-1]]))))
        last=lst[-1]
        lst[-1]=replace(last,now=f.handoff.checkpoint.deadline+1)
        self.assert_bad_lineage(f.check(lineage=replace(f.lineage,observations=tuple(lst))))
    def test_changed_ship_target_cursor_current_status(self):
        f=Artificial();c=f.current;v=c.view
        for changed in (
            replace(v,ship_id=999),
            replace(v,cursor=replace(v.cursor,sequence=v.cursor.sequence+1)),
            replace(v,status=dict(v.status,Destination=dict(Body=0,System=0,Name='wrong'))),
            replace(v,status=dict(v.status,Flags=MAIN|MASS)),
            replace(v,status=dict(v.status,Balance=v.status['Balance']+1)),
            replace(v,foreground_hwnd=999),
            replace(v,status=dict(v.status,timestamp=fixture.stamp(c.wall-100))),
        ):
            self.assert_bad_current(f.check(current=replace(c,view=changed)))
    def test_current_repeated_frame_stale_view_expired_route_or_extra_journal(self):
        f=Artificial();c=f.current;last=f.lineage.observations[-1].view
        self.assert_bad_current(f.check(current=replace(c,view=last)))
        self.assert_bad_current(f.check(current=replace(c,now=c.now+1)))
        self.assert_bad_current(f.check(current=replace(c,now=f.task.max_seconds+1)))
        r=c.session.records[-1]
        self.assert_bad_current(f.check(current=replace(c,session=replace(c.session,records=c.session.records+(r,)))))
    def test_wrong_current_route_and_resources(self):
        f=Artificial();c=f.current
        self.assert_bad_current(f.check(current=replace(c,raw_route=dict(c.raw_route,Route=[]))))
        self.assert_bad_current(f.check(current=replace(c,resources=replace(c.resources,fuel=1))))
    def test_prefix_event_target_tamper(self):
        f=Artificial();sess=f.lineage.session
        rows=tuple(replace(r,data=dict(r.data,Name='wrong')) if r.data.get('event')=='FSDTarget' else r for r in sess.records)
        self.assert_bad_lineage(f.check(lineage=replace(f.lineage,session=replace(sess,records=rows))))

    def test_tampered_task_constraints_and_cross_window_rejected(self):
        f=Artificial()
        self.assert_bad_lineage(f.check(task=replace(f.task,max_seconds=86400)))
        i=f.lineage.issued
        self.assert_bad_lineage(f.check(lineage=replace(f.lineage,issued=replace(i,view=replace(i.view,game_hwnd=999,foreground_hwnd=999)))))
        c=f.current;v=replace(c.view,game_hwnd=999,foreground_hwnd=999)
        self.assert_bad_current(f.check(current=replace(c,view=v)))
    def test_bound_and_no_fake_already_full_receipt(self):
        f=Artificial()
        self.assert_bad_lineage(f.check(lineage=replace(f.lineage,observations=f.lineage.observations*17)))
        s=deepcopy(f.snapshot)
        s['station']['servicing']['results']['repair'].update(already_full=True,cost=0,actual_debit=0)
        self.assert_bad_lineage(f.check(route_snapshot=s))
    def test_malformed_current_does_not_invalidate_historical_synthetic_lineage(self):
        f=Artificial()
        self.assert_bad_current(f.check(current={'asserted_verified':True}))

if __name__=='__main__':unittest.main()
