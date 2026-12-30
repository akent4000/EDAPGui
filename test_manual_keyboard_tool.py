import unittest
from unittest.mock import patch
import manual_keyboard_tool as k


class Clock:
    def __init__(self): self.t = 0
    def now(self): return self.t
    def sleep(self, dt): self.t += dt


class KeyboardToolTests(unittest.TestCase):
    def setUp(self):
        self.c = Clock()
        self.events = []
    def send(self, code, extended, release):
        self.events.append((code, extended, release))
        return 1
    def run_pulse(self, key="escape", ctx=lambda: True, send=None):
        return k.pulse(key, 100, context_ok=ctx, send=send or self.send,
                       clock=self.c.now, sleep=self.c.sleep)
    def test_pulse(self):
        receipt = self.run_pulse()
        self.assertEqual(self.events, [(1, False, False), (1, False, True)])
        self.assertFalse(receipt["game_effect_verified"])
        self.assertAlmostEqual(self.c.t, .1)
    def test_extended_arrow(self):
        self.run_pulse("up")
        self.assertEqual(self.events, [(0x48, True, False), (0x48, True, True)])
    def test_invalid_key_or_duration(self):
        for key, ms in (("alt-f4",100),("escape",999),("a",100),("escape",0)):
            with self.assertRaises(k.Refused): k.plan(key,ms)
    def test_no_focus(self):
        with self.assertRaises(k.Refused): self.run_pulse(ctx=lambda:False)
        self.assertEqual(self.events, [])
    def test_focus_loss_releases(self):
        with self.assertRaises(k.Refused): self.run_pulse(ctx=lambda:self.c.t<.04)
        self.assertEqual(self.events, [(1,False,False),(1,False,True)])
    def test_keydown_rejected_no_retry(self):
        def send(code, ext, release):
            self.events.append((code, ext, release))
            return int(release)
        with self.assertRaisesRegex(k.Refused,"rejected key-down"): self.run_pulse(send=send)
        self.assertEqual(len(self.events),2)
    def test_exception_releases(self):
        def send(code, ext, release):
            self.events.append((code, ext, release))
            if not release: raise OSError("test")
            return 1
        with self.assertRaises(OSError): self.run_pulse(send=send)
        self.assertEqual(self.events[-1],(1,False,True))
    def test_keyup_failure_fails_closed(self):
        def send(code, ext, release): return int(not release)
        with self.assertRaisesRegex(k.Refused,"release not confirmed"): self.run_pulse(send=send)
    def test_idle_guard(self):
        status={"game_foreground":True,"running":False,"other_assists":False,"mode":None,"gui_focus":0}
        self.assertTrue(k.validate_idle(status,0,"escape",False))
        for changed in ({"running":True},{"other_assists":True},{"game_foreground":False},{"mode":"jump"},{"gui_focus":1}):
            with self.assertRaises(k.Refused): k.validate_idle({**status,**changed},0,"escape",False)
        with self.assertRaises(k.Refused): k.validate_idle(status,0,"enter",False)
        self.assertTrue(k.validate_idle(status,0,"enter",True))
    def test_default_dry_run_never_calls_live(self):
        with patch.object(k,"live_context",side_effect=AssertionError("live access")):
            self.assertEqual(k.main(["escape"]),0)
    def test_missing_status_refuses(self):
        with self.assertRaises(k.Refused): k.validate_idle(None,0,"escape",False)

if __name__=="__main__": unittest.main()
