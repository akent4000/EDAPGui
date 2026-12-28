"""Direct regression for the deployed shared _stable_json reader.

Only synthetic temp files / fake file handles; never opens game Status/NavRoute.
"""
import json,os,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch
import jump_runtime_adapter as module
from trade_snapshot_adapter import Rejected

class FakeFile:
    def __init__(self,result):self.result=result;self.read_sizes=[];self.entered=0;self.exited=0
    def __enter__(self):self.entered+=1;return self
    def __exit__(self,*a):self.exited+=1
    def fileno(self):return 42
    def read(self,n):self.read_sizes.append(n);return self.result

class ProductionReaderRegression(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)/'Status.json'
    def tearDown(self):self.tmp.cleanup()
    def test_same_metadata_short_exact_transient_and_no_retry(self):
        self.p.write_bytes(b'{ }');s=self.p.stat();f=FakeFile(b'{}')
        with patch.object(Path,'open',return_value=f) as op,patch.object(module.os,'fstat',return_value=s) as fs:
            with self.assertRaises(module.TransientSnapshot) as cm:module._stable_json(self.p)
        self.assertEqual(str(cm.exception),'Status.json changed while reading')
        op.assert_called_once_with('rb',buffering=0);self.assertEqual(fs.call_count,2);self.assertEqual(f.read_sizes,[s.st_size+1]);self.assertEqual((f.entered,f.exited),(1,1))
    def test_same_metadata_growth_exact_transient_and_no_retry(self):
        self.p.write_bytes(b'{}');s=self.p.stat();f=FakeFile(b'{ }')
        with patch.object(Path,'open',return_value=f) as op,patch.object(module.os,'fstat',return_value=s) as fs:
            with self.assertRaises(module.TransientSnapshot) as cm:module._stable_json(self.p)
        self.assertEqual(str(cm.exception),'Status.json changed while reading');self.assertEqual(op.call_count,1);self.assertEqual(fs.call_count,2);self.assertEqual(f.read_sizes,[3])
    def test_no_cache_fresh_read_twice(self):
        self.p.write_bytes(b'{"v":1}');first,mtime1=module._stable_json(self.p)
        self.p.write_bytes(b'{"v":2}');second,mtime2=module._stable_json(self.p)
        self.assertEqual((first,second),({'v':1},{'v':2}));self.assertIsNot(first,second)
    def test_exact_max_allowed_and_oversize_blocked(self):
        # Exercise limit boundary cheaply through a test-only constant patch,
        # then verify the real 8MiB limit rejects an actual oversized temp file.
        with patch.object(module,'MAX_SNAPSHOT',8):
            self.p.write_bytes(b'{"v":1} ');self.assertEqual(module._stable_json(self.p)[0],{'v':1})
            self.p.write_bytes(b'{"v":1}  ')
            with self.assertRaises(Rejected) as cm:module._stable_json(self.p)
            self.assertNotIsInstance(cm.exception,module.TransientSnapshot)
        self.p.write_bytes(b' '*(module.MAX_SNAPSHOT+1))
        with self.assertRaises(Rejected) as cm:module._stable_json(self.p)
        self.assertNotIsInstance(cm.exception,module.TransientSnapshot)
    def test_oversize_bounded_read_even_if_short_mock(self):
        self.p.write_bytes(b' '*(module.MAX_SNAPSHOT+100));s=self.p.stat();f=FakeFile(b'{}')
        with patch.object(Path,'open',return_value=f),patch.object(module.os,'fstat',return_value=s):
            with self.assertRaises(Rejected) as cm:module._stable_json(self.p)
        self.assertNotIsInstance(cm.exception,module.TransientSnapshot);self.assertEqual(f.read_sizes,[module.MAX_SNAPSHOT+1])
    def test_bom_and_navroute_other_consumer(self):
        p=Path(self.tmp.name)/'NavRoute.json';payload={'event':'NavRoute','Route':[{'StarSystem':'Test','SystemAddress':123}]};p.write_bytes(b'\xef\xbb\xbf'+json.dumps(payload).encode());self.assertEqual(module._stable_json(p)[0],payload)
    def test_recent_partial_preserves_exact_reason(self):
        self.p.write_bytes(b'{');stamp=time.time()-.1;os.utime(self.p,(stamp,stamp))
        with self.assertRaises(module.TransientSnapshot) as cm:module._stable_json(self.p)
        self.assertEqual(str(cm.exception),'Status.json incomplete during recent write')
if __name__=='__main__':unittest.main()
