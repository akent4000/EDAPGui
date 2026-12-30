"""Comprehensive offline, fault-injection, and real-archive test suite for the
Universal Two-System Autonomous Trade Loop.

Zero live game input or network access.
"""
from __future__ import annotations

import ast
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import cv2
import numpy as np

import edap_trade_loop
import ship_hud_runtime as shr
from trade_loop_config import ConfigError, example_route_dict, load_route_file, parse_route_json
from trade_loop_engine import TradeLoopEngine, evaluate_preflight
from trade_loop_live_adapter import VirtualTradeLoopPorts
from trade_loop_store import CheckpointStore, PendingAction, StoreError

ROOT = Path(__file__).resolve().parent
PANTHER_DOCK_PNG = (
    ROOT
    / "runs"
    / "ui-perception-benchmark-20261230"
    / "dataset"
    / "stage6-followup"
    / "20261230T114721204469-station_quick_menu.png"
)


class TestRouteConfig(unittest.TestCase):
    def test_example_template_parses_universally(self):
        route = load_route_file(ROOT / "configs" / "trade_loop_route.example.json")
        self.assertEqual(route.ship.ship_type, "auto")
        self.assertIsNone(route.ship.cargo_capacity)
        self.assertEqual(len(route.digest), 64)
        self.assertNotEqual(route.outbound.origin.system, route.outbound.destination.system)

    def test_rejects_same_system_route(self):
        d = example_route_dict()
        d["outbound"]["destination"]["system"] = d["outbound"]["origin"]["system"]
        d["outbound"]["destination"]["system_address"] = d["outbound"]["origin"]["system_address"]
        d["return_leg"]["origin"] = dict(d["outbound"]["destination"])
        with self.assertRaises(ConfigError):
            parse_route_json(json.dumps(d))

    def test_rejects_unclosed_loop(self):
        d = example_route_dict()
        d["return_leg"]["destination"]["station"] = "Wrong Return Station"
        with self.assertRaises(ConfigError):
            parse_route_json(json.dumps(d))

    def test_rejects_negative_margin(self):
        d = example_route_dict()
        d["outbound"]["order"]["max_buy_price"] = 13000
        d["outbound"]["order"]["min_sell_price"] = 12500
        with self.assertRaises(ConfigError):
            parse_route_json(json.dumps(d))

    def test_rejects_duplicate_json_keys(self):
        raw = '{"schema_version": "edap.trade-loop-route.v1", "schema_version": "edap.trade-loop-route.v1"}'
        with self.assertRaises(ConfigError):
            parse_route_json(raw)


class TestCheckpointStore(unittest.TestCase):
    def test_at_most_once_and_uncertain_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(td, route_digest="a" * 64)
            act = PendingAction("tok1", "market_buy", 1, 0, 100.0, {"file": "j.log", "offset": 0, "sequence": 1})
            store.issue_action(act)
            # Duplicate token refused
            with self.assertRaises(StoreError):
                store.issue_action(act)
            # Reloading with open pending action refuses automatic resume
            reloaded = CheckpointStore(td, route_digest="a" * 64)
            with self.assertRaises(StoreError):
                reloaded.ensure_resumable()
            # Wrong route digest refused
            with self.assertRaises(StoreError):
                CheckpointStore(td, route_digest="b" * 64)
            # Explicit operator reconciliation unblocks cleanly
            reloaded.resolve_uncertain(event_ids=("j.log:2:MarketBuy",), next_phase="PLOT_ROUTE", note="verified")
            st = reloaded.ensure_resumable()
            self.assertEqual(st.phase, "PLOT_ROUTE")
            self.assertTrue(reloaded.is_token_consumed("tok1"))
            self.assertTrue(reloaded.is_event_committed("j.log:2:MarketBuy"))


