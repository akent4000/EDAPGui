import unittest
from datetime import datetime,timezone
from dataclasses import replace
from local_fsd_charge_observation import *
from EDAP_data import FlagsOverHeating,FlagsIsInDanger
S=System('Pegasi Sector ID-G a12-3',58129697753944);T=(S.address,22,'Witt Town');NORMAL=150994944;CHARGE=151126016;BASE=1798415932
TEXT='FSD \u043c\u0435\u0448\u0430\u0435\u0442 \u0444\u0430\u043a\u0442\u043e\u0440 25: \u043f\u0440\u043e\u0431\u0438\u0432\u043d\u0430\u044f \u043c\u0430\u0441\u0441\u0430'
class Tests(unittest.TestCase):
 def setUp(self):self.c=ChargeObserver(S,T)
 def hud(self,t,heat=48,progress=.2,**changes):
  h=Hud(t,format(t+10000,'064x'),'type9_2560x1600_ru',True,.99,charge_widget_verified=True,progress=progress,heat_pct=heat,heat_verified=True);return replace(h,**changes)
 def see(self,t,flags=CHARGE,flags2=0,h=None,**changes):
  raw=dict(event='Status',timestamp=datetime.fromtimestamp(BASE+t,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),Flags=flags,Flags2=flags2,GuiFocus=0,Destination={'System':T[0],'Body':T[1],'Name':T[2]});raw.update(changes)
  return self.c.observe(Observation(S,raw,t,True,h),now=t,wall_time=BASE+t)
 def test_actual_inhibition_report_shape(self):
  # Synthetic positive-recognizer object from exact observed text (no saved frame).
  r=self.see(0,flags=NORMAL);self.assertEqual(r.phase,Phase.NORMAL_SPACE);self.assertFalse(r.inhibition_clear_verified)
  self.assertEqual(self.see(1).phase,Phase.WAIT_EVIDENCE)
  r=self.see(11,h=self.hud(11,heat=56,progress=.05,warning_text=TEXT,mass_inhibition_factor=25));self.assertEqual(r.phase,Phase.INHIBITED);self.assertEqual(r.mass_factor,25);self.assertEqual(r.heat_pct,56);self.assertFalse(r.masslock);self.assertFalse(r.input_authorized)
  r=self.see(23,flags=NORMAL);self.assertEqual(r.phase,Phase.CHARGE_ENDED);self.assertFalse(r.automatic_retry)
 def test_masslock_clear_never_means_inhibition_clear(self):
  r=self.see(0,NORMAL);self.assertFalse(r.masslock);self.assertFalse(r.inhibition_clear_verified);self.assertTrue(r.review_required)
  r=self.see(1);self.assertEqual(r.phase,Phase.WAIT_EVIDENCE);self.assertFalse(r.inhibition_clear_verified)
 def test_independent_progress_observed_not_clear(self):
  self.assertEqual(self.see(0,h=self.hud(0,progress=.25)).phase,Phase.WAIT_EVIDENCE)
  r=self.see(2,h=self.hud(2,progress=.85));self.assertEqual(r.phase,Phase.PROGRESS);self.assertFalse(r.inhibition_clear_verified);self.assertFalse(r.input_authorized)
 def test_incomplete_or_uncalibrated_warning_not_positive(self):
  for i,changes in enumerate([{'warning_text':'FSD 25','mass_inhibition_factor':25},{'warning_text':TEXT,'mass_inhibition_factor':24},{'warning_text':TEXT,'mass_inhibition_factor':25,'calibrated':False},{'warning_text':TEXT,'mass_inhibition_factor':25,'confidence':.89}]):
   r=self.see(i,h=self.hud(i,**changes));self.assertEqual(r.phase,Phase.WAIT_EVIDENCE)
 def test_heat_and_time_review(self):
  self.see(0,h=self.hud(0,heat=49));self.assertEqual(self.see(10,h=self.hud(10,heat=56)).phase,Phase.HEAT_REVIEW);self.assertEqual(self.see(12).phase,Phase.TIME_REVIEW)
 def test_masslock_and_unsafe_flags(self):
  self.assertEqual(self.see(0,flags=NORMAL|FlagsFsdMassLocked).phase,Phase.STATION_MASSLOCK)
  self.assertEqual(self.see(1,flags=CHARGE|FlagsOverHeating).phase,Phase.HAZARD)
  self.assertEqual(self.see(2,flags=CHARGE,flags2=Flags2FsdHyperdriveCharging).phase,Phase.HAZARD)
 def test_same_frame_or_missing_heat_not_progress(self):
  h=self.hud(0);self.see(0,h=h)
  self.assertEqual(self.see(1,h=replace(h,captured_at=1,progress=.5)).phase,Phase.WAIT_EVIDENCE)
  self.assertEqual(self.see(2,h=self.hud(2,progress=.8,heat_verified=False)).phase,Phase.WAIT_EVIDENCE)
 def test_progress_not_unlatched_after_hazard(self):
  self.see(0,h=self.hud(0,warning_text=TEXT,mass_inhibition_factor=25));self.see(1,h=self.hud(1,progress=.5));self.assertEqual(self.see(2,h=self.hud(2,progress=.9)).phase,Phase.WAIT_EVIDENCE)
 def test_exact_sc_flag_not_arrival_receipt(self):
  self.see(0);r=self.see(1,flags=NORMAL|FlagsSupercruise);self.assertEqual(r.phase,Phase.SC_OBSERVED);self.assertFalse(r.input_authorized);self.assertFalse(r.automatic_retry)
 def test_ended_charge_no_new_attempt(self):
  self.see(0);self.see(1,flags=NORMAL);self.assertEqual(self.see(2).phase,Phase.UNKNOWN)
if __name__=='__main__':unittest.main()
