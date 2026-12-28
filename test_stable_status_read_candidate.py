import json,os,tempfile,time,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from jump_runtime_adapter import _stable_json,TransientSnapshot
from stable_status_read_candidate import stable_json_sized,MAX_SNAPSHOT,Rejected

class CandidateTests(unittest.TestCase):
 def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)/'Status.json'
 def tearDown(self):self.tmp.cleanup()
 def test_valid_equal(self):
  self.p.write_text(json.dumps({'event':'Status','timestamp':'2026-12-28T01:25:00Z','Flags':150994968,'Flags2':0,'GuiFocus':0,'Destination':{'System':12,'Body':13,'Name':'Test Terminal'}}));self.assertEqual(_stable_json(self.p),stable_json_sized(self.p))
 def test_bom_equal(self):
  self.p.write_bytes(b'\xef\xbb\xbf{"event":"Status"}');self.assertEqual(_stable_json(self.p),stable_json_sized(self.p))
 def test_recent_partial_equal(self):
  self.p.write_bytes(b'{')
  # A scheduler delay or filesystem clock rounding must not turn this
  # intentionally recent snapshot into an old/future one during the test.
  now=self.p.stat().st_mtime+.10
  with patch('time.time',return_value=now):
   for f in (_stable_json,stable_json_sized):
    with self.assertRaises(TransientSnapshot):f(self.p)
 def test_old_invalid_equal(self):
  self.p.write_bytes(b'{');stamp=time.time()-15;os.utime(self.p,(stamp,stamp))
  for f in (_stable_json,stable_json_sized):
   with self.assertRaises(Rejected) as cm:f(self.p)
   self.assertNotIsInstance(cm.exception,TransientSnapshot)
 def test_not_object_equal(self):
  self.p.write_bytes(b'[]')
  for f in (_stable_json,stable_json_sized):
   with self.assertRaises(Rejected):f(self.p)
 def test_missing_equal(self):
  for f in (_stable_json,stable_json_sized):
   with self.assertRaises(Rejected):f(self.p)
 def test_oversize_equal(self):
  self.p.write_bytes(b' '* (MAX_SNAPSHOT+1))
  for f in (_stable_json,stable_json_sized):
   with self.assertRaises(Rejected) as cm:f(self.p)
   self.assertNotIsInstance(cm.exception,TransientSnapshot)
 def test_changed_fstat_rejected(self):
  self.p.write_bytes(b'{}');s=self.p.stat();changed=SimpleNamespace(st_dev=s.st_dev,st_ino=s.st_ino,st_size=s.st_size,st_mtime_ns=s.st_mtime_ns+1,st_mode=s.st_mode)
  with patch('stable_status_read_candidate.os.fstat',side_effect=[s,changed]):
   with self.assertRaises(TransientSnapshot):stable_json_sized(self.p)
 def test_path_replaced_rejected(self):
  self.p.write_bytes(b'{}');s=self.p.stat();changed=SimpleNamespace(st_dev=s.st_dev,st_ino=s.st_ino+1,st_size=s.st_size,st_mtime_ns=s.st_mtime_ns,st_mode=s.st_mode)
  with patch.object(Path,'stat',return_value=changed):
   with self.assertRaises(TransientSnapshot):stable_json_sized(self.p)
 def test_short_read_even_without_metadata_change(self):
  self.p.write_bytes(b'{ }');s=self.p.stat()
  class F:
   def __enter__(self):return self
   def __exit__(self,*a):pass
   def fileno(self):return 12
   def read(self,n):self_n=n;return b'{}'
  with patch.object(Path,'open',return_value=F()),patch('stable_status_read_candidate.os.fstat',return_value=s):
   with self.assertRaises(TransientSnapshot) as cm:stable_json_sized(self.p)
  self.assertEqual(str(cm.exception),'Status.json changed while reading')
 def test_growth_even_if_metadata_same(self):
  self.p.write_bytes(b'{}');s=self.p.stat()
  class F:
   def __enter__(self):return self
   def __exit__(self,*a):pass
   def fileno(self):return 12
   def read(self,n):return b'{ }'
  with patch.object(Path,'open',return_value=F()),patch('stable_status_read_candidate.os.fstat',return_value=s):
   with self.assertRaises(TransientSnapshot):stable_json_sized(self.p)
if __name__=='__main__':unittest.main()