class TestUniversalShipHUD(unittest.TestCase):
    def test_service_tooltip_parser_all_three_services(self):
        self.assertEqual(shr.parse_service_tooltip("refuel", "Дозаправка 224 кр.", 0.95)["cost"], 224)
        self.assertEqual(shr.parse_service_tooltip("refuel", "Дозаправка|10 КР.", 0.88)["cost"], 10)
        self.assertEqual(shr.parse_service_tooltip("refuel", "Дозаправка10 КР.", 0.90)["cost"], 10)
        self.assertTrue(shr.parse_service_tooltip("refuel", "Макс. запас топлива", 0.95)["already_full"])
        self.assertEqual(shr.parse_service_tooltip("repair", "Ремонт 11 022 кр.", 0.95)["cost"], 11022)
        self.assertTrue(shr.parse_service_tooltip("repair", "Полностью отремонтировано", 0.95)["already_full"])
        self.assertEqual(shr.parse_service_tooltip("restock", "Пополнение запасов 25 кр.", 0.95)["cost"], 25)
        self.assertTrue(shr.parse_service_tooltip("restock", "Макс. запас", 0.95)["already_full"])
        self.assertFalse(shr.parse_service_tooltip("restock", "Неизвестный текст", 0.95)["recognized"])

    def test_universal_rpy_resolution(self):
        for ship, expected_min_pitch in (
            ("panthermkii", 10.0),
            ("type9", 10.0),
            ("type8", 10.0),
            ("cutter", 10.0),
            ("unknown_future_ship", 10.0),
        ):
            rpy = shr.resolve_rpy_profile(ship)
            self.assertGreaterEqual(rpy.pitch_50, expected_min_pitch)
            self.assertGreater(rpy.roll_50, 0)
            self.assertGreater(rpy.yaw_50, 0)

    def test_market_modal_universal_any_capacity_and_station(self):
        img = np.zeros((1600, 2560, 3), dtype=np.uint8)
        # Paint orange focus on action button (695..1320, 838..896) in BGR (orange = B=0,G=140,R=255)
        img[838:896, 695:1320] = (0, 140, 255)

        def fake_ocr(crops):
            return [
                shr.TextObs("Station Beta Prime", 0.96),
                shr.TextObs("Купить товар", 0.98),
                shr.TextObs("Кобальт", 0.97),
                shr.TextObs("1 200/1 200", 0.95),
                shr.TextObs("12 000 000 кр.", 0.95),
                shr.TextObs("За единицу: 10 000 кр.", 0.96),
                shr.TextObs("200 000 000 кр.", 0.95),
                shr.TextObs("0/1 200", 0.97),
                shr.TextObs("Купить", 0.98),
            ]

        res = shr.inspect_market_modal(
            img,
            fake_ocr,
            ship_type="panthermkii",
            side="buy",
            expected_station="Station Beta Prime",
            expected_commodity_label="Кобальт",
            expected_unit_price=10_000,
            expected_balance=200_000_000,
            expected_cargo_count=0,
            cargo_capacity=1200,
        )
        self.assertTrue(res["verified"], res)
        self.assertEqual(res["quantity"], 1200)
        self.assertEqual(res["total"], 12_000_000)

        # Arithmetic mismatch must fail closed
        bad = shr.inspect_market_modal(
            img,
            fake_ocr,
            ship_type="panthermkii",
            side="buy",
            expected_station="Station Beta Prime",
            expected_commodity_label="Кобальт",
            expected_unit_price=10_001,
            expected_balance=200_000_000,
            expected_cargo_count=0,
            cargo_capacity=1200,
        )
        self.assertFalse(bad["verified"])

    def test_cockpit_range_accepts_any_station_name(self):
        img = np.zeros((1600, 2560, 3), dtype=np.uint8)
        fake_ocr = lambda crops: [
            shr.TextObs("Station B Orbital", 0.95),
            shr.TextObs("6.42 км", 0.94),
            shr.TextObs("0", 0.96),
        ]
        res = shr.inspect_cockpit_range(img, fake_ocr, "panthermkii", "Station B Orbital")
        self.assertTrue(res["verified"], res)
        self.assertAlmostEqual(res["distance_km"], 6.42, places=2)
        self.assertEqual(res["speed_mps"], 0)

    def test_real_panther_archive_frame_ocr_and_autocalibrate(self):
        if not PANTHER_DOCK_PNG.is_file():
            self.skipTest("archived Panther PNG not present")
        model_dir = Path.home() / ".paddlex/official_models/cyrillic_PP-OCRv5_mobile_rec"
        if not model_dir.is_dir():
            self.skipTest("local PaddleOCR model not present")
        from paddleocr import TextRecognition

        img = cv2.imread(str(PANTHER_DOCK_PNG))
        model = TextRecognition(model_name="cyrillic_PP-OCRv5_mobile_rec", model_dir=str(model_dir), enable_mkldnn=True)
        ocr_batch = lambda crops: [shr.TextObs(str(r["rec_text"]), float(r["rec_score"])) for r in model.predict(crops)]

        q = shr.inspect_quick_menu(img, ocr_batch, "panthermkii", expected_station="Ford Dock")
        self.assertTrue(q["verified"], q)
        self.assertEqual(q["selected_row"], 0)
        cal = shr.calibrate_quick_menu_from_frame(img, ocr_batch, "brand_new_cargo_ship", expected_station="Ford Dock")
        self.assertTrue(cal["ok"], cal)


