"""Synthetic stale-but-stable visual-only evidence; never real windows capture."""
import unittest,tempfile,json,os
from pathlib import Path
from dataclasses import replace
from datetime import datetime,timezone
from windows_semantic_observation import SemanticObservationSession,_SemanticObservationCore
from semantic_context import SemanticVisualMatch,semantic_status
from test_windows_quantity_adapter import FakeHarness,NOW,WIN,STATION,DOCKED,MAIN,BALANCE,row
from trade_dialog_recognition import Text
from trade_snapshot_adapter import state_from_snapshots
from trade_validation_lab import Rejected
HERE=Path(__file__).resolve().parent

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(self.tmp.cleanup)
        self.h=FakeHarness(Path(self.tmp.name))
    def old_status(self,h=None):
        h=h or self.h
        # Older than market age limit, but genuinely post-dock.
        rows=[json.loads(line) for line in h.log.read_text().splitlines()]
        for r in rows[:-1]:
            stamp=datetime.fromisoformat(r['timestamp']).timestamp()-100
            r['timestamp']=datetime.fromtimestamp(stamp,timezone.utc).isoformat()
        h.log.write_text(''.join(json.dumps(r)+'\n' for r in rows),encoding='utf8')
        h.write(h.journal/'Cargo.json',row(NOW-100,'Cargo',Vessel='Ship',Inventory=[],Count=0))
        h.write(h.journal/'Status.json',row(NOW-90,'Status',Flags=DOCKED|MAIN,Flags2=0,GuiFocus=5,Cargo=0,Balance=BALANCE))
        os.utime(h.journal/'Status.json',(NOW-90,NOW-90))
        os.utime(h.journal/'Cargo.json',(NOW-100,NOW-100))
    def args(self,h,**changes):
        a=dict(order=h.order,scope=h.scope,directory=h.journal,graphics=h.root,window_reader=lambda:h.win,
               frame_reader=h.grab,profile_resolver=lambda *_:h.profile,wall=h.wall,mono=h.mono,dpi_initializer=lambda:True)
        a.update(changes);return a
    def run_sample(self,**changes):
        h=self.h;s=SemanticObservationSession(reader=h.ocr,station_reader=h.station)
        r=s.sample(zero_cal=h.cal,max_age=60,**self.args(h,**changes))
        self.assertIs(type(r.result),SemanticVisualMatch)
        self.assertFalse(r.result.trade_proof);self.assertFalse(r.result.full_fresh_state)
        self.assertEqual(r.result.pending_state,'unknown_not_checked')
        return r
    def test_authentic_old_status_display_only(self):
        h=self.h;self.old_status()
        r=self.run_sample()
        self.assertTrue(r.result.visual_match,r.result.reason)
        self.assertEqual(r.result.status_timestamp,NOW-90)
        self.assertGreater(r.result.status_age_seconds,90)
        self.assertEqual(r.result.status_age_state,'older_stable_not_fresh')
        self.assertEqual(r.result.display['quantity'],21)
        self.assertEqual(h.calls,2)
        # Existing strict executable state parser still rejects the same actual payload.
        a=_SemanticObservationCore(**self.args(h));a.prepare(60);e=a._fresh_evidence()
        with self.assertRaises(Rejected):state_from_snapshots(e.status_json,e.cargo_json,e.context,h.wall(),60)
    def test_fresh_age_report_still_no_authority(self):
        r=self.run_sample();self.assertTrue(r.result.visual_match,r.result.reason)
        self.assertEqual(r.result.status_age_state,'within_market_age')
    def test_predock_future_reordered_invalid_status(self):
        h=self.h;self.old_status()
        for stamp in (NOW-136,NOW+1,NOW-101):
            h.write(h.journal/'Status.json',row(stamp,'Status',Flags=DOCKED|MAIN,Flags2=0,GuiFocus=5,Cargo=0,Balance=BALANCE))
            r=self.run_sample();self.assertFalse(r.result.visual_match,r.result.reason)
            self.assertEqual(h.calls,0)
    def test_bad_flags_gui_count_or_balance(self):
        h=self.h;self.old_status()
        for bad in (dict(Flags=0),dict(Flags2=-1),dict(GuiFocus=0),dict(Cargo=1),dict(Balance=-1),dict(event='Other')):
            status=row(NOW-90,'Status',Flags=DOCKED|MAIN,Flags2=0,GuiFocus=5,Cargo=0,Balance=BALANCE)
            status.update(bad);h.write(h.journal/'Status.json',status)
            self.assertFalse(self.run_sample().result.visual_match)
            self.assertEqual(h.calls,0)
    def test_status_payload_change_during_ocr_rejected(self):
        h=self.h;self.old_status()
        def hook():
            if h.ocr_calls==1:
                h.write(h.journal/'Status.json',row(NOW-90,'Status',Flags=DOCKED|MAIN,Flags2=0,GuiFocus=5,Cargo=0,Balance=BALANCE,changed=True))
        h.ocr_hook=hook
        r=self.run_sample();self.assertFalse(r.result.visual_match)
        self.assertIn('snapshot_changed',r.result.reason)
    def test_rewritten_same_status_mtime_rejected(self):
        h=self.h;self.old_status()
        h.ocr_hook=lambda:os.utime(h.journal/'Status.json',(NOW,NOW)) if h.ocr_calls==1 else None
        r=self.run_sample()
        self.assertFalse(r.result.visual_match);self.assertIn('snapshot_changed',r.result.reason)
    def test_market_stale_refused(self):
        h=self.h;h.market_stamp=NOW-61;h.make_journal();h.write(h.journal/'Market.json',h.market_data)
        self.assertFalse(self.run_sample().result.visual_match);self.assertEqual(h.calls,0)
    def test_journal_anchor_change_refused(self):
        h=self.h;self.old_status();h.ocr_hook=lambda:h.append('CrewWage') if h.ocr_calls==1 else None
        self.assertFalse(self.run_sample().result.visual_match)
    def test_same_visible_pixels_required(self):
        h=self.h;self.old_status()
        def mutate(img,stamp,w):
            img=img.copy()
            if h.calls==2:img[500,1000,0]^=1
            return img,stamp,w
        h.capture_hook=mutate
        r=self.run_sample();self.assertFalse(r.result.visual_match)
        self.assertIn('pixels changed',r.result.reason)
    def test_visual_balance_mismatch_refused(self):
        h=self.h;self.old_status()
        status=row(NOW-90,'Status',Flags=DOCKED|MAIN,Flags2=0,GuiFocus=5,Cargo=0,Balance=BALANCE+1)
        h.write(h.journal/'Status.json',status)
        r=self.run_sample();self.assertFalse(r.result.visual_match)
        self.assertIn('balance/cargo mismatch',r.result.reason)
    def test_mtime_predates_stamp_refused(self):
        h=self.h;self.old_status()
        os.utime(h.journal/'Status.json',(NOW-91,NOW-91))
        self.assertFalse(self.run_sample().result.visual_match);self.assertEqual(h.calls,0)
    def test_bounded_subsecond_mtime_offset_reported_no_authority(self):
        h=self.h;self.old_status()
        os.utime(h.journal/'Status.json',(NOW-90-.1902,NOW-90-.1902))
        os.utime(h.journal/'Cargo.json',(NOW-100+.0269,NOW-100+.0269))
        r=self.run_sample()
        self.assertTrue(r.result.visual_match,r.result.reason)
        self.assertAlmostEqual(r.result.status_mtime_minus_event_seconds,-.1902,places=4)
        self.assertAlmostEqual(r.result.cargo_mtime_minus_event_seconds,.0269,places=4)
        self.assertEqual(r.result.status_timestamp,NOW-90)
        self.assertFalse(r.result.full_fresh_state)
    def test_negative_offset_over_tolerance_refused(self):
        h=self.h;self.old_status()
        os.utime(h.journal/'Status.json',(NOW-90-.501,NOW-90-.501))
        self.assertFalse(self.run_sample().result.visual_match);self.assertEqual(h.calls,0)
        os.utime(h.journal/'Status.json',(NOW-90,NOW-90))
        os.utime(h.journal/'Cargo.json',(NOW-100-.501,NOW-100-.501))
        self.assertFalse(self.run_sample().result.visual_match);self.assertEqual(h.calls,0)
    def test_future_exact_fraction_and_mtime_never_tolerated(self):
        h=self.h;self.old_status()
        os.utime(h.journal/'Status.json',(NOW+.01,NOW+.01))
        self.assertFalse(self.run_sample().result.visual_match);self.assertEqual(h.calls,0)
        status=row(NOW,'Status',Flags=DOCKED|MAIN,Flags2=0,GuiFocus=5,Cargo=0,Balance=BALANCE)
        status['timestamp']=datetime.fromtimestamp(NOW+.2,timezone.utc).isoformat()
        h.write(h.journal/'Status.json',status)
        self.assertFalse(self.run_sample().result.visual_match);self.assertEqual(h.calls,0)
    def test_fractional_reordered_cargo_refused_even_same_second(self):
        h=self.h;self.old_status()
        cargo=row(NOW-90,'Cargo',Vessel='Ship',Inventory=[],Count=0)
        cargo['timestamp']=datetime.fromtimestamp(NOW-89.8,timezone.utc).isoformat()
        h.write(h.journal/'Cargo.json',cargo)
        self.assertFalse(self.run_sample().result.visual_match);self.assertEqual(h.calls,0)
    def test_mtime_tolerance_does_not_relax_market_or_postdock(self):
        h=self.h;self.old_status()
        os.utime(h.journal/'Market.json',(h.market_stamp-.1,h.market_stamp-.1))
        self.assertFalse(self.run_sample().result.visual_match);self.assertEqual(h.calls,0)
        os.utime(h.journal/'Market.json',(h.market_stamp,h.market_stamp))
        h.write(h.journal/'Status.json',row(NOW-135,'Status',Flags=DOCKED|MAIN,Flags2=0,GuiFocus=5,Cargo=0,Balance=BALANCE))
        os.utime(h.journal/'Status.json',(NOW-135-.1,NOW-135-.1))
        self.assertFalse(self.run_sample().result.visual_match);self.assertEqual(h.calls,0)
    def test_timestamp_change_inside_tolerance_refused(self):
        h=self.h;self.old_status()
        def hook():
            if h.ocr_calls==1:
                status=row(NOW-90,'Status',Flags=DOCKED|MAIN,Flags2=0,GuiFocus=5,Cargo=0,Balance=BALANCE)
                status['timestamp']=datetime.fromtimestamp(NOW-89.9,timezone.utc).isoformat()
                h.write(h.journal/'Status.json',status)
                os.utime(h.journal/'Status.json',(NOW-90,NOW-90))
        h.ocr_hook=hook
        r=self.run_sample();self.assertFalse(r.result.visual_match)
        self.assertIn('snapshot_changed',r.result.reason)
    def test_fractional_future_market_event_not_hidden_by_integer_parser(self):
        h=self.h
        h.market_stamp=NOW;h.make_journal()
        rows=[json.loads(line) for line in h.log.read_text().splitlines()]
        rows[-1]['timestamp']=datetime.fromtimestamp(NOW+.2,timezone.utc).isoformat()
        h.log.write_text(''.join(json.dumps(r)+'\n' for r in rows),encoding='utf8')
        h.write(h.journal/'Market.json',rows[-1])
        self.assertFalse(self.run_sample().result.visual_match);self.assertEqual(h.calls,0)
    def test_inherited_authority_paths_block(self):
        h=self.h;a=_SemanticObservationCore(**self.args(h))
        for f,args in ((a.run,()),(a.attest,(None,)),(a._pending,())):
            with self.assertRaises(Exception):f(*args)
        self.assertEqual(h.calls,0)

if __name__=='__main__':unittest.main()
