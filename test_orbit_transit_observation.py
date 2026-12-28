import unittest
from datetime import datetime,timezone
from orbit_transit_observation import *
from EDAP_data import FlagsIsInDanger,FlagsOverHeating
S=System('Pegasi Sector ID-G a12-3',58129697753944);T=(S.address,21,"Havilland's Inheritance");BASE=1798414482;ORBIT=689963024;SC=150994960;SCA=2097152;R=5601403.5
class Tests(unittest.TestCase):
 def setUp(self):self.c=TransitClassifier(S,T)
 def obs(self,t,alt=1942760,*,flags=ORBIT,flags2=SCA,hull=100,body='Pegasi Sector ID-G a12-3 2',radius=R,stamp=None,age=0,**changes):
  raw=dict(event='Status',timestamp=datetime.fromtimestamp(BASE+t if stamp is None else BASE+stamp,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),Flags=flags,Flags2=flags2,GuiFocus=0,Destination={'System':T[0],'Body':T[1],'Name':T[2]});
  if flags&FlagsHasLatLong:raw.update(BodyName=body,PlanetRadius=radius,Altitude=alt)
  raw.update(changes);o=Observation(S,raw,t,True,hull,True);return self.c.observe(o,now=t+age,wall_time=BASE+t+age)
 def test_actual_sparse_orbit_replay(self):
  self.assertEqual(self.obs(0,2362454).phase,Phase.MONITOR)
  self.assertEqual(self.obs(17,1873538).phase,Phase.MONITOR) # no fabricated interpolation across 17s gap
  self.assertEqual(self.obs(23,1942760).phase,Phase.MONITOR)
  self.assertEqual(self.obs(25,1993194).phase,Phase.MONITOR)
  self.assertEqual(self.obs(27,2055747).phase,Phase.RECEDING)
  self.assertEqual(self.obs(30,2131847).phase,Phase.RECEDING)
  r=self.obs(32,2223284);self.assertEqual(r.phase,Phase.RECEDING);self.assertGreater(r.trend_m_s,0)
  r=self.obs(41,flags=SC);self.assertEqual(r.phase,Phase.RECEDING_EXIT);self.assertFalse(r.input_authorized);self.assertFalse(r.clearance_verified)
 def test_descending_never_receding(self):
  self.obs(0,2200000);r=self.obs(2,2150000);self.assertEqual(r.phase,Phase.APPROACHING);self.assertLess(r.trend_m_s,0)
  self.assertEqual(self.obs(4,2100000).phase,Phase.APPROACHING)
 def test_turning_point_needs_multiple_distinct_samples(self):
  self.obs(0,2200000);self.obs(2,2100000);self.assertEqual(self.obs(4,2110000).phase,Phase.MONITOR);self.assertEqual(self.obs(6,2150000).phase,Phase.RECEDING)
 def test_near_altitude_review_band_and_glide(self):
  self.assertEqual(self.obs(0,500000).phase,Phase.HAZARD)
  self.assertEqual(self.obs(2,600000,flags2=SCA|Flags2GlideMode).phase,Phase.HAZARD)
 def test_flag_and_hull_hazards(self):
  self.obs(0);self.assertEqual(self.obs(2,hull=99).phase,Phase.HAZARD)
  self.assertEqual(self.obs(4,flags=ORBIT|FlagsIsInDanger,hull=99).phase,Phase.HAZARD)
  self.assertEqual(self.obs(6,flags=ORBIT|FlagsOverHeating,hull=99).phase,Phase.HAZARD)
 def test_duplicate_status_does_not_count(self):
  self.obs(0,1900000);self.assertEqual(self.obs(1,1950000,stamp=0).phase,Phase.MONITOR);self.assertEqual(self.obs(2,2000000).evidence_points,2);self.assertEqual(self.obs(4,2050000).phase,Phase.RECEDING)
  self.assertEqual(self.obs(5,2050000,stamp=4).phase,Phase.MONITOR);self.assertEqual(self.obs(6,flags=SC).phase,Phase.RECEDING_EXIT)
 def test_stale_gap_and_body_change(self):
  self.obs(0,1900000);self.obs(2,1950000);self.assertEqual(self.obs(8,2050000).evidence_points,1)
  self.assertEqual(self.obs(10,2100000,body='another').evidence_points,1)
  self.assertEqual(self.obs(12,2200000,radius=R+1,body='another').evidence_points,1)
 def test_missing_altimeter_not_clearance(self):
  self.assertEqual(self.obs(0,flags=SC).phase,Phase.CLEAR_ALT_MISSING)
  self.obs(2,2200000);self.obs(4,2100000);r=self.obs(6,flags=SC);self.assertNotEqual(r.phase,Phase.RECEDING_EXIT);self.assertFalse(r.clearance_verified)
 def test_unknown_target_or_sca_lost(self):
  self.obs(0);self.assertEqual(self.obs(2,flags2=0).phase,Phase.UNKNOWN)
  self.assertEqual(self.obs(4,Destination={'System':S.address,'Body':22,'Name':'Witt Town'}).phase,Phase.UNKNOWN)
 def test_stale_locally_fresh_status_and_noise(self):
  self.assertEqual(self.obs(10,stamp=0).phase,Phase.UNKNOWN)
  self.obs(12,2000000);self.obs(14,2000100);self.assertEqual(self.obs(16,2000200).phase,Phase.MONITOR)
if __name__=='__main__':unittest.main()
