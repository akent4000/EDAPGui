import json
from pathlib import Path
import tempfile
import unittest

from telemetry_replay import Recorder, Replay, SCHEMA, SNAPSHOTS
from trade_snapshot_adapter import Cursor, Rejected, read_events
from jump_runtime_adapter import _stable_json, TransientSnapshot

class Clock:
    def __init__(self):self.now=0
    def __call__(self):return self.now

class Synthetic(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        (self.root/'.synthetic-fixture').write_text(SCHEMA, encoding='ascii')
        self.clock=Clock()
        self.log=self.root/'Journal.20000101000000.01.log'
        self.log.touch()
        self.write('Status.json',{'Flags':1,'Flags2':0,'Balance':91827263,
                                  'Fuel':{'FuelMain':16},'Destination':{'SystemAddress':23456789,'Name':'hidden destination'}})
        self.write('NavRoute.json',{'Route':[{'StarSystem':'secret system','SystemAddress':23456789}]})
        self.write('Cargo.json',{'Inventory':[{'Name':'hidden trade item','Count':10}]})
        self.write('Market.json',{'MarketID':98765432,'Items':[{'Name':'hidden trade item','BuyPrice':5}]})
    def write(self,name,data):
        (self.root/name).write_text(json.dumps(data),encoding='utf-8')
    def event(self,event,**kwargs):
        return json.dumps({'timestamp':'2000-01-01T00:00:00Z','event':event,
                           'Commander':'PRIVATE_TEST_COMMANDER','FID':'F1234567',
                           'StarSystem':'secret system','SystemAddress':23456789,
                           'MarketID':98765432,**kwargs}).encode()+b'\n'
    def append(self, raw):
        with self.log.open('ab') as f:f.write(raw)
    def recorder(self,**kwargs):
        return Recorder(self.root,Cursor(self.log.name),fixture_root=self.root,
                        clock_ns=self.clock,**kwargs)
    def test_synthetic_stages_and_privacy(self):
        r=self.recorder()
        for i,event in enumerate(('LoadGame','Undocked','FSDJump','SupercruiseExit','Docked','MarketBuy','MarketSell')):
            self.clock.now=i*500_000_000
            self.append(self.event(event,Type='hidden trade item',Count=10))
            self.assertEqual(r.capture()['outcome'],'ok')
        raw=r.export()
        for private in (b'PRIVATE_TEST_COMMANDER',b'F1234567',b'secret system',b'hidden trade item',
                        b'hidden destination',b'91827263',b'23456789',b'98765432',b'Journal.',b'20000101'):
            self.assertNotIn(private,raw)
        replay=Replay(raw); one=[]; two=[]
        replay.run(one.append);replay.run(two.append)
        self.assertEqual(one,two)
        self.assertEqual(len(one),7)
        self.assertEqual(one[-1]['payload']['events'][0]['sequence'],7)
        p=one[0]['payload']
        self.assertEqual(p['events'][0]['data']['SystemAddress'],p['snapshots']['NavRoute.json']['Route'][0]['SystemAddress'])
        self.assertEqual(p['events'][0]['data']['Type'],p['snapshots']['Cargo.json']['Inventory'][0]['Name'])
    def test_journal_pending_then_resolved_without_duplication(self):
        r=self.recorder();line=self.event('Docked')
        self.append(line[:40]);self.assertEqual(r.capture()['outcome'],'journal_pending')
        self.append(line[40:]);self.assertEqual(r.capture()['payload']['events'][0]['sequence'],1)
        self.assertEqual(r.capture()['payload']['events'],[])
    def test_rotation_complete(self):
        r=self.recorder();self.append(self.event('Undocked'))
        r.capture()
        self.log=self.root/'Journal.20000101000000.02.log'
        self.append(self.event('FSDJump'))
        self.assertEqual(r.capture()['payload']['events'][0]['sequence'],2)
    def test_torn_rotation_rejects(self):
        r=self.recorder();self.append(self.event('Docked')[:-1])
        self.log=self.root/'Journal.20000101000000.02.log'
        self.append(self.event('FSDJump'))
        self.assertEqual(r.capture()['outcome'],'rejected')
        self.assertEqual(r.cursor.sequence,0)
    def test_snapshot_generation_change_does_not_consume(self):
        self.append(self.event('Docked'))
        calls=0
        def changing(path):
            nonlocal calls
            calls+=1
            d,t=_stable_json(path)
            return d,t+(1 if calls==5 else 0)
        r=self.recorder(stable=changing)
        self.assertEqual(r.capture()['outcome'],'generation_changed')
        self.assertEqual(r.cursor.sequence,0)
        self.assertEqual(r.capture()['payload']['events'][0]['sequence'],1)
    def test_snapshot_transient_is_not_evidence(self):
        r=self.recorder(stable=lambda p: (_ for _ in ()).throw(TransientSnapshot(str(p))))
        self.assertEqual(r.capture()['outcome'],'transient_snapshot')
        self.assertNotIn(str(self.root).encode(),r.export())
    def test_tail_change_rejected(self):
        calls=0
        def reader(*args,**kwargs):
            nonlocal calls
            calls+=1
            if calls==2:self.append(self.event('Docked'))
            return read_events(*args,**kwargs)
        r=self.recorder(events=reader)
        self.assertEqual(r.capture()['outcome'],'generation_changed')
        self.assertEqual(r.capture()['payload']['events'][0]['sequence'],1)
    def test_caps_and_clock(self):
        r=self.recorder(max_frames=1);r.capture()
        with self.assertRaises(Rejected):r.capture()
        r=self.recorder(max_bytes=256)
        with self.assertRaises(Rejected):r.capture()
        self.assertEqual(r.cursor.sequence,0)
        self.assertEqual(r.frames,[])
        r=self.recorder(max_duration_ns=1);self.clock.now=2
        with self.assertRaises(Rejected):r.capture()
    def test_cap_does_not_consume(self):
        r=self.recorder()
        self.append(self.event('Docked')*129)
        self.assertEqual(r.capture()['outcome'],'journal_cap')
        self.assertEqual(r.cursor.sequence,0)
    def test_neg_time_and_bad_trace(self):
        r=self.recorder();self.clock.now=-1
        with self.assertRaises(Rejected):r.capture()
        with self.assertRaises(ValueError):Replay(b'{"schema":"edap.synthetic-telemetry.v1","frames":[{"tick_ns":-1,"outcome":"rejected","payload":{}}]}')
    def test_unmarked_path_rejected(self):
        (self.root/'.synthetic-fixture').unlink()
        with self.assertRaises(OSError):self.recorder()

    def test_explicit_synthetic_epoch(self):
        r=self.recorder()
        self.append(self.event('Docked').replace(b'2000-01-01',b'2026-12-28'))
        self.assertEqual(r.capture()['outcome'],'rejected')
        self.assertEqual(r.cursor.sequence,0)
    def test_complete_replay_is_byte_deterministic(self):
        self.append(self.event('Docked'))
        a=self.recorder();b=self.recorder()
        a.capture();b.capture()
        self.assertEqual(a.export(),b.export())
        self.assertEqual(a.frames[0]['payload']['events'][0]['data']['event_offset_s'],0)
    def test_journal_replacement_rejected(self):
        r=self.recorder();self.append(self.event('Docked'));r.capture()
        self.log.write_bytes(self.event('Undocked'))
        self.assertEqual(r.capture()['outcome'],'rejected')
    def test_replay_discontinuity_rejected(self):
        r=self.recorder();self.append(self.event('Docked'));r.capture()
        self.append(self.event('Undocked'));r.capture()
        data=json.loads(r.export())
        data['frames'][1]['payload']['events'][0]['sequence']=4
        with self.assertRaises(ValueError):Replay(json.dumps(data).encode())

if __name__=='__main__':unittest.main()
