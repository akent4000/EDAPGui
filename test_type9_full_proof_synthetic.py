"""Synthetic-only tests: no local screenshot references or real game input.

This file is suitable for later public review alongside the isolated module.
It does NOT prove current in-game layouts or independent visits.
"""
import unittest
import cv2,numpy as np
import type9_full_service_candidate as m
PROFILE="a"*64  # synthetic identifier, not a real calibration
from station_service_runtime import FullProof,frame_digest
from station_service_recognition import TILES,TOOLTIP,REFUEL_LABEL

class FakeOCR:
    def __init__(self,*texts):self.texts=iter(texts)
    def image_ocr(self,img,name):
        value=next(self.texts);text,score=value if isinstance(value,tuple) else (value,.99)
        return [{'rec_scores':[score]}],[text]

def synthetic(action='refuel',*,selected=True):
    im=np.zeros((1600,2560,3),np.uint8);idx=m.ACTIONS.index(action)
    for l,t,r,b in TILES:im[t:b,l:r]=(45,45,45)
    if selected:
        l,t,r,b=TILES[idx];im[t:b,l:r]=(220,220,220);im[t+11:t+31,l+43:l+56]=(25,25,25)
        l,t,r,b=TOOLTIP;count,spacing,w,h={'refuel':(16,12,6,12),'repair':(20,15,7,12),'restock':(9,12,7,10)}[action]
        start=(360-(count-1)*spacing-w)//2
        for i in range(count):im[t+20:t+20+h,l+start+i*spacing:l+start+i*spacing+w]=(240,240,240)
        if action=='repair':
            l,t,r,b=m.HULL;im[t+9:t+32,l+3:l+35]=(0,150,230)
    return im

def read_candidate(im,action,label=None,score=.99,hull='100%'):
    return m.identify(im,FakeOCR((m.FULL_LABELS[action] if label is None else label,score),hull),profile=PROFILE,calibrated_profile=PROFILE)

