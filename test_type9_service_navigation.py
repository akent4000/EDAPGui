"""Synthetic-only tests of pure navigation, including actual candidate FullProofs."""
from dataclasses import replace
import unittest

from docking_validation_lab import Station
from game_hud_diagnostic import Window
from trade_snapshot_adapter import Cursor
from station_service_recognition import Text,REFUEL_LABEL,TILES
from type9_full_service_candidate import Type9FullProofCandidate,ACTIONS,FULL_LABELS
from station_service_runtime import frame_digest
from test_type9_full_proof_synthetic import synthetic,FakeOCR
from type9_service_navigation import (DockIdentity,ContextWitness,NeutralProof,
    ServiceNavigationReview,neutral_observation,full_observation,NEUTRAL_LABEL,Observation)

P='a'*64
RUN='b'*32

class Harness:
    def __init__(self):
        self.identity=DockIdentity(Station('Synthetic system','Synthetic station',2),1,'type9',10,P,
            Cursor('Journal.synthetic.01.log',10,1,'c'*64),
            Cursor('Journal.synthetic.01.log',20,2,'d'*64),
            'e'*64,Window(1,2,'Elite - Dangerous (CLIENT)','EliteDangerous64.exe',
                         True,True,False,(0,0,2560,1600)))
        self.visit=ServiceNavigationReview(review_id=RUN,expected_profile=P)
        self.t=10.
        self.n=0
        self.intents=[]
    def witness(self,t=None,**kw):
        base=ContextWitness(self.identity,self.t+.1 if t is None else t,True,True,True,True,True,0)
        return replace(base,**kw)
    def next_id(self):
        self.n+=1;return f'{self.n:032x}'
    def neutral(self):
        d='0'*64
        return neutral_observation(context=self.witness(),capture_id=self.next_id(),
            captured_at=self.t,frame_sha256=d,proof=NeutralProof(Text(NEUTRAL_LABEL,.99),d,True,True))
    def tile(self,action,label=None,paid=False):
        frame=synthetic(action,selected=not paid)
        if paid:
            l,t,r,b=TILES[ACTIONS.index(action)];frame[t:b,l:r]=(0,150,240)
        reviewer=Type9FullProofCandidate(profile=P,calibrated_profile=P)
        rec=reviewer(frame,FakeOCR(label or FULL_LABELS[action],'100%'))
        proof=reviewer.full_detector(frame,action)
        return full_observation(context=self.witness(),capture_id=self.next_id(),
            captured_at=self.t,frame_sha256=frame_digest(frame),recognition=rec,proof=proof)
    def observe(self,o):
        intent=self.visit.observe(o,self.t+.1)
        if intent:self.intents.append(intent)
        return intent
    def claim(self,i,**kw):
        ret=self.visit.consume(i.token,self.witness(self.t+.2,**kw),self.t+.2)
        self.t+=.5
        return ret
    def start(self):
        i=self.observe(self.neutral());assert i is not None
        return i

