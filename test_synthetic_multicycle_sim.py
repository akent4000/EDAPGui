"""Only virtual state and deterministic synthetic events; no game access."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from synthetic_multicycle_sim import (FAULTS, Simulator, SimulationStopped, simulate,
    resume_from_checkpoint, js, digest, SCHEMA_SIM, MAX_CYCLES)

class SimulationTests(unittest.TestCase):
    def assert_no_authority(self, report):
        self.assertIs(report["synthetic_only"],True)
        self.assertIs(report["authorizes_input"],False)
        self.assertIs(report["automatic_resume"],False)

    def test_three_contiguous_cycles(self):
        r=simulate(3)
        self.assert_no_authority(r)
        self.assertIsNone(r["stopped"])
        self.assertEqual((r["completed_cycles"],r["completed_legs"]),(3,6))
        self.assertEqual((r["credits"],r["cargo"],r["fuel"]),(1174,0,16))
        self.assertEqual((r["confirmed_trades"],r["unique_effects"],r["effect_count"]),(6,6,6))
        self.assertEqual([x["side"] for x in r["current_effects"]],["buy","sell"]*3)
        self.assertEqual([x["cargo"] for x in r["current_effects"]],[2,0]*3)
        self.assertEqual([x["credits"] for x in r["current_effects"]],
                         [794,1058,852,1116,910,1174])
        self.assertEqual(r["simulated_seconds"],503)
        self.assertEqual(sum(r["stage_seconds"].values()),498)
        p=r["last_completed_boundary"]["payload"]
        self.assertEqual(p["state"]["site"],"Synthetic West")
        self.assertEqual(p["next_boundary"]["destination"]["StarSystem"],"Synthetic East")
        self.assertEqual(len(p["ledger"]),30)
        prev=""
        ids=set()
        records={f'{x["file"]}:{x["offset"]}:{x["sequence"]}':x["data"] for x in p["journal"]}
        for row in p["ledger"]:
            self.assertEqual(row["previous"],prev)
            self.assertEqual(row["hash"],digest([prev,row["payload"]]))
            prev=row["hash"]
            for receipt in row["payload"]["receipts"]:
                self.assertIn(receipt,records)
                self.assertNotIn(receipt,ids)
                ids.add(receipt)
        self.assertEqual([r["sequence"] for r in p["journal"]],list(range(1,108)))
        self.assertEqual(len({r["file"] for r in p["journal"]}),1)
        events=[x["data"]["event"] for x in p["journal"]]
        for kind,n in (("LoadGame",1),("Loadout",1),("FSDJump",6),("Docked",6),
                       ("RefuelAll",6),("RepairAll",6),("BuyAmmo",6),("Undocked",6),
                       ("MarketBuy",3),("MarketSell",3)):
            self.assertEqual(events.count(kind),n)

    def test_every_complete_leg_restart_matches_uninterrupted(self):
        expected=simulate(3)
        for n in range(7):
            with self.subTest(n=n):
                prefix=simulate(3,stop_after=n)
                actual=simulate(3,checkpoint_text=js(prefix["last_completed_boundary"]))
                self.assertEqual(actual,expected)
                self.assertEqual(len(actual["current_effects"]),6)

    def test_checkpoint_mutations_rehashed_still_rejected(self):
        good=simulate(3,stop_after=3)["last_completed_boundary"]
        for mutate in (
            lambda p:p["state"].update(credits=9999),
            lambda p:p["state"].update(cargo=0),
            lambda p:p["effects"][0].update(token="forged"),
            lambda p:p["journal"][-1]["data"].update(MarketID=17),
            lambda p:p["ledger"][0]["payload"].update(credits=17),
            lambda p:p["next_boundary"]["destination"].update(SystemAddress=17),
            lambda p:p.update(completed_legs=2),
            lambda p:p.update(automatic_resume=True),
            lambda p:p.update(authorizes_input=True),
        ):
            value=copy.deepcopy(good)
            mutate(value["payload"])
            value["sha256"]=digest(value["payload"])
            with self.assertRaises(SimulationStopped):
                resume_from_checkpoint(js(value))
        value=copy.deepcopy(good);value["sha256"]="a"*64
        with self.assertRaises(SimulationStopped):
            resume_from_checkpoint(js(value))
        with self.assertRaises(SimulationStopped):
            resume_from_checkpoint('{"payload":{},"payload":{},"sha256":"x"}')

    def test_fault_matrix_stops_and_does_not_repeat_effect(self):
        for fault in FAULTS:
            with self.subTest(fault=fault):
                r=simulate(3,fault=fault,fault_leg=3)
                self.assert_no_authority(r)
                self.assertEqual(r["completed_legs"],2)
                self.assertEqual(r["stopped"]["leg"],3)
                self.assertTrue(r["stopped"]["unknown_requires_review"])
                self.assertIsNone(r["last_completed_boundary"])
                expected=2 if fault=="unexpected_service" else 3
                self.assertEqual(r["effect_count"],expected)
                self.assertEqual(r["effect_count"],r["unique_effects"])
                self.assertTrue(all(x["leg"]<=3 for x in r["current_effects"]))

    def test_boundary_drift_blocks_before_new_effect(self):
        for change in (
            lambda s:s.journal.add(s.t,"Music"),
            lambda s:setattr(s,"credits",s.credits+1),
            lambda s:setattr(s,"fuel",s.fuel-1),
            lambda s:s.next_boundary["destination"].update(SystemAddress=7),
        ):
            s=Simulator(2)
            self.assertTrue(s.leg())
            change(s)
            self.assertFalse(s.leg())
            self.assertEqual(len(s.effects),1)
            self.assertIn("boundary",s.stopped["reason"])

    def test_partial_run_cannot_be_exported_as_resume(self):
        s=Simulator(2)
        self.assertFalse(s.leg("missing_trade_receipt"))
        self.assertIsNone(s.report()["last_completed_boundary"])
        with self.assertRaises(SimulationStopped):
            s.leg()
        with self.assertRaises(SimulationStopped):
            resume_from_checkpoint(js(s.snapshot()))

    def test_bounds_and_determinism(self):
        for n in (0,-1,True,MAX_CYCLES+1):
            with self.assertRaises(SimulationStopped):simulate(n)
        self.assertEqual(simulate(2),simulate(2))
        r=simulate(MAX_CYCLES)
        self.assertEqual(r["completed_cycles"],MAX_CYCLES)
        self.assertEqual(r["effect_count"],2*MAX_CYCLES)

    def cli(self,*args,expected=0):
        p=subprocess.run([sys.executable,"-B",str(Path(__file__).with_name("synthetic_multicycle_sim.py")),*args],
                         capture_output=True,text=True,timeout=20)
        self.assertEqual(p.returncode,expected,p.stdout+p.stderr)
        result=json.loads(p.stdout)
        self.assert_no_authority(result)
        result.pop("actual_harness_seconds",None)
        return result

    def test_abrupt_subprocess_exit_after_fsynced_virtual_boundary(self):
        # The worker exits abruptly only AFTER this synthetic checkpoint is
        # written and fsynced. Not a real process or filesystem-power-loss test.
        with tempfile.TemporaryDirectory(prefix="edap-synthetic-only-") as name:
            path=Path(name)/"checkpoint.json"
            code=("import os,sys; from synthetic_multicycle_sim import simulate,write_checkpoint; "
                  "write_checkpoint(sys.argv[1],simulate(3,stop_after=3)); os._exit(79)")
            p=subprocess.run([sys.executable,"-B","-c",code,str(path)],
                cwd=Path(__file__).parent,capture_output=True,text=True,timeout=20)
            self.assertEqual(p.returncode,79,p.stdout+p.stderr)
            before=path.read_bytes()
            r=self.cli("--cycles","3","--resume",str(path))
            self.assertEqual(r,self.cli("--cycles","3"))
            self.assertEqual(path.read_bytes(),before)
            # Interrupted or partial bytes are never interpreted as a boundary.
            partial=Path(name)/"partial.json";partial.write_bytes(before[:len(before)//2])
            self.cli("--cycles","3","--resume",str(partial),expected=2)

    def test_process_exit_restart_and_no_overwrite(self):
        with tempfile.TemporaryDirectory(prefix="edap-synthetic-only-") as name:
            path=Path(name)/"checkpoint.json"
            expected=self.cli("--cycles","3")
            prefix=self.cli("--cycles","3","--stop-after-legs","3","--checkpoint",str(path))
            self.assertEqual(prefix["completed_legs"],3)
            raw=path.read_bytes()
            r=self.cli("--cycles","3","--resume",str(path))
            self.assertEqual(r,expected)
            self.assertEqual(path.read_bytes(),raw)
            self.cli("--cycles","3","--stop-after-legs","3","--checkpoint",str(path),expected=2)
            self.assertEqual(path.read_bytes(),raw)
            bad=Path(name)/"partial.json"
            self.cli("--cycles","3","--fault","wrong_market_receipt","--checkpoint",str(bad),expected=2)
            self.assertFalse(bad.exists())

if __name__=="__main__":
    unittest.main()
