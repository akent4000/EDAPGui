"""Synthetic-only reusable tests; contains no local game/profile/row digests."""
import hashlib,unittest
from dataclasses import replace
import cv2,numpy as np
from zero_total_visual import ZeroTotalCalibration,topology,row_digest,read_displayed_zero

PROFILE=hashlib.sha256(b'synthetic-profile').hexdigest();ROI=(10,20,230,80)

def synthetic():
    im=np.zeros((100,240,3),np.uint8);c=(0,140,255)
    cv2.ellipse(im,(80,48),(10,18),0,0,360,c,3)
    cv2.line(im,(110,30),(110,66),c,3);cv2.line(im,(110,48),(129,30),c,3);cv2.line(im,(110,48),(129,66),c,3)
    cv2.line(im,(145,30),(145,66),c,3);cv2.ellipse(im,(153,40),(8,9),0,0,360,c,3)
    cv2.circle(im,(174,64),3,c,-1)
    return im

def calibration(im):
    l,t,r,b=ROI;row=im[t:b,l:r];parts,holes=topology(row)
    assert holes==(1,0,1,0),holes
    return ZeroTotalCalibration(PROFILE,im.shape,ROI,row_digest(row),parts,holes)

class ZeroVisualSyntheticTests(unittest.TestCase):
    def setUp(self):self.im=synthetic();self.cal=calibration(self.im)
    def run_reader(self,img=None,cal=None,**change):
        opts=dict(profile_id=PROFILE,dialog_context_verified=True,field_role='buy_total');opts.update(change)
        result=read_displayed_zero(self.im if img is None else img,self.cal if cal is None else cal,**opts)
        self.assertTrue(result.diagnostic_only);self.assertFalse(result.navigation_permit);self.assertFalse(result.submission_permit);self.assertFalse(result.action_authorized);return result

    def test_exact_complete_zero_visual_only(self):
        r=self.run_reader();self.assertTrue(r.exact_visual_zero);self.assertEqual(r.displayed_total,0)
        # A change in an unrelated outside row never supplies or changes zero evidence.
        a=self.im.copy();a[1,1]=(255,255,255);self.assertTrue(self.run_reader(a).exact_visual_zero)

    def test_explicit_context_and_exact_profile_required(self):
        for change in ({'profile_id':'legacy'},{'dialog_context_verified':False},{'dialog_context_verified':1},{'field_role':'quantity'},{'field_role':'sell_total'}):
            self.assertIsNone(self.run_reader(**change).displayed_total)
        self.assertIsNone(self.run_reader(self.im[:-1]).displayed_total);self.assertIsNone(self.run_reader(self.im.astype(np.float32)).displayed_total)

    def test_invalid_calibration_or_wrong_glyph_topology(self):
        self.assertIsNone(self.run_reader(cal=replace(self.cal,holes=(0,0,1,0))).displayed_total)
        parts=list(self.cal.components);x,y,w,h,a=parts[0];parts[0]=(x,y,w,h,a-1)
        self.assertIsNone(self.run_reader(cal=replace(self.cal,components=tuple(parts))).displayed_total)
        self.assertIsNone(self.run_reader(cal=replace(self.cal,label='0')).displayed_total)

    def test_one_pixel_blanking_occlusion_and_extra_digits_refuse(self):
        for kind in ('one_background_pixel','one_glyph_pixel','blank','occluded','leading_digit','trailing_digit','dim','brightness_washout'):
            a=self.im.copy()
            if kind=='one_background_pixel':a[25,15,0]=1
            elif kind=='one_glyph_pixel':a[30,80,2]^=1
            elif kind=='blank':a[20:80,10:230]=0
            elif kind=='occluded':a[34:44,70:90]=0
            elif kind=='leading_digit':cv2.line(a,(48,30),(48,66),(0,140,255),3)
            elif kind=='trailing_digit':cv2.line(a,(195,30),(195,66),(0,140,255),3)
            elif kind=='dim':a[20:80,10:230]//=2
            else:a[20:80,10:230]=255
            with self.subTest(kind=kind):self.assertIsNone(self.run_reader(a).displayed_total)

if __name__=='__main__':unittest.main()