class NavigationTests(unittest.TestCase):
    def assert_fail(self,h):
        self.assertEqual(h.visit.phase,'failed')
        self.assertIsNone(h.visit.pending)
    def test_up_remembers_all_three_and_finishes_exact_three_noops(self):
        cases=[
            ('refuel',('repair','restock'),('up','right','right')),
            ('repair',('refuel','repair','restock'),('up','left','right','right')),
            ('restock',('repair','refuel'),('up','left','left')),
        ]
        for first,following,directions in cases:
            with self.subTest(first=first):
                h=Harness();i=h.start()
                self.assertIsNone(i.expected_selection)
                self.assertTrue(h.claim(i))
                for action in (first,)+following:
                    i=h.observe(h.tile(action))
                    if i:self.assertTrue(h.claim(i))
                self.assertEqual(h.visit.phase,'complete')
                self.assertEqual(h.visit.results,tuple((a,'full_observed_noop') for a in ACTIONS))
                self.assertEqual(tuple(i.direction for i in h.intents),directions)
                self.assertEqual(len(set(i.token for i in h.intents)),len(h.intents))
                self.assertTrue(all(i.diagnostic_only and not i.authorization for i in h.intents))
                self.assertIsNone(h.visit.pending)
                self.assertFalse(h.visit.consume(h.intents[-1].token,h.witness(),h.t+.3))
    def test_unexpected_adjacent_selection_stops_without_recording_it(self):
        h=Harness();h.claim(h.start())
        i=h.observe(h.tile('refuel'));self.assertEqual(i.expected_selection,'repair')
        h.claim(i);self.assertIsNone(h.observe(h.tile('restock')))
        self.assert_fail(h);self.assertEqual(h.visit.results,(('refuel','full_observed_noop'),))
    def test_duplicate_token_never_consumed_twice(self):
        h=Harness();i=h.start();self.assertTrue(h.claim(i))
        self.assertFalse(h.visit.consume(i.token,h.witness(),h.t+.1))
        self.assert_fail(h)
    def test_wrong_token_fails(self):
        h=Harness();h.start()
        self.assertFalse(h.visit.consume('f'*64,h.witness(h.t+.2),h.t+.2))
        self.assert_fail(h)
    def test_repeated_capture_instance_refused(self):
        h=Harness();initial=h.neutral();i=h.observe(initial);h.claim(i)
        o=replace(h.tile('repair'),capture_id=initial.capture_id)
        self.assertIsNone(h.observe(o));self.assert_fail(h)
    def test_repeated_timestamp_and_pre_claim_frame_refused(self):
        for stamp in (10.,10.1,10.2):
            h=Harness();h.claim(h.start())
            self.assertIsNone(h.observe(replace(h.tile('repair'),captured_at=stamp)))
            self.assert_fail(h)
    def test_same_pixels_after_movement_refused(self):
        h=Harness();h.claim(h.start())
        first=h.tile('refuel');i=h.observe(first);h.claim(i)
        second=h.tile('refuel')
        self.assertEqual(first.frame_sha256,second.frame_sha256)
        self.assertIsNone(h.observe(second));self.assert_fail(h)
    def test_stale_frame_or_claim_refused(self):
        h=Harness();o=h.neutral()
        self.assertIsNone(h.visit.observe(o,11.51));self.assert_fail(h)
        h=Harness();i=h.start()
        self.assertFalse(h.visit.consume(i.token,h.witness(11.6),11.6))
        self.assert_fail(h)
    def test_changed_station_profile_tail_status_window_and_focus(self):
        changes=[
            lambda h: {'identity':replace(h.identity,station=Station('Synthetic system','Other station',2))},
            lambda h: {'identity':replace(h.identity,profile_id='f'*64)},
            lambda h: {'identity':replace(h.identity,tail_cursor=Cursor('Journal.synthetic.02.log',20,2,'d'*64))},
            lambda h: {'identity':replace(h.identity,status_fingerprint='f'*64)},
            lambda h: {'identity':replace(h.identity,window=replace(h.identity.window,hwnd=9))},
            lambda h: {'gui_focus':5},
            lambda h: {'docked':False},
            lambda h: {'journal_unchanged':False},
        ]
        for change in changes:
            h=Harness();i=h.start()
            self.assertFalse(h.claim(i,**change(h)))
            self.assert_fail(h)
    def test_changed_context_after_claim_stops(self):
        h=Harness();h.claim(h.start())
        o=h.tile('restock');o=replace(o,context=replace(o.context,identity=replace(h.identity,ship_id=99)))
        self.assertIsNone(h.observe(o));self.assert_fail(h)
    def test_independent_context_must_be_newer_than_observation(self):
        h=Harness();o=h.neutral();i=h.observe(o)
        self.assertFalse(h.visit.consume(i.token,o.context,h.t+.2));self.assert_fail(h)
    def test_paid_unknown_and_hangar_refused_after_up(self):
        for kind in ('paid','unknown','hangar_or_fourth','auto_launch'):
            h=Harness();h.claim(h.start())
            if kind=='paid':o=h.tile('refuel',REFUEL_LABEL+' 60 KP.',paid=True)
            else:o=replace(h.tile('refuel'),selection=kind,full=None)
            self.assertIsNone(h.observe(o));self.assert_fail(h)
            self.assertEqual(h.visit.results,())
    def test_neutral_requires_exact_positive_proof(self):
        for modify in (lambda p:replace(p,label=Text('Auto launch',.99)),
                       lambda p:replace(p,selected_verified=False),
                       lambda p:replace(p,no_quick_tile_selected=False),
                       lambda p:replace(p,frame_sha256='f'*64)):
            h=Harness();o=h.neutral();o=replace(o,neutral=modify(o.neutral))
            self.assertIsNone(h.observe(o));self.assert_fail(h)
    def test_same_frame_full_proof_digest_and_hull_required(self):
        for change in ({'frame_sha256':'f'*64},{'hull_pct':99},{'selected_verified':False},
                       {'disabled_visual_verified':False}):
            h=Harness();h.claim(h.start());o=h.tile('repair')
            o=replace(o,full=replace(o.full,**change))
            self.assertIsNone(h.observe(o));self.assert_fail(h)
    def test_observation_before_consuming_intent_refused(self):
        h=Harness();h.start();h.t+=.5
        self.assertIsNone(h.observe(h.tile('refuel')));self.assert_fail(h)
    def test_redacted_cli_output_is_not_navigation_evidence(self):
        h=Harness();h.claim(h.start())
        o=full_observation(context=h.witness(),capture_id=h.next_id(),captured_at=h.t,
            frame_sha256='f'*64,recognition={'selected_full_label':True,'authorization':False,'action':'refuel'},
            proof=None)
        self.assertIsNone(h.observe(o));self.assert_fail(h)
    def test_invalid_expected_profile_and_foreign_window(self):
        with self.assertRaises(ValueError):ServiceNavigationReview(review_id=RUN,expected_profile='missing')
        h=Harness();h.identity=replace(h.identity,window=replace(h.identity.window,process='foreign.exe'))
        self.assertIsNone(h.observe(h.neutral()));self.assert_fail(h)

if __name__=='__main__':unittest.main()
