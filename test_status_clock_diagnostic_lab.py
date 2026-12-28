import unittest,math
from status_clock_diagnostic_lab import *
ACTUAL='02:32:18.644 INFO Local station alignment stopped: local station Status time ahead: event-wall=+1.622s, mtime-wall=-0.036s; after release: transient local station Status time ahead: event-wall=+1.356s, mtime-wall=-0.302s; no automatic retry'
class ClockTests(unittest.TestCase):
 def test_actual_log(self):
  a,b=parse_clock_samples(ACTUAL);p=examine_pair(a,b)
  self.assertEqual(p.first.kind,'event_timestamp_ahead_recent_file');self.assertEqual(p.second.kind,'event_timestamp_ahead_recent_file');self.assertEqual(p.first.existing_gate_disposition,'transient_blocked')
  self.assertAlmostEqual(p.first.event_minus_mtime,1.658);self.assertAlmostEqual(p.second.event_minus_mtime,1.658);self.assertAlmostEqual(p.elapsed_by_event_delta,.266);self.assertAlmostEqual(p.elapsed_by_mtime_delta,.266)
  self.assertTrue(p.compatible_with_same_snapshot);self.assertFalse(p.fresh_snapshot_proven);self.assertFalse(p.authorizes_input);self.assertFalse(p.automatic_retry)
 def test_same_sample_never_entitles_restart(self):
  p=examine_pair(ClockSample(1.622,-.036),ClockSample(.8,-.858));self.assertTrue(p.compatible_with_same_snapshot);self.assertEqual(p.second.existing_gate_disposition,'other_checks_required');self.assertFalse(p.automatic_retry)
 def test_boundaries_not_relaxed(self):
  for x,expected in [(1.0,'other_checks_required'),(1.0001,'transient_blocked'),(2.5,'transient_blocked'),(2.5001,'blocked')]:
   d=diagnostic(ClockSample(x,0));self.assertEqual(d.existing_gate_disposition,expected);self.assertFalse(d.authorizes_input)
 def test_future_file_distinct(self):self.assertEqual(diagnostic(ClockSample(.9,1.3)).kind,'future_file_timestamp_or_wall_clock_discontinuity')
 def test_old_file_uncertain(self):self.assertEqual(diagnostic(ClockSample(1.8,-18)).kind,'future_event_timestamp_file_age_uncertain')
 def test_new_delta_not_necessarily_new_snapshot(self):
  p=examine_pair(ClockSample(1.8,-.1),ClockSample(1.2,-.08));self.assertFalse(p.compatible_with_same_snapshot);self.assertFalse(p.fresh_snapshot_proven)
 def test_nonfinite_or_unknown(self):
  for sample in (None,ClockSample(float('nan'),0),ClockSample(1,float('inf'))):self.assertEqual(diagnostic(sample).existing_gate_disposition,'blocked_unknown')
 def test_offline_parse_only_exact(self):self.assertEqual(parse_clock_samples('future event 1.6'),())
if __name__=='__main__':unittest.main()