class SyntheticFullProofTests(unittest.TestCase):
    def test_exact_synthetic_selected_state_and_same_frame_one_shot(self):
        for action in m.ACTIONS:
            im=synthetic(action);r=m.Type9FullProofCandidate(profile=PROFILE,calibrated_profile=PROFILE);rec=r(im,FakeOCR(m.FULL_LABELS[action],'100%'));proof=r.full_detector(im,action)
            self.assertTrue(rec['full_verified']);self.assertFalse(rec['verified']);self.assertEqual(rec['cost'],0);self.assertIsInstance(proof,FullProof);self.assertEqual(proof.tile,m.ACTIONS.index(action));self.assertEqual(proof.frame_sha256,frame_digest(im));self.assertTrue(proof.disabled_visual_verified and proof.selected_verified);self.assertIsNone(r.full_detector(im,action))

    def test_ambiguous_payable_zero_wrong_label_low_confidence(self):
        im=synthetic()
        for label,score in [(REFUEL_LABEL+' 0 KP.',.99),(REFUEL_LABEL+' 60 KP.',.99),('Max full',.99),(m.FULL_LABELS['repair'],.99),(m.FULL_LABELS['refuel'],.849),('Макс. запастоплива',.99)]:
            r=read_candidate(im,'refuel',label,score);self.assertFalse(r['full_verified'])
        self.assertIsNotNone(read_candidate(im,'refuel',REFUEL_LABEL+' 60 KP.')['quote_candidate'])

    def test_unselected_white_blank_icon_and_hidden_tooltip_refuse(self):
        im=synthetic(selected=False);self.assertFalse(read_candidate(im,'refuel')['full_verified'])
        for kind in ('blank_icon','blank_text','partial_text','competing_white','competing_orange','unsupported_fourth'):
            a=synthetic();l,t,r,b=TILES[0];x,y,u,v=TOOLTIP
            if kind=='blank_icon':a[t:b,l:r]=(220,220,220)
            elif kind=='blank_text':a[y:v,x:u]=0
            elif kind=='partial_text':a[y:v,x:x+180]=0
            elif kind=='competing_white':
                l2,t2,r2,b2=TILES[1];a[t2:b2,l2:r2]=(220,220,220)
            elif kind=='competing_orange':
                l2,t2,r2,b2=TILES[1];a[t2:b2,l2:r2]=(0,150,240)
            else:
                a[t:b,l:r]=(45,45,45);l2,t2,r2,b2=TILES[3];a[t2:b2,l2:r2]=(220,220,220)
            with self.subTest(kind=kind):self.assertFalse(read_candidate(a,'refuel')['full_verified'])

    def test_repair_requires_actual_visible_and_exact_hull_ocr(self):
        for hull in ('99%','100','101%',''):
            self.assertFalse(read_candidate(synthetic('repair'),'repair',hull=hull)['full_verified'])
        a=synthetic('repair');l,t,r,b=m.HULL;a[t:b,l:r]=0;self.assertFalse(read_candidate(a,'repair')['full_verified'])

    def test_payable_detector_preserved_and_profile_gate(self):
        im=synthetic(selected=False);l,t,r,b=TILES[0];im[t:b,l:r]=(0,150,240);r=m.identify(im,FakeOCR(REFUEL_LABEL+' 60 KP.'),profile=PROFILE,calibrated_profile=PROFILE);self.assertTrue(r['verified']);self.assertEqual(r['cost'],60);self.assertFalse(r['full_verified'])
        self.assertFalse(m.identify(im,FakeOCR(''),profile='legacy',calibrated_profile=PROFILE)['full_verified']);self.assertFalse(m.identify(im[:-1],FakeOCR(''),profile=PROFILE,calibrated_profile=PROFILE)['full_verified'])
        with self.assertRaises(ValueError):m.Type9FullProofCandidate(profile='type6',calibrated_profile=PROFILE)
        with self.assertRaises(ValueError):m.Type9FullProofCandidate(profile=PROFILE,calibrated_profile='b'*64)
        self.assertFalse(m.identify(im,FakeOCR(''),profile='',calibrated_profile='')['full_verified'])

    def test_changed_frame_or_wrong_action_consumes_proof(self):
        im=synthetic();r=m.Type9FullProofCandidate(profile=PROFILE,calibrated_profile=PROFILE)
        for wrong in ('action','frame'):
            r(im,FakeOCR(m.FULL_LABELS['refuel']));a=im.copy();a[0,0,0]^=1
            self.assertIsNone(r.full_detector(a if wrong=='frame' else im,'repair' if wrong=='action' else 'refuel'));self.assertIsNone(r.full_detector(im,'refuel'))

    def test_existing_runtime_consumes_three_synthetic_full_proofs_without_any_input(self):
        from station_service_runtime import ServiceRuntime,DOCKED,MAIN
        from station_service_validation import Phase
        from docking_validation_lab import Station
        from trade_snapshot_adapter import Cursor,Record,Batch
        from game_hud_diagnostic import Window
        station=Station('Synthetic system','Synthetic station',2);dock=dict(event='Docked',StarSystem=station.system,SystemAddress=1,StationName=station.name,MarketID=2,Taxi=False,Multicrew=False,StationServices=['refuel','repair','rearm'])
        cursor=Cursor('synthetic-journal',10,1,'synthetic-anchor');record=Record(cursor.file,0,1,dock);w=Window(1,2,'Elite - Dangerous (CLIENT)','EliteDangerous64.exe',True,True,False,(0,0,2560,1600))
        status=dict(Flags=DOCKED|MAIN,Flags2=0,GuiFocus=0,Balance=1000,Destination=dict(System=1,Name=station.name,Body=3));holder=[synthetic()];clock=lambda:10.;reviewer=m.Type9FullProofCandidate(profile=PROFILE,calibrated_profile=PROFILE);checkpoints=[]
        runtime=ServiceRuntime(station,1,record,cursor,1000,capture=lambda:(holder[0],clock(),w),foreground_reader=lambda:w,status_reader=lambda:dict(status),journal_reader=lambda c:Batch((),c),recognizer=reviewer,full_detector=reviewer.full_detector,clock=clock,budget=100)
        for action in m.ACTIONS:
            holder[0]=synthetic(action);label=m.FULL_LABELS[action]
            # preview + exact fresh recapture; repair each reads tooltip and hull.
            runtime.ocr=FakeOCR(label,'100%',label,'100%') if action=='repair' else FakeOCR(label,label)
            preview=runtime.preview();self.assertTrue(preview.already_full);self.assertEqual(preview.cost,0)
            result=runtime.execute_one(preview,approved=True,send_select=lambda:self.fail('full proof must never send Select'),persist_checkpoint=checkpoints.append)
            self.assertFalse(result['sent']);self.assertTrue(result['already_full'])
        self.assertEqual(runtime.gate.phase,Phase.COMPLETE);self.assertEqual(runtime.gate.balance,1000);self.assertEqual(runtime.gate.total,0);self.assertEqual(len(checkpoints),3)

if __name__=='__main__':unittest.main()
