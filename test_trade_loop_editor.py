"""Unit and headless GUI tests for the Visual Scenario Editor (trade_loop_editor.py)."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from trade_loop_config import example_route_dict, load_route_file, parse_route_json
import trade_loop_editor as tle


class TestScenarioEditorHelpers(unittest.TestCase):
    def test_profit_preview_valid_and_invalid(self):
        d = example_route_dict()
        d["limits"]["cycles"] = 4
        p = tle.compute_profit_preview(d, fallback_capacity=1000)
        self.assertTrue(p["valid"])
        self.assertEqual(p["out_margin_per_t"], 1500)
        self.assertEqual(p["ret_margin_per_t"], 700)
        self.assertEqual(p["per_cycle_profit"], 2_200_000)
        self.assertEqual(p["total_profit"], 8_800_000)
        self.assertTrue(p["capacity_is_auto"])

        bad = example_route_dict()
        bad["outbound"]["order"]["max_buy_price"] = 999_999
        p_bad = tle.compute_profit_preview(bad)
        self.assertFalse(p_bad["valid"])

    def test_scan_recent_journal_stations_deduplicates_and_orders_latest_first(self):
        with tempfile.TemporaryDirectory() as td:
            j = Path(td) / "Journal.2026-12-30T100000.01.log"
            lines = [
                json.dumps({"timestamp": "2026-12-30T10:00:00Z", "event": "Docked", "StarSystem": "Alpha", "SystemAddress": 101, "StationName": "Alpha Port", "MarketID": 1001, "StationType": "Orbis"}),
                json.dumps({"timestamp": "2026-12-30T10:15:00Z", "event": "Docked", "StarSystem": "Beta", "SystemAddress": 202, "StationName": "Beta Dock", "MarketID": 2002, "StationType": "Coriolis"}),
                json.dumps({"timestamp": "2026-12-30T10:30:00Z", "event": "Docked", "StarSystem": "Alpha", "SystemAddress": 101, "StationName": "Alpha Port", "MarketID": 1001, "StationType": "Orbis"}),
            ]
            j.write_text("\n".join(lines) + "\n", encoding="utf-8")
            stations = tle.scan_recent_journal_stations(Path(td))
            self.assertEqual(len(stations), 2)
            self.assertEqual(stations[0]["station"], "Alpha Port")
            self.assertEqual(stations[1]["station"], "Beta Dock")

    def test_read_current_market_commodities(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "Market.json").write_text(
                json.dumps({
                    "StationName": "Ford Dock",
                    "StarSystem": "Ba Pin",
                    "MarketID": 3222222222,
                    "Items": [
                        {"Name": "$cobalt_name;", "Name_Localised": "Кобальт", "BuyPrice": 10200, "SellPrice": 9800, "Stock": 5000, "Demand": 0},
                        {"Name": "$gold_name;", "Name_Localised": "Золото", "BuyPrice": 44000, "SellPrice": 42000, "Stock": 200, "Demand": 0},
                    ],
                }),
                encoding="utf-8",
            )
            res = tle.read_current_market_commodities(Path(td))
            self.assertTrue(res["ok"])
            self.assertEqual(res["station"], "Ford Dock")
            self.assertEqual(len(res["items"]), 2)
            self.assertEqual(res["items"][0]["commodity"], "gold")  # sorted by Russian name 'Золото' < 'Кобальт'

    def test_headless_editor_roundtrip_swap_and_save(self):
        import tkinter as tk
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk display unavailable")
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            target = tdir / "custom_route.json"
            try:
                root.withdraw()
                app = tle.ScenarioEditorApp(root, initial_path=target, scenarios_dir=tdir, journal_dir=tdir)
                self.assertTrue(app._update_validation())

                # Edit values via GUI variables and swap A <-> B
                app.v_route_name.set("Тест А-Б")
                app.v_a_sys.set("Sol")
                app.v_a_addr.set("10477373803")
                app.v_a_stn.set("Abraham Lincoln")
                app.v_a_mid.set("3228826880")
                app.v_b_sys.set("Alpha Centauri")
                app.v_b_addr.set("20477373803")
                app.v_b_stn.set("Hutton Orbital")
                app.v_b_mid.set("3228826881")
                app.v_cycles.set("5")

                self.assertTrue(app._update_validation())
                app._swap_stations()
                self.assertEqual(app.v_a_sys.get(), "Alpha Centauri")
                self.assertEqual(app.v_b_sys.get(), "Sol")

                # Save validated file and reload with strict parser
                self.assertTrue(app._write_validated(target))
                loaded = load_route_file(target)
                self.assertEqual(loaded.route_name, "Тест А-Б")
                self.assertEqual(loaded.outbound.origin.system, "Alpha Centauri")
                self.assertEqual(loaded.outbound.destination.system, "Sol")
                self.assertEqual(loaded.return_leg.origin.system, "Sol")
                self.assertEqual(loaded.return_leg.destination.system, "Alpha Centauri")
                self.assertEqual(loaded.limits.cycles, 5)
            finally:
                root.destroy()


if __name__ == "__main__":
    unittest.main()