class TestTradeLoopEngine(unittest.TestCase):
    def _route(self, cycles: int = 3):
        d = example_route_dict()
        d["limits"]["cycles"] = cycles
        return parse_route_json(json.dumps(d))

    def test_three_cycles_two_systems_panther_with_controlled_approach_and_crew_wage(self):
        route = self._route(cycles=3)
        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(td, route_digest=route.digest)
            ports = VirtualTradeLoopPorts(
                route,
                ship_type="panthermkii",
                cargo_capacity=1200,
                hops_per_leg=2,
                initial_distance_km=8.9,
                crew_wage_pct=0.05,
            )
            res = TradeLoopEngine(route, store, ports).run()
            self.assertEqual(res.status, "COMPLETED", res.reason)
            self.assertEqual(res.cycles_completed, 3)
            self.assertEqual(res.legs_completed, 6)
            self.assertEqual(res.trades_committed, 12)
            self.assertEqual(res.jumps_completed, 12)
            self.assertEqual(res.tons_delivered, 6 * 1200)
            self.assertGreater(res.gross_trade_profit, 0)
            self.assertEqual(sum(ports.cargo_items.values()), 0)
            self.assertTrue(ports.docked)
            self.assertEqual(ports.station, route.outbound.origin.station)
            self.assertFalse(ports.halted)

    def test_preloaded_outbound_cargo_skips_rebuy_and_completes_cycle(self):
        route = self._route(cycles=1)
        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(td, route_digest=route.digest)
            ports = VirtualTradeLoopPorts(route, ship_type="panthermkii", cargo_capacity=1200, hops_per_leg=1)
            ports.cargo_items[route.outbound.order.commodity] = 1200
            res = TradeLoopEngine(route, store, ports).run()
            self.assertEqual(res.status, "COMPLETED", res.reason)
            self.assertEqual(res.cycles_completed, 1)
            self.assertEqual(res.trades_committed, 3)  # sell B, buy B, sell A (skipped outbound buy at A)
            self.assertEqual(sum(ports.cargo_items.values()), 0)

    def test_universal_route_runs_on_multiple_ships_without_config_changes(self):
        route = self._route(cycles=1)
        for ship, cap in (("panthermkii", 1200), ("type9", 784), ("type8", 400)):
            with tempfile.TemporaryDirectory() as td:
                store = CheckpointStore(td, route_digest=route.digest)
                ports = VirtualTradeLoopPorts(route, ship_type=ship, cargo_capacity=cap, hops_per_leg=1)
                res = TradeLoopEngine(route, store, ports).run()
                self.assertEqual(res.status, "COMPLETED", f"{ship}: {res.reason}")
                self.assertEqual(res.tons_delivered, 2 * cap)

    def test_fault_scenarios_fail_closed_and_halt(self):
        route = self._route(cycles=2)
        cases = [
            ("overpriced_buy", "BLOCKED"),
            ("low_sell_price", "BLOCKED"),
            ("wrong_market_receipt", "UNCERTAIN_NEEDS_REVIEW"),
            ("crash_mid_buy", "UNCERTAIN_NEEDS_REVIEW"),
            ("planet_occlusion", "BLOCKED"),
            ("approach_stalled", "BLOCKED"),
            ("dock_denied", "BLOCKED"),
            ("interdiction", "BLOCKED"),
            ("overheating", "BLOCKED"),
        ]
        for fault, expected_status in cases:
            with self.subTest(fault=fault):
                with tempfile.TemporaryDirectory() as td:
                    store = CheckpointStore(td, route_digest=route.digest)
                    ports = VirtualTradeLoopPorts(route, fault=fault)
                    res = TradeLoopEngine(route, store, ports).run()
                    self.assertEqual(res.status, expected_status, f"{fault} -> {res}")
                    self.assertTrue(ports.halted, f"{fault} must trigger emergency_halt")
                    if expected_status == "UNCERTAIN_NEEDS_REVIEW":
                        reloaded = CheckpointStore(td, route_digest=route.digest)
                        with self.assertRaises(StoreError):
                            reloaded.ensure_resumable()

    def test_operator_emergency_stop_halts_cleanly(self):
        route = self._route(cycles=2)
        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(td, route_digest=route.digest)
            ports = VirtualTradeLoopPorts(route)
            ports.request_stop("hotkey:end")
            res = TradeLoopEngine(route, store, ports).run()
            self.assertEqual(res.status, "STOPPED")
            self.assertTrue(ports.halted)

    def test_preflight_rejects_missing_adc_or_sca(self):
        route = self._route(cycles=1)
        ports = VirtualTradeLoopPorts(route)
        bad_snap = replace(ports.snapshot(), has_adc=False, has_sca=False)
        report = evaluate_preflight(route, bad_snap)
        self.assertFalse(report["ok"])
        failed_names = {c["check"] for c in report["failed"]}
        self.assertIn("adc_module", failed_names)
        self.assertIn("sca_module", failed_names)


