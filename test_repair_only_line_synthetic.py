"""Synthetic-only adapter tests. No real frame or private identifiers in this file."""
import unittest
import numpy as np
import type9_full_service_candidate as m
from repair_only_line_adapter import RepairOnlyDiagnostic,_RepairLineOCR
from test_type9_full_proof_synthetic import synthetic,FakeOCR
from nav_fixture_recognition import Text
PROFILE='a'*64
def reviewer(line):return RepairOnlyDiagnostic(profile=PROFILE,calibrated_profile=PROFILE,line=line)

class TestAdapter(unittest.TestCase):
    def test_selected_repair_reads_fixed_shapes_only(self):
        calls=[]
        def line(img):
            calls.append(img.shape);return Text(m.FULL_LABELS['repair'] if len(calls)==1 else '100%',.99)
        r=reviewer(line);im=synthetic('repair')
        self.assertTrue(r(im,FakeOCR())['full_verified']);self.assertEqual(calls,[(112,720,3),(52,80,3)])
        proof=r.full_detector(im,'repair')
        self.assertIsNotNone(proof);self.assertEqual(proof.hull_pct,100)
        self.assertIsNone(r.full_detector(im,'repair'))

    def test_other_branches_never_use_line_reader(self):
        def line(img):self.fail('nonrepair branch called recognizer-only')
        r=reviewer(line)
        for action in ('refuel','restock'):
            self.assertTrue(r(synthetic(action),FakeOCR(m.FULL_LABELS[action]))['full_verified'])
        self.assertFalse(r(synthetic(selected=False),FakeOCR(''))['full_verified'])
        im=synthetic('repair');l,t,x,b=m.existing.TILES[1];im[t:b,l:x]=(0,150,240)
        self.assertFalse(r(im,FakeOCR(''))['full_verified'])

    def test_wrong_label_low_confidence_nonfinite_wrong_hull_fail_without_fallback(self):
        for label,hull in [(Text(m.FULL_LABELS['refuel'],.99),Text('100%',.99)),(Text(m.FULL_LABELS['repair'],.849),Text('100%',.99)),(Text(m.FULL_LABELS['repair'],float('nan')),Text('100%',.99)),(Text(m.FULL_LABELS['repair'],.99),Text('99%',.99)),(Text(m.FULL_LABELS['repair'],.99),Text('100%',.849)),(Text(m.existing.REPAIR_LABEL+' 0 KP.',.99),Text('100%',.99))]:
            reader=iter([label,hull]);r=reviewer(lambda _:next(reader));im=synthetic('repair')
            self.assertFalse(r(im,FakeOCR())['full_verified']);self.assertIsNone(r.full_detector(im,'repair'))
        def bad(_):raise RuntimeError('simulated unavailable reader')
        r=reviewer(bad);self.assertFalse(r(synthetic('repair'),FakeOCR())['full_verified'])

    def test_wrong_crop_rejected(self):
        a=_RepairLineOCR(lambda _:self.fail('invalid crop read'))
        self.assertEqual(a.image_ocr(np.zeros((52,80,4),np.uint8),'test'),(None,[]))

if __name__=='__main__':unittest.main()