class TestLauncherAndIntegration(unittest.TestCase):
    def test_edapgui_ast_and_launcher_cli(self):
        # Verify EDAPGui.py parses cleanly without syntax errors
        ast.parse((ROOT / "EDAPGui.py").read_text(encoding="utf-8"))
        # CLI validate & simulate on example template
        route_path = str(ROOT / "configs" / "trade_loop_route.example.json")
        v = subprocess.run(
            [sys.executable, "-B", str(ROOT / "edap_trade_loop.py"), "validate", "--route", route_path],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(v.returncode, 0, v.stdout + v.stderr)
        self.assertTrue(json.loads(v.stdout)["ok"])

        s = subprocess.run(
            [sys.executable, "-B", str(ROOT / "edap_trade_loop.py"), "simulate", "--route", route_path, "--cycles", "2", "--ship", "panthermkii"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(s.returncode, 0, s.stdout + s.stderr)
        payload = json.loads(s.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["result"]["cycles_completed"], 2)

    def test_gui_widget_construction_headless(self):
        import tkinter as tk
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk display unavailable")
        try:
            root.withdraw()
            refs = edap_trade_loop.build_gui(root, initial_route=ROOT / "configs" / "trade_loop_route.example.json")
            self.assertIn("route_var", refs)
            self.assertIn("status_var", refs)
        finally:
            root.destroy()

    def test_resume_from_destination_system_space_outbound(self):
        """Starting in Supercruise in System B with outbound cargo skips plot/undock/jumps and completes cycle."""
        d = example_route_dict()
        d["limits"]["cycles"] = 1
        route = parse_route_json(json.dumps(d))
        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(Path(td), route_digest=route.digest)
            ports = VirtualTradeLoopPorts(route, ship_type="panthermkii", cargo_capacity=1232)
            # Simulate ship already arrived in System B Supercruise carrying full outbound cargo
            ports.docked = False
            ports.supercruise = True
            ports.mass_locked = False
            ports.system = route.outbound.destination.system
            ports.system_address = route.outbound.destination.system_address
            ports.station = None
            ports.market_id = None
            ports.cargo_items = {route.outbound.order.commodity: 1232}
            res = TradeLoopEngine(route, store, ports).run()
            self.assertEqual(res.status, "COMPLETED", res.reason)
            self.assertEqual(res.cycles_completed, 1)
            # Outbound jump skipped (already in System B); only return leg jumps executed (2 hops)
            self.assertEqual(res.jumps_completed, 2)
            self.assertEqual(res.trades_committed, 3)  # sell outbound at B, buy return at B, sell return at A
            self.assertEqual(ports.cargo_items, {})

    def test_nav_station_matcher_and_hud_helpers(self):
        self.assertTrue(shr.match_nav_station_name("Port Saint Maur", 0.85, "Port Saint Maur"))
        self.assertTrue(shr.match_nav_station_name("Port Sant Maur", 0.78, "Port Saint Maur"))
        self.assertFalse(shr.match_nav_station_name("Ancalagon's Lair", 0.92, "Port Saint Maur"))
        self.assertFalse(shr.match_nav_station_name("Port Saint Maur", 0.40, "Port Saint Maur"))

        blank = np.zeros((1600, 2560, 3), dtype=np.uint8)
        obs_ok, obs_txt = shr.detect_info_banner_obscured(
            blank,
            lambda crops: [shr.TextObs(">FSD не включен: назначенная цель затемнена", 0.95)] + [shr.TextObs("", 0.0)] * (len(crops) - 1),
        )
        self.assertTrue(obs_ok)
        self.assertIn("затемнена", obs_txt)

        dis_ok, dis_txt = shr.detect_sc_disengage_banner(
            blank,
            lambda crops: [shr.TextObs("Безопасный выход готов", 0.91)] + [shr.TextObs("", 0.0)] * (len(crops) - 1),
        )
        self.assertTrue(dis_ok)
        self.assertIn("Безопасный", dis_txt)

        name, prof = shr.get_ship_hud_profile("panthermkii")
        self.assertEqual(name, "panthermkii")
        self.assertEqual(prof["cockpit_range"].get("speed_angle_deg"), 14.0)
        self.assertAlmostEqual(shr._parse_km_relaxed(shr.TextObs("4,86kM", 0.81)), 4.86, places=2)
        self.assertEqual(shr._parse_speed_relaxed(shr.TextObs("0", 0.80)), 0)


if __name__ == "__main__":
    unittest.main()
