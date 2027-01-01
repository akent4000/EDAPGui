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
from trade_loop_engine import (
    LiveSnapshot,
    LoopHalt,
    MIN_SAFE_PLANETARY_SC_ALTITUDE_M,
    TradeLoopEngine,
    evaluate_preflight,
)
from trade_loop_live_adapter import (
    LiveTradeLoopPorts,
    VirtualTradeLoopPorts,
    check_planetary_escape_eligibility,
    check_supercruise_safety,
    read_live_game_snapshot,
)
from trade_loop_store import CheckpointStore, PendingAction, StoreError
import trade_loop_live_adapter as tla
from EDAP_data import (
    Flags2GlideMode,
    FlagsCargoScoopDeployed,
    FlagsDocked,
    FlagsFsdCharging,
    FlagsFsdMassLocked,
    FlagsHasLatLong,
    FlagsInMainShip,
    FlagsLanded,
    FlagsLandingGearDown,
    FlagsSupercruise,
)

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
            with tempfile.TemporaryDirectory() as td:
                prefs = Path(td) / "ui_prefs.json"
                refs = edap_trade_loop.build_gui(
                    root,
                    initial_route=ROOT / "configs" / "trade_loop_route.example.json",
                    prefs_path=prefs,
                )
                self.assertIn("route_var", refs)
                self.assertIn("status_var", refs)
                self.assertIn("record_video_var", refs)
                self.assertIn("restart_btn", refs)
                self.assertFalse(bool(refs["record_video_var"].get()))
                refs["record_video_var"].set(True)
                refs["save_record_video_pref"]()
                self.assertTrue(prefs.is_file())
                # Fresh window restores saved record_video=True state
                root2 = tk.Toplevel(root)
                root2.withdraw()
                try:
                    refs2 = edap_trade_loop.build_gui(
                        root2,
                        initial_route=ROOT / "configs" / "trade_loop_route.example.json",
                        prefs_path=prefs,
                    )
                    self.assertTrue(bool(refs2["record_video_var"].get()))
                finally:
                    root2.destroy()
        finally:
            root.destroy()

    def test_game_session_recorder_writes_playable_mp4_offline(self):
        import time
        from trade_loop_recorder import GameSessionRecorder

        frames_out = [np.full((400, 640, 3), 24, dtype=np.uint8) for _ in range(4)]
        idx = [0]

        def _fake_grab():
            if idx[0] < len(frames_out):
                f = frames_out[idx[0]]
                idx[0] += 1
                return f
            return frames_out[-1]

        with tempfile.TemporaryDirectory() as td:
            out_mp4 = Path(td) / "session.mp4"
            rec = GameSessionRecorder(out_mp4, fps=10.0, max_width=640, frame_source=_fake_grab)
            rec.set_note("Выход с орбиты планеты -> SC")
            rec.start()
            deadline = time.monotonic() + 2.0
            while idx[0] < 3 and time.monotonic() < deadline:
                time.sleep(0.05)
            info = rec.stop()
            self.assertIsNone(info["error"], info)
            self.assertGreaterEqual(info["frames"], 2)
            self.assertGreater(info["size_bytes"], 500)
            self.assertIsNotNone(info["path"])
            self.assertTrue(Path(info["path"]).is_file())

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

        # Regression for live-20261231-195627: OCR.is_text_in_image must match multi-word
        # headings even when OCR splits words into separate list tokens.
        from OCR import OCR as _EDAP_OCR
        fake_ocr_obj = object.__new__(_EDAP_OCR)
        fake_ocr_obj.image_simple_ocr = lambda _img, _name='': ['Потребительский', 'рынок', 'Jerry Garcia - ', 'Bob', 'Weir']
        found_mkt, _ = fake_ocr_obj.is_text_in_image('Потребительский рынок', np.zeros((10, 10, 3), dtype=np.uint8))
        self.assertTrue(found_mkt)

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
        self.assertEqual(prof["cockpit_range"].get("speed_alt_angle_deg"), 14.0)
        self.assertAlmostEqual(shr._parse_km_relaxed(shr.TextObs("4,86kM", 0.81)), 4.86, places=2)
        self.assertEqual(shr._parse_speed_relaxed(shr.TextObs("0", 0.80)), 0)


class _RecordingKeys:
    """Offline mock keyboard sink recording every key command in order."""

    def __init__(self, on_send=None):
        self.keys = {"Supercruise": {"key": 181, "mods": []}}
        self.sent: list[tuple[str, dict]] = []
        self.released = 0
        self._on_send = on_send

    def send(self, key_name: str, **kwargs):
        self.sent.append((key_name, dict(kwargs)))
        if self._on_send is not None:
            self._on_send(key_name, kwargs)

    def release_all_keys(self):
        self.released += 1


class _MockAutopilot:
    def __init__(self, keys: _RecordingKeys, *, nav_fn=None, target_fn=None):
        self.keys = keys
        self.scrReg = object()
        self.speed_demand = None
        self._nav_fn = nav_fn or (lambda *a, **k: {"x": 0.0, "y": -0.2, "z": 0.98, "pit": -10.0, "yaw": 0.0})
        self._target_fn = target_fn or (lambda *a, **k: None)

    def get_nav_offset(self, *args, **kwargs):
        return self._nav_fn(*args, **kwargs)

    def get_target_offset(self, *args, **kwargs):
        return self._target_fn(*args, **kwargs)

    def is_sun_dead_ahead(self, *args, **kwargs):
        return False


class TestSupercruiseFailClosedGuards(unittest.TestCase):
    """Regression tests for live-20261231-171713: normal-space vs Supercruise and
    hazardous/undefined planetary altitude must fail closed with ZERO motion commands.
    """

    MOTION_KEYS = {
        "PitchUpButton",
        "PitchDownButton",
        "YawLeftButton",
        "YawRightButton",
        "RollLeftButton",
        "RollRightButton",
        "SetSpeed50",
        "SetSpeed75",
        "SetSpeed100",
        "Supercruise",
        "HyperSuperCombination",
        "UseBoostJuice",
    }

    # Exact archived telemetry payload from live-20261231-171713 after 14:17:30Z planetary drop
    ARCHIVED_DROP_STATUS = {
        "timestamp": "2026-12-31T14:24:23Z",
        "event": "Status",
        "Flags": FlagsInMainShip | FlagsHasLatLong,  # 18874368 (FlagsSupercruise == 0)
        "Flags2": 0,
        "Pips": [4, 8, 0],
        "FireGroup": 0,
        "GuiFocus": 0,
        "Fuel": {"FuelMain": 124.190620, "FuelReservoir": 0.684930},
        "Cargo": 1232.0,
        "LegalState": "Allied",
        "Latitude": -47.338306,
        "Longitude": 115.363373,
        "Heading": 307,
        "Altitude": 23186,
        "BodyName": "Tascheter Sector MS-T a3-2 1",
        "PlanetRadius": 5285217.5,
        "Balance": 240187327,
        "Destination": {
            "System": 40550396742424,
            "Body": 21,
            "Name": "Jerry Garcia - Bob Weir",
        },
    }

    def _make_route_and_dest(self):
        d = example_route_dict()
        d["outbound"]["origin"]["system"] = "Tascheter Sector MS-T a3-2"
        d["outbound"]["origin"]["system_address"] = 40550396742424
        d["outbound"]["origin"]["station"] = "Jerry Garcia - Bob Weir"
        d["outbound"]["origin"]["market_id"] = 4264193539
        d["return_leg"]["destination"] = dict(d["outbound"]["origin"])
        d["outbound"]["order"]["commodity"] = "uranium"
        d["return_leg"]["order"]["commodity"] = "bauxite"
        route = parse_route_json(json.dumps(d))
        return route, route.return_leg.destination

    def _write_offline_session(self, jdir: Path, status: dict) -> None:
        (jdir / "Status.json").write_text(json.dumps(status), encoding="utf-8")
        (jdir / "Cargo.json").write_text(
            json.dumps({"Count": 1232, "Inventory": [{"Name": "bauxite", "Count": 1232}]}),
            encoding="utf-8",
        )
        journal_lines = [
            {
                "timestamp": "2026-12-31T14:00:00Z",
                "event": "LoadGame",
                "Ship": "panthermkii",
                "ShipID": 13,
                "ShipIdent": "AK-01",
                "Credits": 240187327,
            },
            {
                "timestamp": "2026-12-31T14:00:01Z",
                "event": "Loadout",
                "Ship": "panthermkii",
                "ShipID": 13,
                "ShipIdent": "AK-01",
                "HullHealth": 0.99,
                "CargoCapacity": 1232,
                "FuelCapacity": {"Main": 128.0, "Reserve": 0.9},
                "Modules": [
                    {"Slot": "FrameShiftDrive", "Item": "int_hyperdrive_size8_class5", "MaxFuelPerJump": 8.0},
                    {"Slot": "Slot01", "Item": "int_dockingcomputer_advanced"},
                    {"Slot": "Slot02", "Item": "int_supercruiseassist"},
                ],
            },
            {
                "timestamp": "2026-12-31T14:09:50Z",
                "event": "Location",
                "StarSystem": "Tascheter Sector MS-T a3-2",
                "SystemAddress": 40550396742424,
            },
            {
                "timestamp": "2026-12-31T14:17:30Z",
                "event": "SupercruiseExit",
                "StarSystem": "Tascheter Sector MS-T a3-2",
                "SystemAddress": 40550396742424,
                "Body": "Tascheter Sector MS-T a3-2 1",
                "BodyID": 1,
                "BodyType": "Planet",
            },
        ]
        (jdir / "Journal.2026-12-31T155102.01.log").write_text(
            "\n".join(json.dumps(ev) for ev in journal_lines) + "\n",
            encoding="utf-8",
        )

    def _build_mock_live_ports(self, jdir: Path, route, mock_ap: _MockAutopilot) -> LiveTradeLoopPorts:
        ports = LiveTradeLoopPorts(route, journal_dir=jdir)
        ports._ap = mock_ap
        ports._rt_models = object()
        ports._capture_bgr = lambda: (np.zeros((1600, 2560, 3), dtype=np.uint8), 0.0)
        ports._ocr_batch = lambda crops: [shr.TextObs("", 0.0) for _ in crops]
        return ports

    def test_check_supercruise_safety_matrix(self):
        # 1. Exact archived normal-space planetary drop (Flags=18874368, Altitude=23186) -> refused
        ok, reason = check_supercruise_safety(self.ARCHIVED_DROP_STATUS, context="archived")
        self.assertFalse(ok)
        self.assertIn("normal_space_near_planet", reason)
        self.assertIn("23186m", reason)

        # 2. Plain normal space (no planet) -> refused
        ok, reason = check_supercruise_safety({"Flags": FlagsInMainShip, "Flags2": 0}, context="ns")
        self.assertFalse(ok)
        self.assertIn("not_in_supercruise", reason)

        # 3. Supercruise + FlagsHasLatLong with missing / None / NaN / bool / negative altitude -> refused
        for bad_st in (
            {"Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong, "Flags2": 0},
            {"Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong, "Flags2": 0, "Altitude": None},
            {"Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong, "Flags2": 0, "Altitude": float("nan")},
            {"Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong, "Flags2": 0, "Altitude": True},
            {"Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong, "Flags2": 0, "Altitude": -100},
            {"Flags": FlagsInMainShip | FlagsSupercruise, "Flags2": 0, "Altitude": "bad"},
        ):
            ok, reason = check_supercruise_safety(bad_st, context="alt_undef")
            self.assertFalse(ok, f"expected refusal for {bad_st}")
            self.assertIn("sc_planetary_altitude_undefined", reason)

        # 4. Supercruise + hazardous low altitude (< 120 km) -> refused
        low_st = {
            "Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong,
            "Flags2": 0,
            "Altitude": MIN_SAFE_PLANETARY_SC_ALTITUDE_M - 1.0,
        }
        ok, reason = check_supercruise_safety(low_st, context="low_alt")
        self.assertFalse(ok)
        self.assertIn("sc_altitude_too_low_near_planet", reason)

        # 5. Glide / Docked / Landed -> refused
        for st, token in (
            ({"Flags": FlagsInMainShip | FlagsSupercruise, "Flags2": Flags2GlideMode}, "planetary_glide_mode"),
            ({"Flags": FlagsInMainShip | FlagsDocked, "Flags2": 0}, "ship_docked_or_landed"),
            ({"Flags": FlagsInMainShip | FlagsLanded, "Flags2": 0}, "ship_docked_or_landed"),
        ):
            ok, reason = check_supercruise_safety(st, context="mode")
            self.assertFalse(ok)
            self.assertIn(token, reason)

        # 6. Safe Orbital Cruise (>= 120 km) and deep-space Supercruise -> allowed
        safe_oc = {
            "Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong,
            "Flags2": 0,
            "Altitude": 515_000,
        }
        self.assertEqual(check_supercruise_safety(safe_oc, context="oc_ok"), (True, ""))
        self.assertEqual(
            check_supercruise_safety({"Flags": FlagsInMainShip | FlagsSupercruise, "Flags2": 0}, context="sc_ok"),
            (True, ""),
        )

    def test_preflight_blocks_archived_normal_space_and_undefined_altitude(self):
        route, _ = self._make_route_and_dest()
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, self.ARCHIVED_DROP_STATUS)
            orig_find = tla._find_game_window
            tla._find_game_window = lambda: (1, True)
            try:
                snap = read_live_game_snapshot(jdir, require_fresh_status=False)
            finally:
                tla._find_game_window = orig_find

            self.assertFalse(snap.supercruise)
            self.assertTrue(snap.has_lat_long)
            self.assertEqual(snap.altitude_m, 23186.0)
            rep = evaluate_preflight(route, snap, require_foreground=True)
            self.assertFalse(rep["ok"])
            failed = {c["check"]: c["detail"] for c in rep["failed"]}
            self.assertIn("planetary_altitude_safety", failed)
            self.assertIn("normal_space_near_planet", failed["planetary_altitude_safety"])

            # Also verify Supercruise with undefined altitude fails preflight
            bad_alt_snap = replace(snap, supercruise=True, has_lat_long=True, altitude_m=None, altitude_invalid=True)
            rep2 = evaluate_preflight(route, bad_alt_snap, require_foreground=True)
            self.assertFalse(rep2["ok"])
            failed2 = {c["check"]: c["detail"] for c in rep2["failed"]}
            self.assertIn("planetary_altitude_safety", failed2)
            self.assertIn("sc_planetary_altitude_undefined", failed2["planetary_altitude_safety"])

    def test_mock_adapter_refuses_archived_normal_space_drop_with_zero_motion(self):
        route, dest = self._make_route_and_dest()
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, self.ARCHIVED_DROP_STATUS)
            keys = _RecordingKeys()
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)

            align_called = False
            ensure_sc_called = False

            def _fail_align(*a, **k):
                nonlocal align_called
                align_called = True
                raise AssertionError("_align_compass_in_supercruise must NOT be called")

            def _fail_ensure_sc(*a, **k):
                nonlocal ensure_sc_called
                ensure_sc_called = True
                raise AssertionError("_ensure_supercruise_for_station_approach must NOT be called near planet")

            ports._align_compass_in_supercruise = _fail_align
            ports._ensure_supercruise_for_station_approach = _fail_ensure_sc

            orig_find = tla._find_game_window
            tla._find_game_window = lambda: (1, True)
            try:
                with self.assertRaises(LoopHalt) as ctx:
                    ports.select_and_approach_station(
                        dest, use_sca=True, timeout_s=60, allow_occlusion_bypass=True
                    )
            finally:
                tla._find_game_window = orig_find

            self.assertEqual(ctx.exception.status, "BLOCKED")
            self.assertIn("normal_space_near_planet", ctx.exception.reason)
            self.assertFalse(align_called)
            self.assertFalse(ensure_sc_called)
            self.assertEqual(keys.sent, [], f"expected zero keys on archived drop refusal, got {keys.sent}")

    def test_mock_adapter_halts_on_sc_drop_during_nav_panel_without_align_or_motion(self):
        """Replays exact 14:17:30Z sequence: SC lost during Nav Panel -> BLOCKED, zero motion, no align."""
        route, dest = self._make_route_and_dest()
        safe_oc = dict(self.ARCHIVED_DROP_STATUS)
        safe_oc["Flags"] = FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong
        safe_oc["Altitude"] = 515_000

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, safe_oc)
            keys = _RecordingKeys()
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)

            align_called = False

            def _nav_drops_out_of_sc(*args, **kwargs):
                # Ship crosses drop altitude during Nav Panel selection (exact 14:17:30Z event)
                (jdir / "Status.json").write_text(json.dumps(self.ARCHIVED_DROP_STATUS), encoding="utf-8")
                return True

            def _fail_align(*a, **k):
                nonlocal align_called
                align_called = True
                raise AssertionError("_align_compass_in_supercruise must NOT run after SC loss")

            ports._select_station_in_nav_panel = _nav_drops_out_of_sc
            ports._align_compass_in_supercruise = _fail_align

            orig_find = tla._find_game_window
            orig_sleep = tla.time.sleep
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            try:
                with self.assertRaises(LoopHalt) as ctx:
                    ports.select_and_approach_station(
                        dest, use_sca=True, timeout_s=60, allow_occlusion_bypass=True
                    )
            finally:
                tla._find_game_window = orig_find
                tla.time.sleep = orig_sleep

            self.assertEqual(ctx.exception.status, "BLOCKED")
            self.assertIn("normal_space_near_planet:post_nav_select", ctx.exception.reason)
            self.assertFalse(align_called)
            motion_sent = [k for k, _ in keys.sent if k in self.MOTION_KEYS]
            self.assertEqual(motion_sent, [], f"no motion keys allowed, got {keys.sent}")

    def test_mock_adapter_halts_mid_planet_bypass_without_continuing_to_align_or_motion(self):
        """If Supercruise drops mid-bypass, only SetSpeedZero is sent in finally; zero motion or align follows."""
        route, dest = self._make_route_and_dest()
        safe_oc = dict(self.ARCHIVED_DROP_STATUS)
        safe_oc["Flags"] = FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong
        safe_oc["Altitude"] = 515_000

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, safe_oc)
            drop_at_index: list[int] = []

            def _on_key(key_name: str, _kwargs: dict):
                if key_name == "SetSpeed100" and not drop_at_index:
                    # Simulate emergency planetary drop right as bypass leg starts
                    (jdir / "Status.json").write_text(json.dumps(self.ARCHIVED_DROP_STATUS), encoding="utf-8")
                    drop_at_index.append(len(keys.sent))

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports._select_station_in_nav_panel = lambda *a, **k: True

            align_called = False

            def _fail_align(*a, **k):
                nonlocal align_called
                align_called = True
                raise AssertionError("_align_compass_in_supercruise must NOT run after mid-bypass drop")

            ports._align_compass_in_supercruise = _fail_align

            orig_find = tla._find_game_window
            orig_sleep = tla.time.sleep
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            try:
                with self.assertRaises(LoopHalt) as ctx:
                    ports.select_and_approach_station(
                        dest, use_sca=True, timeout_s=60, allow_occlusion_bypass=True
                    )
            finally:
                tla._find_game_window = orig_find
                tla.time.sleep = orig_sleep

            self.assertEqual(ctx.exception.status, "BLOCKED")
            self.assertIn("normal_space_near_planet:planet_bypass_loop", ctx.exception.reason)
            self.assertFalse(align_called)
            self.assertEqual(len(drop_at_index), 1)
            after_drop = [k for k, _ in keys.sent[drop_at_index[0]:]]
            # Only safe brake SetSpeedZero is permitted after SC loss; zero motion commands!
            self.assertTrue(all(k == "SetSpeedZero" for k in after_drop), f"unexpected keys after drop: {after_drop}")
            self.assertEqual([k for k in after_drop if k in self.MOTION_KEYS], [])

    def test_align_compass_in_supercruise_refuses_normal_space_and_low_or_undefined_altitude(self):
        route, _ = self._make_route_and_dest()
        cases = [
            ("archived_normal_space", self.ARCHIVED_DROP_STATUS, "normal_space_near_planet"),
            (
                "low_sc_altitude",
                {
                    **self.ARCHIVED_DROP_STATUS,
                    "Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong,
                    "Altitude": 80_000,
                },
                "sc_altitude_too_low_near_planet",
            ),
            (
                "undefined_sc_altitude",
                {
                    **self.ARCHIVED_DROP_STATUS,
                    "Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong,
                    "Altitude": None,
                },
                "sc_planetary_altitude_undefined",
            ),
        ]
        for label, status_payload, expected_token in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as td:
                    jdir = Path(td)
                    self._write_offline_session(jdir, status_payload)
                    keys = _RecordingKeys()
                    mock_ap = _MockAutopilot(keys)
                    ports = self._build_mock_live_ports(jdir, route, mock_ap)
                    orig_find = tla._find_game_window
                    tla._find_game_window = lambda: (1, True)
                    try:
                        with self.assertRaises(LoopHalt) as ctx:
                            ports._align_compass_in_supercruise(mock_ap, tolerance_deg=1.2, timeout_s=10.0)
                    finally:
                        tla._find_game_window = orig_find

                    self.assertEqual(ctx.exception.status, "BLOCKED")
                    self.assertIn(expected_token, ctx.exception.reason)
                    self.assertEqual(keys.sent, [], f"{label}: zero commands expected, got {keys.sent}")

    def test_align_compass_aborts_immediately_if_altitude_becomes_unsafe_mid_loop(self):
        route, _ = self._make_route_and_dest()
        safe_sc = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsSupercruise,
        }
        safe_sc.pop("Altitude", None)

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, safe_sc)
            unsafe_at: list[int] = []

            def _on_key(key_name: str, kwargs: dict):
                # As soon as first PitchDownButton is released, ship loses SC near planet
                if key_name == "PitchDownButton" and kwargs.get("state") == 0 and not unsafe_at:
                    (jdir / "Status.json").write_text(json.dumps(self.ARCHIVED_DROP_STATUS), encoding="utf-8")
                    unsafe_at.append(len(keys.sent))

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)

            orig_find = tla._find_game_window
            orig_sleep = tla.time.sleep
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            try:
                with self.assertRaises(LoopHalt) as ctx:
                    ports._align_compass_in_supercruise(mock_ap, tolerance_deg=1.2, timeout_s=15.0)
            finally:
                tla._find_game_window = orig_find
                tla.time.sleep = orig_sleep

            self.assertEqual(ctx.exception.status, "BLOCKED")
            self.assertIn("normal_space_near_planet", ctx.exception.reason)
            self.assertEqual(len(unsafe_at), 1)
            self.assertEqual(keys.sent[unsafe_at[0]:], [], f"commands issued after unsafe transition: {keys.sent[unsafe_at[0]:]}")

    def test_engine_blocks_archived_telemetry_with_zero_motion_commands(self):
        """Full TradeLoopEngine run against archived telemetry via mock LiveTradeLoopPorts: BLOCKED, 0 motion."""
        route, _ = self._make_route_and_dest()
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td) / "journal"
            rdir = Path(td) / "run"
            jdir.mkdir()
            rdir.mkdir()
            self._write_offline_session(jdir, self.ARCHIVED_DROP_STATUS)

            keys = _RecordingKeys()
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)
            store = CheckpointStore(rdir, route_digest=route.digest)

            orig_find = tla._find_game_window
            tla._find_game_window = lambda: (1, True)
            try:
                res = TradeLoopEngine(route, store, ports).run()
            finally:
                tla._find_game_window = orig_find

            self.assertEqual(res.status, "BLOCKED")
            self.assertIn("planetary_altitude_safety", res.reason)
            self.assertEqual(store.state.status, "BLOCKED")
            motion_sent = [k for k, _ in keys.sent if k in self.MOTION_KEYS]
            self.assertEqual(motion_sent, [], f"engine must emit zero motion commands on refusal, got {keys.sent}")

    def test_planetary_escape_eligibility_and_preflight_opt_in(self):
        # Archived 23.2 km normal-space drop is eligible for opted-in planetary escape
        ok, reason, alt = check_planetary_escape_eligibility(self.ARCHIVED_DROP_STATUS, context="test")
        self.assertTrue(ok, reason)
        self.assertEqual(alt, 23186.0)

        # Ineligible states must all fail closed
        for bad_st, expected in (
            ({**self.ARCHIVED_DROP_STATUS, "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsLandingGearDown}, "landing_gear"),
            ({**self.ARCHIVED_DROP_STATUS, "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsCargoScoopDeployed}, "cargo_scoop"),
            ({**self.ARCHIVED_DROP_STATUS, "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsDocked}, "docked_at_station"),
            ({**self.ARCHIVED_DROP_STATUS, "Flags2": Flags2GlideMode}, "glide_mode"),
            ({**self.ARCHIVED_DROP_STATUS, "Altitude": 299}, "altitude_too_low"),
            ({**self.ARCHIVED_DROP_STATUS, "Altitude": None}, "altitude_undefined"),
            ({**self.ARCHIVED_DROP_STATUS, "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsSupercruise}, "already_in_supercruise"),
        ):
            ok_b, why_b, _ = check_planetary_escape_eligibility(bad_st, context="bad")
            self.assertFalse(ok_b, f"expected refusal for {expected}")
            self.assertIn(expected, why_b)

        # Landed on planetary surface (FlagsLanded + GearDown + MassLocked + Altitude=0) IS eligible for surface takeoff!
        landed_st = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsLanded | FlagsLandingGearDown | FlagsFsdMassLocked,
            "Altitude": 0,
        }
        ok_ld, why_ld, alt_ld = check_planetary_escape_eligibility(landed_st, context="landed")
        self.assertTrue(ok_ld, why_ld)
        self.assertEqual(alt_ld, 0.0)

        # Low-altitude surface mass-lock (e.g. 1243 m) IS eligible when opted in (Step 0 UpThrust climb)
        low_ml = {**self.ARCHIVED_DROP_STATUS, "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdMassLocked, "Altitude": 1243}
        ok_ml, why_ml, alt_ml = check_planetary_escape_eligibility(low_ml, context="low_ml")
        self.assertTrue(ok_ml, why_ml)
        self.assertEqual(alt_ml, 1243.0)

        # Preflight allows 23.2 km normal-space escape ONLY when allow_planetary_escape=True AND safe
        d = example_route_dict()
        d["outbound"]["origin"]["system"] = "Tascheter Sector MS-T a3-2"
        d["outbound"]["origin"]["system_address"] = 40550396742424
        d["outbound"]["origin"]["station"] = "Jerry Garcia - Bob Weir"
        d["outbound"]["origin"]["market_id"] = 4264193539
        d["return_leg"]["destination"] = dict(d["outbound"]["origin"])
        d["outbound"]["order"]["commodity"] = "uranium"
        d["return_leg"]["order"]["commodity"] = "bauxite"
        d["safety"]["allow_planetary_escape"] = True
        route_esc = parse_route_json(json.dumps(d))

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, self.ARCHIVED_DROP_STATUS)
            orig_find = tla._find_game_window
            tla._find_game_window = lambda: (1, True)
            try:
                snap = read_live_game_snapshot(jdir, require_fresh_status=False)
            finally:
                tla._find_game_window = orig_find

            rep_ok = evaluate_preflight(route_esc, snap, require_foreground=True)
            self.assertTrue(rep_ok["ok"], rep_ok)

            # Still blocks if too low (< 300 m) airborne even when opted in; allows 1243 m mass-locked climb AND landed surface takeoff!
            self.assertFalse(evaluate_preflight(route_esc, replace(snap, altitude_m=250.0, landed=False))["ok"])
            self.assertTrue(evaluate_preflight(route_esc, replace(snap, altitude_m=1243.0, mass_locked=True))["ok"])
            self.assertTrue(
                evaluate_preflight(
                    route_esc,
                    replace(snap, altitude_m=0.0, mass_locked=True, landed=True, landing_gear_down=True),
                )["ok"]
            )
            # Without allow_planetary_escape, landed surface takeoff MUST remain blocked
            route_no_esc = parse_route_json(json.dumps({**d, "safety": {**d["safety"], "allow_planetary_escape": False}}))
            self.assertFalse(
                evaluate_preflight(
                    route_no_esc,
                    replace(snap, altitude_m=0.0, mass_locked=True, landed=True, landing_gear_down=True),
                )["ok"]
            )

    def test_planetary_escape_aligns_at_zero_throttle_before_full_throttle_and_climbs(self):
        d = example_route_dict()
        d["safety"]["allow_planetary_escape"] = True
        route = parse_route_json(json.dumps(d))

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, self.ARCHIVED_DROP_STATUS)
            state = {"pitch_steps": 0, "sc_reads": 0}

            def _on_key(key_name: str, kwargs: dict):
                if key_name == "Supercruise":
                    st = {**self.ARCHIVED_DROP_STATUS, "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdCharging}
                    (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")
                elif key_name == "PitchUpButton" and kwargs.get("state") == 0:
                    state["pitch_steps"] += 1
                elif key_name == "SetSpeed100":
                    # Transition into Supercruise climbing cleanly to 500 km
                    st_sc = {
                        **self.ARCHIVED_DROP_STATUS,
                        "Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong,
                        "Altitude": 500_000,
                    }
                    (jdir / "Status.json").write_text(json.dumps(st_sc), encoding="utf-8")

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            orig_find = tla._find_game_window
            orig_sleep = tla.time.sleep
            orig_ev = shr.detect_escape_vector_reticle
            orig_mono = tla.time.monotonic
            clock = [100.0]

            def _fast_mono():
                clock[0] += 0.2
                return clock[0]

            def _mock_ev(_img):
                # Reticle appears centered after 2 pitch-up steps
                return (0.01, -0.01) if state["pitch_steps"] >= 2 else None

            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            tla.time.monotonic = _fast_mono
            shr.detect_escape_vector_reticle = _mock_ev
            try:
                ports._escape_planet_normal_space_to_supercruise(mock_ap)
            finally:
                tla._find_game_window = orig_find
                tla.time.sleep = orig_sleep
                tla.time.monotonic = orig_mono
                shr.detect_escape_vector_reticle = orig_ev

            names = [k for k, _ in keys.sent]
            self.assertIn("Supercruise", names)
            self.assertIn("PitchUpButton", names)
            self.assertIn("SetSpeed100", names)
            self.assertNotIn("PitchDownButton", names)
            # SetSpeed100 must occur ONLY AFTER PitchUpButton aligned the ship
            first_speed100 = names.index("SetSpeed100")
            last_pitch_up = len(names) - 1 - names[::-1].index("PitchUpButton")
            self.assertGreater(first_speed100, last_pitch_up)
            self.assertEqual(names[-1], "SetSpeedZero")

    def test_planetary_escape_aborts_on_altitude_drop_or_sc_descent(self):
        d = example_route_dict()
        d["safety"]["allow_planetary_escape"] = True
        route = parse_route_json(json.dumps(d))

        # Case 1: Altitude drops > 2 km during normal-space alignment -> BLOCKED before SetSpeed100
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, self.ARCHIVED_DROP_STATUS)

            def _on_key(key_name: str, kwargs: dict):
                if key_name == "Supercruise":
                    st = {**self.ARCHIVED_DROP_STATUS, "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdCharging}
                    (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")
                elif key_name == "PitchUpButton" and kwargs.get("state") == 1:
                    st_drop = {
                        **self.ARCHIVED_DROP_STATUS,
                        "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdCharging,
                        "Altitude": 20_500,  # > 2000 m below 23186 m
                    }
                    (jdir / "Status.json").write_text(json.dumps(st_drop), encoding="utf-8")

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            orig_find, orig_sleep, orig_ev = tla._find_game_window, tla.time.sleep, shr.detect_escape_vector_reticle
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            shr.detect_escape_vector_reticle = lambda _img: None
            try:
                with self.assertRaises(LoopHalt) as ctx:
                    ports._escape_planet_normal_space_to_supercruise(mock_ap)
            finally:
                tla._find_game_window, tla.time.sleep, shr.detect_escape_vector_reticle = orig_find, orig_sleep, orig_ev

            self.assertEqual(ctx.exception.status, "BLOCKED")
            self.assertIn("planetary_escape_altitude_drop", ctx.exception.reason)
            self.assertNotIn("SetSpeed100", [k for k, _ in keys.sent])

    def test_live_20261231_183753_regressions(self):
        """Regression suite for live-20261231-183753:
        1) Window dataclass grabber extraction & grab-error surfacing in GameSessionRecorder
        2) Cockpit range OCR on real halt_frame.png (8.82 km, 0 m/s, Jerry Garcia - Bob Weir) & name_quad_alt fallback
        3) Preflight in_space_resume shows actual return cargo (bauxite)
        4) Compass behind-target alignment uses shortest pitch (PitchDown in open space when pit < 0, PitchUp near planet)
        """
        from game_hud_diagnostic import Window
        from trade_loop_recorder import GameSessionRecorder, _extract_window_rect

        # 1a. Window dataclass rect extraction
        win_ok = Window(123, 456, "Elite - Dangerous (CLIENT)", "EliteDangerous64.exe", True, True, False, (0, 0, 2560, 1600))
        win_min = Window(123, 456, "Elite - Dangerous (CLIENT)", "EliteDangerous64.exe", False, True, True, (0, 0, 2560, 1600))
        self.assertEqual(_extract_window_rect(win_ok), (0, 0, 2560, 1600))
        self.assertIsNone(_extract_window_rect(win_min))
        self.assertEqual(_extract_window_rect({"exists": True, "minimized": False, "client_rect": (10, 20, 810, 620)}), (10, 20, 810, 620))

        # 1b. Recorder surfaces grab errors when 0 frames captured
        logs: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            rec = GameSessionRecorder(
                Path(td) / "session.mp4",
                fps=15.0,
                frame_source=lambda: (_ for _ in ()).throw(RuntimeError("boom_grab")),
                log_cb=logs.append,
            )
            rec.start()
            import time as _t
            _t.sleep(0.15)
            info = rec.stop()
            self.assertEqual(info["frames"], 0)
            self.assertIn("boom_grab", str(info["error"]))
            self.assertTrue(any("boom_grab" in m for m in logs))

        # 2a. name_quad_alt fallback when primary name crop returns garbage
        blank = np.zeros((1600, 2560, 3), dtype=np.uint8)
        calls = [0]

        def _alt_ocr(crops):
            calls[0] += 1
            if calls[0] == 1:
                return [shr.TextObs("garbled", 0.50), shr.TextObs("8,82км", 0.90), shr.TextObs("0", 0.90)]
            return [shr.TextObs("Jerry Garcia - Bob Weir", 0.97)]

        res_alt = shr.inspect_cockpit_range(blank, _alt_ocr, "panthermkii", "Jerry Garcia - Bob Weir")
        self.assertTrue(res_alt["verified"], res_alt)
        self.assertAlmostEqual(res_alt["distance_km"], 8.82, places=2)
        self.assertEqual(res_alt["speed_mps"], 0)

        # 2b. Real halt_frame.png captures from live-20261231-183753 (8.82 km) and live-20261231-185837 (7.46 km)
        model_dir = Path.home() / ".paddlex/official_models/cyrillic_PP-OCRv5_mobile_rec"
        if model_dir.is_dir():
            from paddleocr import TextRecognition
            model = TextRecognition(model_name="cyrillic_PP-OCRv5_mobile_rec", model_dir=str(model_dir), enable_mkldnn=True)
            ob = lambda crops: [shr.TextObs(str(r["rec_text"]), float(r["rec_score"])) for r in model.predict(crops)]
            for run_name, exp_km, exp_spd in (
                ("live-20261231-183753", 8.82, 0),
                ("live-20261231-185837", 7.46, 0),
                ("live-20261231-190442", 9.00, 128),
            ):
                halt_png = ROOT / "runs" / "trade-loop" / run_name / "halt_frame.png"
                if halt_png.is_file():
                    img = cv2.imread(str(halt_png))
                    res_real = shr.inspect_cockpit_range(img, ob, "panthermkii", "Jerry Garcia - Bob Weir")
                    self.assertTrue(res_real["verified"], f"{run_name}: {res_real}")
                    self.assertAlmostEqual(res_real["distance_km"], exp_km, places=2)
                    self.assertEqual(res_real["speed_mps"], exp_spd)

            # Real market sell modal frame from live-20261231-195000 (1232t Боксит @ 11 319 КР.)
            sell_png = ROOT / "runs" / "trade-loop" / "live-20261231-195000" / "halt_frame.png"
            if sell_png.is_file():
                simg = cv2.imread(str(sell_png))
                sres = shr.inspect_market_modal(
                    simg,
                    ob,
                    ship_type="panthermkii",
                    side="sell",
                    expected_station="Jerry Garcia - Bob Weir",
                    expected_commodity_label="Боксит",
                    expected_unit_price=11_319,
                    expected_balance=261_972_430,
                    expected_cargo_count=1232,
                    cargo_capacity=1232,
                )
                self.assertTrue(sres["verified"], sres)
                self.assertEqual(sres["unit"], 11_319)
                self.assertEqual(sres["total"], 13_945_008)
                # Wrong expected price must still fail closed!
                sbad = shr.inspect_market_modal(
                    simg,
                    ob,
                    ship_type="panthermkii",
                    side="sell",
                    expected_station="Jerry Garcia - Bob Weir",
                    expected_commodity_label="Боксит",
                    expected_unit_price=11_320,
                    expected_balance=261_972_430,
                    expected_cargo_count=1232,
                    cargo_capacity=1232,
                )
                self.assertFalse(sbad["verified"])

        # 3. Preflight in_space_resume reports return cargo (bauxite) accurately
        route, _ = self._make_route_and_dest()
        d_esc = example_route_dict()
        d_esc["outbound"]["origin"] = {
            "system": "Tascheter Sector MS-T a3-2",
            "system_address": 40550396742424,
            "station": "Jerry Garcia - Bob Weir",
            "market_id": 4264193539,
            "body_id": 21,
        }
        d_esc["return_leg"]["destination"] = dict(d_esc["outbound"]["origin"])
        d_esc["outbound"]["order"]["commodity"] = "uranium"
        d_esc["return_leg"]["order"]["commodity"] = "bauxite"
        d_esc["safety"]["allow_planetary_escape"] = True
        route_ret = parse_route_json(json.dumps(d_esc))
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, self.ARCHIVED_DROP_STATUS)
            orig_find = tla._find_game_window
            tla._find_game_window = lambda: (1, True)
            try:
                snap = read_live_game_snapshot(jdir, require_fresh_status=False)
            finally:
                tla._find_game_window = orig_find
            rep = evaluate_preflight(route_ret, snap, require_foreground=True)
            dock_chk = next(c for c in rep["checks"] if c["check"] == "docked_at_station")
            self.assertIn("bauxite", dock_chk["detail"])
            self.assertNotIn("uranium", dock_chk["detail"])

        # 4. Behind-target compass pitch: PitchDown in open SC when pit < -10, PitchUp in orbital cruise
        for label, flags, expected_key in (
            ("open_space_behind_below", FlagsInMainShip | FlagsSupercruise, "PitchDownButton"),
            ("orbital_cruise_behind_below", FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong, "PitchUpButton"),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                jdir = Path(td)
                st = {**self.ARCHIVED_DROP_STATUS, "Flags": flags, "Altitude": 500_000}
                if not (flags & FlagsHasLatLong):
                    st.pop("Altitude", None)
                self._write_offline_session(jdir, st)
                step = [0]

                def _nav(*_a, **_k):
                    step[0] += 1
                    if step[0] == 1:
                        return {"x": 0.0, "y": -0.5, "z": -1.0, "pit": -120.0, "yaw": 0.0}
                    return {"x": 0.0, "y": 0.0, "z": 1.0, "pit": 0.0, "yaw": 0.0}

                keys = _RecordingKeys()
                mock_ap = _MockAutopilot(
                    keys,
                    nav_fn=_nav,
                    target_fn=lambda *_a, **_k: ({"pit": 0.0, "yaw": 0.0, "occ": False} if step[0] >= 2 else None),
                )
                ports = self._build_mock_live_ports(jdir, route, mock_ap)
                ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)
                orig_find, orig_sleep = tla._find_game_window, tla.time.sleep
                tla._find_game_window = lambda: (1, True)
                tla.time.sleep = lambda _s: None
                try:
                    ok, _ = ports._align_compass_in_supercruise(mock_ap, tolerance_deg=1.2, timeout_s=10.0)
                finally:
                    tla._find_game_window, tla.time.sleep = orig_find, orig_sleep
                self.assertTrue(ok)
                pitch_keys = [k for k, kw in keys.sent if k in ("PitchUpButton", "PitchDownButton") and kw.get("state") == 1]
                self.assertEqual(pitch_keys, [expected_key], f"{label}: got {pitch_keys}")

    def test_early_sca_station_drop_during_align_and_journal_station_normal_space(self):
        """Regression for live-20261231-190442:
        1) Clean native SCA drop at destination station during _align_compass_in_supercruise returns StationExitReceipt.
        2) read_live_game_snapshot detects normal_space_station from journal SupercruiseExit(BodyType='Station').
        """
        route, dest = self._make_route_and_dest()
        sc_open = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsSupercruise,
        }
        sc_open.pop("Altitude", None)

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, sc_open)
            jfile = jdir / "Journal.2026-12-31T155102.01.log"

            keys = _RecordingKeys()
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)
            ports._select_station_in_nav_panel = lambda *a, **k: True

            def _align_triggers_sca_drop(*_a, **_k):
                # Native SCA auto-drops cleanly at Jerry Garcia - Bob Weir mid-alignment!
                ns = {**sc_open, "Flags": FlagsInMainShip}
                (jdir / "Status.json").write_text(json.dumps(ns), encoding="utf-8")
                with jfile.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "timestamp": "2026-12-31T16:05:48Z",
                        "event": "SupercruiseDestinationDrop",
                        "Type": dest.station,
                        "Threat": 0,
                        "MarketID": dest.market_id,
                    }) + "\n")
                    fh.write(json.dumps({
                        "timestamp": "2026-12-31T16:05:49Z",
                        "event": "SupercruiseExit",
                        "StarSystem": dest.system,
                        "SystemAddress": dest.system_address,
                        "Body": dest.station,
                        "BodyID": 21,
                        "BodyType": "Station",
                    }) + "\n")
                raise LoopHalt("not_in_supercruise:sc_station_align_loop", status="BLOCKED")

            ports._align_compass_in_supercruise = _align_triggers_sca_drop
            orig_find, orig_sleep = tla._find_game_window, tla.time.sleep
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            try:
                rcpt = ports.select_and_approach_station(
                    dest, use_sca=True, timeout_s=60, allow_occlusion_bypass=True
                )
                snap_after = read_live_game_snapshot(jdir, require_fresh_status=False)
            finally:
                tla._find_game_window, tla.time.sleep = orig_find, orig_sleep

            self.assertEqual(rcpt.station, dest.station)
            self.assertEqual(rcpt.market_id, dest.market_id)
            self.assertEqual(rcpt.body_id, 21)
            self.assertEqual(snap_after.normal_space_station, dest.station)

    def test_normal_space_jump_delays_throttle_and_recovers_mid_charge_masslock(self):
        """Regression for live-20261231-192826:
        1) In normal space, align_and_jump holds 0% throttle for ~11.5s of FSD charge before SetSpeed100.
        2) If FlagsFsdMassLocked triggers mid-charge, it stops, pitches away, clears mass-lock, and retries jump.
        """
        from types import SimpleNamespace
        from EDAP_data import FlagsFsdJump

        route, _ = self._make_route_and_dest()
        target_sys = "Tascheter Sector MS-T a3-2"
        ns_clear = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip,
            "Destination": {"System": 40550396742424, "Body": 0, "Name": target_sys},
        }
        ns_clear.pop("Altitude", None)

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, ns_clear)
            jfile = jdir / "Journal.2026-12-31T155102.01.log"
            state = {"presses": 0, "cleared_ml": 0, "throttle_times": []}
            clock = [100.0]

            def _mono():
                clock[0] += 0.5
                return clock[0]

            def _on_key(key_name: str, _kw: dict):
                if key_name == "HyperSuperCombination":
                    state["presses"] += 1
                    state["press_t"] = clock[0]
                    if state["presses"] == 1:
                        # Attempt 1: enters charging, then re-enters mass-lock immediately!
                        st_ml = {**ns_clear, "Flags": FlagsInMainShip | FlagsFsdCharging | FlagsFsdMassLocked}
                        (jdir / "Status.json").write_text(json.dumps(st_ml), encoding="utf-8")
                    else:
                        st_chg = {**ns_clear, "Flags": FlagsInMainShip | FlagsFsdCharging}
                        (jdir / "Status.json").write_text(json.dumps(st_chg), encoding="utf-8")
                elif key_name == "SetSpeed100":
                    state["throttle_times"].append(clock[0] - state["press_t"])
                    # Once throttle engaged after 11.5s, jump succeeds!
                    st_jmp = {**ns_clear, "Flags": FlagsInMainShip | FlagsFsdJump}
                    (jdir / "Status.json").write_text(json.dumps(st_jmp), encoding="utf-8")
                    with jfile.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "timestamp": "2026-12-31T16:36:00Z",
                            "event": "FSDJump",
                            "StarSystem": target_sys,
                            "SystemAddress": 40550396742424,
                            "FuelUsed": 1.2,
                            "FuelLevel": 126.8,
                        }) + "\n")

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)
            mock_ap.realtime_align = lambda _sr: (
                setattr(
                    mock_ap,
                    "_rt_last_alignment",
                    (clock[0], None, SimpleNamespace(behind=False), SimpleNamespace(occluded=False)),
                )
                or True
            )
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            def _mock_clear_ml(ap, **kw):
                state["cleared_ml"] += 1
                (jdir / "Status.json").write_text(json.dumps(ns_clear), encoding="utf-8")
                return ports.snapshot()

            ports._clear_mass_lock = _mock_clear_ml

            orig_find, orig_sleep, orig_mono = tla._find_game_window, tla.time.sleep, tla.time.monotonic
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            tla.time.monotonic = _mono
            try:
                jr = ports.align_and_jump(target_sys, jump_timeout_s=30)
            finally:
                tla._find_game_window, tla.time.sleep, tla.time.monotonic = orig_find, orig_sleep, orig_mono

            self.assertEqual(jr.target_system, target_sys)
            self.assertEqual(state["presses"], 2)
            self.assertEqual(state["cleared_ml"], 1)
            self.assertIn("PitchUpButton", [k for k, _ in keys.sent])
            self.assertTrue(state["throttle_times"] and state["throttle_times"][0] >= 11.5, state["throttle_times"])

    def test_align_waits_out_benign_police_scan_but_blocks_real_attack(self):
        """Regression for live-20261231-202006:
        1) Routine police cargo scan (FlagsIsInDanger during realtime_align) clears after wait -> retries and jumps.
        2) Real UnderAttack journal event during FlagsIsInDanger halts immediately (BLOCKED).
        """
        from types import SimpleNamespace
        from EDAP_data import FlagsFsdJump, FlagsIsInDanger

        route, _ = self._make_route_and_dest()
        target_sys = "Tascheter Sector MS-T a3-2"
        ns_clear = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip,
            "Destination": {"System": 40550396742424, "Body": 0, "Name": target_sys},
        }
        ns_clear.pop("Altitude", None)

        # Case 1: Benign police scan interrupts align #1 -> wait clears danger -> align #2 + jump succeeds
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, ns_clear)
            jfile = jdir / "Journal.2026-12-31T155102.01.log"
            state = {"align_calls": 0, "wait_ticks": 0}
            clock = [100.0]

            def _mono():
                clock[0] += 0.5
                return clock[0]

            def _sleep(_s):
                state["wait_ticks"] += 1
                if state["wait_ticks"] >= 3:
                    # Police scan finishes -> FlagsIsInDanger clears
                    (jdir / "Status.json").write_text(json.dumps(ns_clear), encoding="utf-8")

            def _on_key(key_name: str, _kw: dict):
                if key_name == "HyperSuperCombination":
                    st_jmp = {**ns_clear, "Flags": FlagsInMainShip | FlagsFsdJump}
                    (jdir / "Status.json").write_text(json.dumps(st_jmp), encoding="utf-8")
                    with jfile.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "timestamp": "2026-12-31T17:33:00Z",
                            "event": "FSDJump",
                            "StarSystem": target_sys,
                            "SystemAddress": 40550396742424,
                            "FuelUsed": 1.2,
                            "FuelLevel": 126.8,
                        }) + "\n")

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)

            def _rt_align(_sr):
                state["align_calls"] += 1
                if state["align_calls"] == 1:
                    # First try hits a normal rim interruption (no FlagsIsInDanger yet)
                    return False
                if state["align_calls"] == 2:
                    # Second try gets interrupted by benign police cargo scan (FlagsIsInDanger)
                    st_scan = {**ns_clear, "Flags": FlagsInMainShip | FlagsIsInDanger}
                    (jdir / "Status.json").write_text(json.dumps(st_scan), encoding="utf-8")
                    return False
                mock_ap._rt_last_alignment = (clock[0], None, SimpleNamespace(behind=False), SimpleNamespace(occluded=False))
                return True

            mock_ap.realtime_align = _rt_align
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)
            orig_find, orig_sleep, orig_mono = tla._find_game_window, tla.time.sleep, tla.time.monotonic
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = _sleep
            tla.time.monotonic = _mono
            try:
                jr = ports.align_and_jump(target_sys, jump_timeout_s=30)
            finally:
                tla._find_game_window, tla.time.sleep, tla.time.monotonic = orig_find, orig_sleep, orig_mono
            self.assertEqual(state["align_calls"], 3)
            self.assertEqual(jr.target_system, target_sys)

        # Case 2: Real UnderAttack during FlagsIsInDanger -> BLOCKED immediately
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, {**ns_clear, "Flags": FlagsInMainShip | FlagsIsInDanger})
            jfile = jdir / "Journal.2026-12-31T155102.01.log"
            keys = _RecordingKeys()
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            def _inject_attack(_s):
                with jfile.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"timestamp": "2026-12-31T17:33:01Z", "event": "UnderAttack", "Target": "You"}) + "\n")

            orig_find, orig_sleep = tla._find_game_window, tla.time.sleep
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = _inject_attack
            try:
                with self.assertRaises(LoopHalt) as ctx:
                    ports.align_and_jump(target_sys, jump_timeout_s=30)
            finally:
                tla._find_game_window, tla.time.sleep = orig_find, orig_sleep
            self.assertEqual(ctx.exception.status, "BLOCKED")
            self.assertIn("under_attack", ctx.exception.reason)

    def test_high_orbital_altitude_with_unobstructed_sca_does_not_trigger_bypass(self):
        """Regression for live-20261231-203814: entering high planetary orbital HUD (alt=2635 km >= 450 km)
        while native SCA approaches an UNOCCLUDED orbital station must NOT trigger a planet bypass.
        """
        from EDAP_data import Flags2SupercruiseAssistActive

        route, dest = self._make_route_and_dest()
        sc_high_oc = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsSupercruise | FlagsHasLatLong,
            "Flags2": Flags2SupercruiseAssistActive,
            "Altitude": 2_635_273,
        }

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, sc_high_oc)
            jfile = jdir / "Journal.2026-12-31T155102.01.log"
            ticks = [0]

            def _sleep(_s):
                ticks[0] += 1
                if ticks[0] >= 4:
                    # Native SCA drops cleanly at Jerry Garcia - Bob Weir!
                    ns = {**sc_high_oc, "Flags": FlagsInMainShip, "Flags2": 0}
                    ns.pop("Altitude", None)
                    (jdir / "Status.json").write_text(json.dumps(ns), encoding="utf-8")
                    with jfile.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "timestamp": "2026-12-31T17:42:40Z",
                            "event": "SupercruiseDestinationDrop",
                            "Type": dest.station,
                            "Threat": 0,
                            "MarketID": dest.market_id,
                        }) + "\n")
                        fh.write(json.dumps({
                            "timestamp": "2026-12-31T17:42:41Z",
                            "event": "SupercruiseExit",
                            "StarSystem": dest.system,
                            "SystemAddress": dest.system_address,
                            "Body": dest.station,
                            "BodyID": 21,
                            "BodyType": "Station",
                        }) + "\n")

            keys = _RecordingKeys()
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)
            ports._select_station_in_nav_panel = lambda *a, **k: True
            ports._align_compass_in_supercruise = lambda *a, **k: (True, False)

            orig_find, orig_sleep = tla._find_game_window, tla.time.sleep
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = _sleep
            try:
                # Start outside orbital cruise so pre_align goes straight to align, then enters 2635 km high OC during SCA
                sc_open = {**sc_high_oc, "Flags": FlagsInMainShip | FlagsSupercruise}
                sc_open.pop("Altitude", None)
                (jdir / "Status.json").write_text(json.dumps(sc_open), encoding="utf-8")
                orig_on_send = keys._on_send

                def _enter_high_oc(key_name, _kw):
                    if key_name == "SetSpeed75":
                        (jdir / "Status.json").write_text(json.dumps(sc_high_oc), encoding="utf-8")
                    if orig_on_send:
                        orig_on_send(key_name, _kw)

                keys._on_send = _enter_high_oc
                rcpt = ports.select_and_approach_station(
                    dest, use_sca=True, timeout_s=60, allow_occlusion_bypass=True
                )
            finally:
                tla._find_game_window, tla.time.sleep = orig_find, orig_sleep

            self.assertEqual(rcpt.station, dest.station)
            self.assertEqual(rcpt.body_id, 21)
            # Zero PitchUp/PitchDown bypass maneuvers should have been sent!
            pitch_cmds = [k for k, _ in keys.sent if k in ("PitchUpButton", "PitchDownButton")]
            self.assertEqual(pitch_cmds, [], f"unexpected bypass pitch at 2635 km high orbital cruise: {pitch_cmds}")

    def test_low_altitude_planetary_masslock_climbs_via_upthrust_then_escapes_to_sc(self):
        """Starting at 1243 m mass-locked above planet climbs via UpThrustButton to >= 2.8 km, clears mass-lock,
        then charges Supercruise, aligns to Escape Vector, and climbs out to Supercruise.
        """
        d = example_route_dict()
        d["safety"]["allow_planetary_escape"] = True
        route = parse_route_json(json.dumps(d))
        low_ml = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdMassLocked,
            "Altitude": 1243,
        }

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, low_ml)
            state = {"alt": 1243.0, "pitch_steps": 0, "up_held": False, "ts_seq": 0}
            clock = [100.0]

            def _mono():
                clock[0] += 0.3
                return clock[0]

            def _sleep(_s):
                if state["up_held"]:
                    state["alt"] += 45.0
                    state["ts_seq"] += 1
                    fl = FlagsInMainShip | FlagsHasLatLong
                    if state["alt"] < 2000.0:
                        fl |= FlagsFsdMassLocked
                    st = {
                        **low_ml,
                        "timestamp": f"2026-12-31T18:10:{state['ts_seq']:02d}Z",
                        "Flags": fl,
                        "Altitude": int(state["alt"]),
                    }
                    (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")

            def _on_key(key_name: str, kwargs: dict):
                if key_name == "UpThrustButton":
                    state["up_held"] = (kwargs.get("state") == 1)
                elif key_name == "Supercruise":
                    st = {**low_ml, "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdCharging, "Altitude": int(state["alt"])}
                    (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")
                elif key_name == "PitchUpButton" and kwargs.get("state") == 0:
                    state["pitch_steps"] += 1
                elif key_name == "SetSpeed100":
                    # Exits orbital cruise cleanly in Supercruise
                    st_sc = {**low_ml, "Flags": FlagsInMainShip | FlagsSupercruise}
                    st_sc.pop("Altitude", None)
                    (jdir / "Status.json").write_text(json.dumps(st_sc), encoding="utf-8")

            keys = _RecordingKeys(on_send=_on_key)
            keys.keys["UpThrustButton"] = {"key": 19, "mods": []}
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            orig_find, orig_sleep, orig_mono, orig_ev = (
                tla._find_game_window,
                tla.time.sleep,
                tla.time.monotonic,
                shr.detect_escape_vector_reticle,
            )
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = _sleep
            tla.time.monotonic = _mono
            shr.detect_escape_vector_reticle = lambda _img: (0.01, -0.01) if state["pitch_steps"] >= 2 else None
            try:
                ports._escape_planet_normal_space_to_supercruise(mock_ap)
            finally:
                tla._find_game_window, tla.time.sleep, tla.time.monotonic, shr.detect_escape_vector_reticle = (
                    orig_find, orig_sleep, orig_mono, orig_ev
                )

            names = [k for k, _ in keys.sent]
            self.assertIn("UpThrustButton", names)
            self.assertEqual(names.count("UpThrustButton"), 2)  # single continuous press+release!
            self.assertIn("Supercruise", names)
            self.assertIn("SetSpeed100", names)
            # UpThrust must finish BEFORE Supercruise is pressed, and SetSpeed100 AFTER PitchUp
            last_up = len(names) - 1 - names[::-1].index("UpThrustButton")
            first_sc = names.index("Supercruise")
            self.assertLess(last_up, first_sc)
            self.assertGreaterEqual(state["alt"], 2800.0)

    def test_inverted_ship_near_planet_rolls_upright_immediately_and_escapes(self):
        """If ship starts UPSIDE DOWN at 1000 m mass-locked, UpThrust causes immediate altitude drop ->
        releases UpThrust immediately (before 6.5s / floor), rolls 180 deg upright, climbs to >= 2.8 km,
        and completes planetary escape to Supercruise.
        """
        d = example_route_dict()
        d["safety"]["allow_planetary_escape"] = True
        route = parse_route_json(json.dumps(d))
        low_inv = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdMassLocked,
            "Altitude": 1000,
        }

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, low_inv)
            state = {"alt": 1000.0, "inverted": True, "up_held": False, "pitch_steps": 0, "ts_seq": 0}
            clock = [100.0]

            def _mono():
                clock[0] += 0.2
                return clock[0]

            def _sleep(_s):
                if state["up_held"]:
                    state["alt"] += (-25.0 if state["inverted"] else 80.0)
                    state["ts_seq"] += 1
                    fl = FlagsInMainShip | FlagsHasLatLong
                    if state["alt"] < 2000.0:
                        fl |= FlagsFsdMassLocked
                    st = {
                        **low_inv,
                        "timestamp": f"2026-12-31T18:20:{state['ts_seq']:02d}Z",
                        "Flags": fl,
                        "Altitude": int(state["alt"]),
                    }
                    (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")

            def _on_key(key_name: str, kwargs: dict):
                if key_name == "UpThrustButton":
                    state["up_held"] = (kwargs.get("state") == 1)
                elif key_name == "RollRightButton" and kwargs.get("state") == 0:
                    state["inverted"] = False
                elif key_name == "Supercruise":
                    st = {**low_inv, "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdCharging, "Altitude": int(state["alt"])}
                    (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")
                elif key_name == "PitchUpButton" and kwargs.get("state") == 0:
                    state["pitch_steps"] += 1
                elif key_name == "SetSpeed100":
                    st_sc = {**low_inv, "Flags": FlagsInMainShip | FlagsSupercruise}
                    st_sc.pop("Altitude", None)
                    (jdir / "Status.json").write_text(json.dumps(st_sc), encoding="utf-8")

            keys = _RecordingKeys(on_send=_on_key)
            keys.keys["UpThrustButton"] = {"key": 19, "mods": []}
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            orig_find, orig_sleep, orig_mono, orig_ev = (
                tla._find_game_window,
                tla.time.sleep,
                tla.time.monotonic,
                shr.detect_escape_vector_reticle,
            )
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = _sleep
            tla.time.monotonic = _mono
            shr.detect_escape_vector_reticle = lambda _img: (0.01, -0.01) if state["pitch_steps"] >= 2 else None
            try:
                ports._escape_planet_normal_space_to_supercruise(mock_ap)
            finally:
                tla._find_game_window, tla.time.sleep, tla.time.monotonic, shr.detect_escape_vector_reticle = (
                    orig_find, orig_sleep, orig_mono, orig_ev
                )

            names = [k for k, _ in keys.sent]
            self.assertIn("RollRightButton", names)
            self.assertIn("Supercruise", names)
            self.assertFalse(state["inverted"])
            self.assertGreaterEqual(state["alt"], 2800.0)

    def test_detect_planetary_horizon_roll_synthetic_and_real_frames(self):
        """detect_planetary_horizon_roll recovers synthetic pitch-ladder bank angles across resolutions,
        ignores center warning text banners, and matches real captured planetary frames.
        """
        import math
        import cv2
        import numpy as np

        def _make_ladder(hw: tuple[int, int], tilt_deg: float, *, with_center_banner: bool = True) -> np.ndarray:
            h, w = hw
            img = np.zeros((h, w, 3), dtype=np.uint8)
            cx, cy = w * 0.50, h * 0.50
            rad = math.radians(tilt_deg)
            ux, uy = math.cos(rad), math.sin(rad)
            vx, vy = -uy, ux
            # Orange BGR (H~15, S~255, V~255)
            col = (0, 140, 255)
            thick = max(2, int(round(2.0 * min(w / 1280.0, h / 800.0))))
            r_in = w * 0.062
            r_out = w * 0.105
            # Draw left and right horizon 0-bars + parallel +/-5 deg bars
            for side in (-1.0, 1.0):
                for perp_off in (0.0, h * 0.055, -h * 0.055):
                    p1 = (
                        int(round(cx + side * r_in * ux + perp_off * vx)),
                        int(round(cy + side * r_in * uy + perp_off * vy)),
                    )
                    p2 = (
                        int(round(cx + side * r_out * ux + perp_off * vx)),
                        int(round(cy + side * r_out * uy + perp_off * vy)),
                    )
                    cv2.line(img, p1, p2, col, thick)
            if with_center_banner:
                # Simulated horizontal orange FSD banner inside inner disk (must be ignored!)
                cv2.rectangle(
                    img,
                    (int(w * 0.455), int(h * 0.495)),
                    (int(w * 0.545), int(h * 0.508)),
                    col,
                    -1,
                )
            return img

        for hw in ((800, 1280), (1600, 2560)):
            for target_tilt in (0.0, -35.0, 35.0, -70.0, 70.0):
                det = shr.detect_planetary_horizon_roll(_make_ladder(hw, target_tilt))
                self.assertIsNotNone(det, f"expected detection for hw={hw} tilt={target_tilt}")
                ang, conf = det
                diff = abs(((ang - target_tilt + 90.0) % 180.0) - 90.0)
                self.assertLessEqual(diff, 3.5, f"hw={hw} expected {target_tilt} got {ang} (conf={conf})")
                self.assertGreaterEqual(conf, 0.70)

        # Blank or center-banner-only frame must return None (fail-soft)
        blank = np.zeros((800, 1280, 3), dtype=np.uint8)
        self.assertIsNone(shr.detect_planetary_horizon_roll(blank))
        cv2.rectangle(blank, (int(1280 * 0.455), int(800 * 0.495)), (int(1280 * 0.545), int(800 * 0.508)), (0, 140, 255), -1)
        self.assertIsNone(shr.detect_planetary_horizon_roll(blank))

        # Verify against real recorded planetary frames if present locally
        vid_path = Path("runs/trade-loop/live-20261231-211550/session.mp4")
        if vid_path.is_file():
            cap = cv2.VideoCapture(str(vid_path))
            try:
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                ok0, f0 = cap.read()
                cap.set(cv2.CAP_PROP_POS_FRAMES, 60)
                ok60, f60 = cap.read()
                cap.set(cv2.CAP_PROP_POS_FRAMES, 143)
                ok143, f143 = cap.read()
            finally:
                cap.release()
            if ok0:
                d0 = shr.detect_planetary_horizon_roll(f0)
                self.assertIsNotNone(d0)
                self.assertLessEqual(abs(d0[0]), 3.0)
            if ok60:
                d60 = shr.detect_planetary_horizon_roll(f60)
                self.assertIsNotNone(d60)
                self.assertGreaterEqual(d60[0], -42.0)
                self.assertLessEqual(d60[0], -34.0)
            if ok143:
                # Frame 143 has 'Центрироваться на курс отхода' across center; must NOT falsely report 0 deg
                self.assertIsNone(shr.detect_planetary_horizon_roll(f143))

    def test_planetary_escape_levels_banked_horizon_before_climb(self):
        """A ship banked RIGHT (-38 deg) or LEFT (+42 deg) near a planet levels its horizon
        with the exact opposite roll button at 0% throttle BEFORE firing UpThrustButton / Supercruise.
        """
        for start_tilt, expected_roll_key in ((-38.0, "RollLeftButton"), (42.0, "RollRightButton")):
            d = example_route_dict()
            d["safety"]["allow_planetary_escape"] = True
            route = parse_route_json(json.dumps(d))
            low_banked = {
                **self.ARCHIVED_DROP_STATUS,
                "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdMassLocked,
                "Altitude": 1300,
            }

            with tempfile.TemporaryDirectory() as td:
                jdir = Path(td)
                self._write_offline_session(jdir, low_banked)
                state = {"alt": 1300.0, "tilt": start_tilt, "up_held": False, "pitch_steps": 0, "ts_seq": 0}
                clock = [100.0]

                def _mono():
                    clock[0] += 0.2
                    return clock[0]

                def _sleep(_s):
                    if state["up_held"]:
                        state["alt"] += 85.0
                        state["ts_seq"] += 1
                        fl = FlagsInMainShip | FlagsHasLatLong
                        if state["alt"] < 2000.0:
                            fl |= FlagsFsdMassLocked
                        st = {
                            **low_banked,
                            "timestamp": f"2026-12-31T18:25:{state['ts_seq']:02d}Z",
                            "Flags": fl,
                            "Altitude": int(state["alt"]),
                        }
                        (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")

                def _on_key(key_name: str, kwargs: dict):
                    if key_name == "RollLeftButton" and kwargs.get("state") == 0:
                        state["tilt"] += 22.0  # rolling left moves negative tilt toward 0
                    elif key_name == "RollRightButton" and kwargs.get("state") == 0:
                        state["tilt"] -= 22.0  # rolling right moves positive tilt toward 0
                    elif key_name == "UpThrustButton":
                        state["up_held"] = (kwargs.get("state") == 1)
                    elif key_name == "Supercruise":
                        st = {**low_banked, "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdCharging, "Altitude": int(state["alt"])}
                        (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")
                    elif key_name == "PitchUpButton" and kwargs.get("state") == 0:
                        state["pitch_steps"] += 1
                    elif key_name == "SetSpeed100":
                        st_sc = {**low_banked, "Flags": FlagsInMainShip | FlagsSupercruise}
                        st_sc.pop("Altitude", None)
                        (jdir / "Status.json").write_text(json.dumps(st_sc), encoding="utf-8")

                keys = _RecordingKeys(on_send=_on_key)
                keys.keys["UpThrustButton"] = {"key": 19, "mods": []}
                keys.keys["RollLeftButton"] = {"key": 60, "mods": []}
                keys.keys["RollRightButton"] = {"key": 61, "mods": []}
                mock_ap = _MockAutopilot(keys)
                ports = self._build_mock_live_ports(jdir, route, mock_ap)
                ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

                orig_find, orig_sleep, orig_mono, orig_ev, orig_hor = (
                    tla._find_game_window,
                    tla.time.sleep,
                    tla.time.monotonic,
                    shr.detect_escape_vector_reticle,
                    shr.detect_planetary_horizon_roll,
                )
                tla._find_game_window = lambda: (1, True)
                tla.time.sleep = _sleep
                tla.time.monotonic = _mono
                shr.detect_escape_vector_reticle = lambda _img: (0.01, -0.01) if state["pitch_steps"] >= 2 else None
                shr.detect_planetary_horizon_roll = lambda _img: (state["tilt"], 0.90)
                try:
                    ports._escape_planet_normal_space_to_supercruise(mock_ap)
                finally:
                    (
                        tla._find_game_window,
                        tla.time.sleep,
                        tla.time.monotonic,
                        shr.detect_escape_vector_reticle,
                        shr.detect_planetary_horizon_roll,
                    ) = (orig_find, orig_sleep, orig_mono, orig_ev, orig_hor)

                names = [k for k, _ in keys.sent]
                self.assertIn(expected_roll_key, names)
                self.assertIn("UpThrustButton", names)
                self.assertIn("Supercruise", names)
                # Horizon roll leveling must happen BEFORE UpThrustButton and Supercruise
                first_roll = names.index(expected_roll_key)
                first_up = names.index("UpThrustButton")
                self.assertLess(first_roll, first_up)
                self.assertLessEqual(abs(state["tilt"]), 8.0)

    def test_planetary_surface_takeoff_lifts_off_retracts_gear_and_escapes_to_sc(self):
        """Starting landed on planet surface (Flags=18939910: Landed + GearDown + MassLocked, Altitude=0)
        holds UpThrustButton until liftoff, retracts Landing Gear cleanly, climbs clear of mass-lock,
        and escapes into Supercruise; fails closed on liftoff timeout.
        """
        d = example_route_dict()
        d["safety"]["allow_planetary_escape"] = True
        route = parse_route_json(json.dumps(d))
        landed_st = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsLanded | FlagsLandingGearDown | FlagsFsdMassLocked,
            "Altitude": 0,
        }

        # Case 1: Full clean takeoff -> gear retraction -> mass-lock climb -> Supercruise escape
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, landed_st)
            state = {
                "alt": 0.0,
                "landed": True,
                "gear_down": True,
                "up_held": False,
                "hold_ticks": 0,
                "pitch_steps": 0,
                "ts_seq": 0,
            }
            clock = [100.0]

            def _mono():
                clock[0] += 0.25
                return clock[0]

            def _write_st():
                state["ts_seq"] += 1
                fl = FlagsInMainShip | FlagsHasLatLong
                if state["landed"]:
                    fl |= FlagsLanded
                if state["gear_down"]:
                    fl |= FlagsLandingGearDown
                if state["alt"] < 2000.0:
                    fl |= FlagsFsdMassLocked
                st = {
                    **landed_st,
                    "timestamp": f"2026-12-31T18:30:{state['ts_seq'] % 60:02d}Z",
                    "Flags": fl,
                    "Altitude": int(state["alt"]),
                }
                (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")

            def _sleep(_s):
                if state["up_held"]:
                    state["hold_ticks"] += 1
                    if state["landed"] and state["hold_ticks"] >= 4:
                        state["landed"] = False
                        state["alt"] = 12.0
                    elif not state["landed"]:
                        state["alt"] += (20.0 if state["gear_down"] else 90.0)
                    _write_st()

            def _on_key(key_name: str, kwargs: dict):
                if key_name == "UpThrustButton":
                    state["up_held"] = (kwargs.get("state") == 1)
                elif key_name == "LandingGearToggle":
                    state["gear_down"] = False
                    _write_st()
                elif key_name == "Supercruise":
                    st = {
                        **landed_st,
                        "Flags": FlagsInMainShip | FlagsHasLatLong | FlagsFsdCharging,
                        "Altitude": int(state["alt"]),
                    }
                    (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")
                elif key_name == "PitchUpButton" and kwargs.get("state") == 0:
                    state["pitch_steps"] += 1
                elif key_name == "SetSpeed100":
                    st_sc = {**landed_st, "Flags": FlagsInMainShip | FlagsSupercruise}
                    st_sc.pop("Altitude", None)
                    (jdir / "Status.json").write_text(json.dumps(st_sc), encoding="utf-8")

            keys = _RecordingKeys(on_send=_on_key)
            keys.keys["UpThrustButton"] = {"key": 19, "mods": []}
            keys.keys["LandingGearToggle"] = {"key": 38, "mods": []}
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            orig_find, orig_sleep, orig_mono, orig_ev = (
                tla._find_game_window,
                tla.time.sleep,
                tla.time.monotonic,
                shr.detect_escape_vector_reticle,
            )
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = _sleep
            tla.time.monotonic = _mono
            shr.detect_escape_vector_reticle = lambda _img: (0.01, -0.01) if state["pitch_steps"] >= 2 else None
            try:
                ports._escape_planet_normal_space_to_supercruise(mock_ap)
            finally:
                tla._find_game_window, tla.time.sleep, tla.time.monotonic, shr.detect_escape_vector_reticle = (
                    orig_find, orig_sleep, orig_mono, orig_ev
                )

            names = [k for k, _ in keys.sent]
            self.assertIn("UpThrustButton", names)
            self.assertIn("LandingGearToggle", names)
            self.assertIn("Supercruise", names)
            self.assertIn("SetSpeed100", names)
            self.assertFalse(state["landed"])
            self.assertFalse(state["gear_down"])
            self.assertGreaterEqual(state["alt"], 2800.0)
            # Order: UpThrustButton -> LandingGearToggle -> Supercruise -> SetSpeed100
            self.assertLess(names.index("UpThrustButton"), names.index("LandingGearToggle"))
            self.assertLess(names.index("LandingGearToggle"), names.index("Supercruise"))
            self.assertLess(names.index("Supercruise"), names.index("SetSpeed100"))

        # Case 2: Fail closed if ship never lifts off within timeout (releases UpThrustButton cleanly)
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, landed_st)
            clock2 = [100.0]

            def _mono2():
                clock2[0] += 1.0
                return clock2[0]

            keys2 = _RecordingKeys()
            keys2.keys["UpThrustButton"] = {"key": 19, "mods": []}
            keys2.keys["LandingGearToggle"] = {"key": 38, "mods": []}
            mock_ap2 = _MockAutopilot(keys2)
            ports2 = self._build_mock_live_ports(jdir, route, mock_ap2)
            ports2.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            orig_find, orig_sleep, orig_mono = tla._find_game_window, tla.time.sleep, tla.time.monotonic
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            tla.time.monotonic = _mono2
            try:
                with self.assertRaises(LoopHalt) as ctx:
                    ports2._escape_planet_normal_space_to_supercruise(mock_ap2)
            finally:
                tla._find_game_window, tla.time.sleep, tla.time.monotonic = orig_find, orig_sleep, orig_mono

            self.assertEqual(ctx.exception.status, "BLOCKED")
            self.assertIn("planetary_liftoff_timeout", ctx.exception.reason)
            # UpThrustButton must be cleanly released (state=0) in finally
            up_events = [kw.get("state") for k, kw in keys2.sent if k == "UpThrustButton"]
            self.assertEqual(up_events, [1, 0])

    def test_dynamic_trade_auto_reconfigures_and_buys_top3_commodities(self):
        """Dynamic trade mode ignores per-item price floors, enforces only min_cycle_profit,
        buys 1st, 2nd, and 3rd best commodities when stock is limited, skips illegal/rare goods,
        and completes a full multi-commodity A -> B -> A cycle.
        """
        import time
        from trade_loop_engine import MarketQuote, plan_leg_purchases

        d = example_route_dict()
        d["ship"]["ship_type"] = "panthermkii"
        d["ship"]["cargo_capacity"] = 1232
        d["limits"]["cycles"] = 1
        d["dynamic_trade"] = {
            "enabled": True,
            "min_cycle_profit": 2_000_000,
            "min_leg_profit_per_ton": 1,
            "max_commodities_per_leg": 3,
            "allow_empty_leg_if_cycle_profitable": True,
        }
        route = parse_route_json(json.dumps(d))
        mid_a = route.outbound.origin.market_id
        mid_b = route.outbound.destination.market_id

        def _q(mid, stn, comm, name, buy, sell, stock, *, illegal=False, rare=False):
            return MarketQuote(
                market_id=mid, station=stn, commodity=comm, buy_price=buy, sell_price=sell,
                stock=stock, demand=10_000, cursor={}, display_name=name,
                illegal_elsewhere=illegal, rare=rare,
            )

        mkt_a = {
            "gold": _q(mid_a, "Station A Orbital", "gold", "Золото", 4500, 4400, 51),
            "silver": _q(mid_a, "Station A Orbital", "silver", "Серебро", 3400, 3300, 610),
            "uranium": _q(mid_a, "Station A Orbital", "uranium", "Уран", 650, 640, 20000),
            "bauxite": _q(mid_a, "Station A Orbital", "bauxite", "Боксит", 0, 2714, 0),
            "cobalt": _q(mid_a, "Station A Orbital", "cobalt", "Кобальт", 0, 9500, 0),
            "narcotics": _q(mid_a, "Station A Orbital", "narcotics", "Наркотики", 100, 90, 5000, illegal=True),
            "raretea": _q(mid_a, "Station A Orbital", "raretea", "Редкий чай", 100, 90, 5000, rare=True),
        }
        mkt_b = {
            "gold": _q(mid_b, "Station B Orbital", "gold", "Золото", 0, 44500, 0),        # +40,000/t
            "silver": _q(mid_b, "Station B Orbital", "silver", "Серебро", 0, 33400, 0),   # +30,000/t
            "uranium": _q(mid_b, "Station B Orbital", "uranium", "Уран", 0, 8650, 0),     # +8,000/t
            "bauxite": _q(mid_b, "Station B Orbital", "bauxite", "Боксит", 1500, 1400, 50000),  # +1,214/t
            "cobalt": _q(mid_b, "Station B Orbital", "cobalt", "Кобальт", 2500, 2400, 50000),   # +7,000/t (better!)
            "narcotics": _q(mid_b, "Station B Orbital", "narcotics", "Наркотики", 0, 99000, 0, illegal=True),
            "raretea": _q(mid_b, "Station B Orbital", "raretea", "Редкий чай", 0, 99000, 0, rare=True),
        }

        plan, prof = plan_leg_purchases(mkt_a, mkt_b, free_capacity=1232, spendable_credits=100_000_000, max_commodities=3)
        self.assertEqual([(p.commodity, p.quantity) for p in plan], [("gold", 51), ("silver", 610), ("uranium", 571)])
        self.assertEqual(prof, 51 * 40000 + 610 * 30000 + 571 * 8000)

        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(Path(td), route_digest=route.digest)
            ports = VirtualTradeLoopPorts(
                route,
                ship_type="panthermkii",
                cargo_capacity=1232,
                station_markets={mid_a: mkt_a, mid_b: mkt_b},
                cached_markets={mid_a: mkt_a, mid_b: mkt_b},
            )
            # Start docked at A carrying leftover low-price Bauxite (2714 < old 6000 floor) — must sell cleanly!
            ports.cargo_items = {"bauxite": 1232}
            res = TradeLoopEngine(route, store, ports).run()
            self.assertEqual(res.status, "COMPLETED", res.reason)
            self.assertEqual(res.cycles_completed, 1)
            self.assertEqual(ports.cargo_items, {})
            # 1 sell bauxite + 3 buys (gold, silver, uranium) + 3 sells at B + 1 buy cobalt at B + 1 sell cobalt at A = 9 trades
            self.assertEqual(res.trades_committed, 9)
            self.assertGreater(res.gross_trade_profit, 25_000_000)
            # Market opened ONLY once per dock visit (3 visits: A start, B turnaround, A close), NOT once per trade!
            self.assertEqual(ports.market_open_count, 3)
            self.assertEqual(ports.market_close_count, 3)
            self.assertFalse(ports.market_open)

    def test_dynamic_trade_halts_when_cycle_profit_below_floor(self):
        """When combined A->B + B->A projected cycle profit is below min_cycle_profit, engine blocks cleanly."""
        from trade_loop_engine import MarketQuote

        d = example_route_dict()
        d["ship"]["ship_type"] = "panthermkii"
        d["ship"]["cargo_capacity"] = 100
        d["dynamic_trade"] = {
            "enabled": True,
            "min_cycle_profit": 5_000_000,
            "min_leg_profit_per_ton": 1,
            "max_commodities_per_leg": 3,
            "allow_empty_leg_if_cycle_profitable": True,
        }
        route = parse_route_json(json.dumps(d))
        mid_a = route.outbound.origin.market_id
        mid_b = route.outbound.destination.market_id
        mkt_a = {
            "uranium": MarketQuote(mid_a, "A", "uranium", 1000, 900, 5000, 0, {}, "Уран"),
            "bauxite": MarketQuote(mid_a, "A", "bauxite", 0, 1200, 0, 5000, {}, "Боксит"),
        }
        mkt_b = {
            "uranium": MarketQuote(mid_b, "B", "uranium", 0, 1500, 0, 5000, {}, "Уран"),     # +500/t * 100 = 50k
            "bauxite": MarketQuote(mid_b, "B", "bauxite", 1000, 900, 5000, 0, {}, "Боксит"), # +200/t * 100 = 20k
        }
        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(Path(td), route_digest=route.digest)
            ports = VirtualTradeLoopPorts(
                route,
                ship_type="panthermkii",
                cargo_capacity=100,
                station_markets={mid_a: mkt_a, mid_b: mkt_b},
                cached_markets={mid_a: mkt_a, mid_b: mkt_b},
            )
            res = TradeLoopEngine(route, store, ports).run()
            self.assertEqual(res.status, "BLOCKED")
            self.assertIn("cycle_profit_below_floor", res.reason)
            self.assertEqual(res.trades_committed, 0)

    def test_sc_station_align_uses_simultaneous_pitch_yaw_roll(self):
        """In Supercruise open space, _align_compass_in_supercruise holds Pitch + Yaw + Roll simultaneously
        when target is far laterally, and releases all keys cleanly.
        """
        route, _ = self._make_route_and_dest()
        safe_sc = {**self.ARCHIVED_DROP_STATUS, "Flags": FlagsInMainShip | FlagsSupercruise}
        safe_sc.pop("Altitude", None)

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, safe_sc)
            keys = _RecordingKeys()
            keys.keys["RollLeftButton"] = {"key": 60, "mods": []}
            keys.keys["RollRightButton"] = {"key": 61, "mods": []}
            mock_ap = _MockAutopilot(keys)
            step_n = [0]

            def _nav(*a, **kw):
                step_n[0] += 1
                if step_n[0] == 1:
                    return {"z": 0.5, "pit": 25.0, "yaw": 40.0, "confidence": 0.95}
                return {"z": 1.0, "pit": 0.3, "yaw": 0.2, "confidence": 0.95}

            def _tgt(*a, **kw):
                if step_n[0] == 1:
                    return None
                return {"pit": 0.3, "yaw": 0.2, "occ": False, "confidence": 0.95}

            mock_ap.get_nav_offset = _nav
            mock_ap.get_target_offset = _tgt
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            clock = [100.0]

            def _mono():
                clock[0] += 0.25
                return clock[0]

            orig_find, orig_sleep, orig_mono = tla._find_game_window, tla.time.sleep, tla.time.monotonic
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            tla.time.monotonic = _mono
            try:
                ok_al, _ = ports._align_compass_in_supercruise(mock_ap, tolerance_deg=1.2, timeout_s=15.0)
            finally:
                tla._find_game_window, tla.time.sleep, tla.time.monotonic = orig_find, orig_sleep, orig_mono

            self.assertTrue(ok_al)
            # First three key events must ALL be state=1 for PitchUp, YawRight, RollRight simultaneously!
            first_three = [(k, kw.get("state")) for k, kw in keys.sent[:3]]
            self.assertEqual(
                set(first_three),
                {("PitchUpButton", 1), ("YawRightButton", 1), ("RollRightButton", 1)},
                f"expected simultaneous 3-axis press, got {keys.sent}",
            )
            released = {k for k, kw in keys.sent if kw.get("state") == 0}
            self.assertEqual(released, {"PitchUpButton", "YawRightButton", "RollRightButton"})

    def test_market_cache_persists_across_restarts_and_enforces_freshness_ttl(self):
        """Station market cache persists in market_snapshots.json across LiveTradeLoopPorts restarts
        and rejects stale snapshots older than dynamic_trade.market_cache_max_age_s.
        """
        import time
        from trade_loop_engine import MarketQuote

        d = example_route_dict()
        d["dynamic_trade"] = {
            "enabled": True,
            "min_cycle_profit": 2_000_000,
            "min_leg_profit_per_ton": 1,
            "max_commodities_per_leg": 3,
            "allow_empty_leg_if_cycle_profitable": True,
            "market_cache_max_age_s": 1800,
        }
        route = parse_route_json(json.dumps(d))
        dest = route.outbound.destination

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td) / "journal"
            jdir.mkdir()
            cache_path = Path(td) / "market_snapshots.json"
            p1 = LiveTradeLoopPorts(route, journal_dir=jdir, market_cache_path=cache_path)
            try:
                p1._save_station_market_cache(
                    dest.market_id,
                    dest.station,
                    {
                        "uranium": MarketQuote(
                            dest.market_id, dest.station, "uranium", 0, 8800, 0, 5000, {}, "Уран"
                        )
                    },
                )
            finally:
                p1.close()

            # Fresh restart reads cached station market immediately
            p2 = LiveTradeLoopPorts(route, journal_dir=jdir, market_cache_path=cache_path)
            try:
                fresh = p2.get_cached_station_market(dest)
                self.assertIsNotNone(fresh)
                self.assertEqual(fresh["uranium"].sell_price, 8800)

                # Backdate cache beyond TTL -> rejected as stale (returns None)
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                raw[str(dest.market_id)]["updated_wall"] = time.time() - 3600.0
                cache_path.write_text(json.dumps(raw), encoding="utf-8")
                stale = p2.get_cached_station_market(dest)
                self.assertIsNone(stale)
            finally:
                p2.close()

    def test_pre_align_obscured_banner_and_star_clearance_prevent_star_impact(self):
        """Regression for live-20261231-215321:
        1) When 'Цель не в прямой видимости, переместитесь' is ALREADY visible on center screen before align
           and the sky ahead is clear, bypass flies straight out without turning back into the star.
        2) If a star IS ahead during bypass, PitchUpButton clears the star (< 2.5%) BEFORE SetSpeed100.
        """
        from EDAP_data import Flags2SupercruiseAssistActive

        route, dest = self._make_route_and_dest()
        sc_open = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsSupercruise,
            "Flags2": 0,
        }
        sc_open.pop("Altitude", None)

        # Verify 4-band obscured banner detection matches shifted lower band too
        fake_img = np.zeros((1600, 2560, 3), dtype=np.uint8)
        ok_b, txt_b = shr.detect_sc_target_obscured_banner(
            fake_img,
            lambda crops: [
                shr.TextObs("Неопознанный", 0.90),
                shr.TextObs("источник сигнала", 0.80),
                shr.TextObs("", 0.0),
                shr.TextObs("Цель не в прямой видимости, переместитесь", 0.72),
            ][: len(crops)],
        )
        self.assertTrue(ok_b)
        self.assertIn("прямой видимости", txt_b)

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, sc_open)
            jfile = jdir / "Journal.2026-12-31T155102.01.log"
            state = {"star_cov": 45.0, "banner_calls": 0, "align_calls": 0, "ticks": 0}
            clock = [100.0]

            def _mono():
                clock[0] += 0.5
                return clock[0]

            def _sleep(_s):
                state["ticks"] += 1
                if state["align_calls"] >= 1 and state["ticks"] >= 12:
                    ns = {**sc_open, "Flags": FlagsInMainShip, "Flags2": 0}
                    (jdir / "Status.json").write_text(json.dumps(ns), encoding="utf-8")
                    with jfile.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "timestamp": "2026-12-31T18:58:20Z",
                            "event": "SupercruiseDestinationDrop",
                            "Type": dest.station,
                            "Threat": 0,
                            "MarketID": dest.market_id,
                        }) + "\n")
                        fh.write(json.dumps({
                            "timestamp": "2026-12-31T18:58:21Z",
                            "event": "SupercruiseExit",
                            "StarSystem": dest.system,
                            "SystemAddress": dest.system_address,
                            "Body": dest.station,
                            "BodyID": 21,
                            "BodyType": "Station",
                        }) + "\n")

            def _on_key(key_name: str, kwargs: dict):
                if key_name == "PitchUpButton" and kwargs.get("state") == 1:
                    # Pitching up clears the star disk off the windshield!
                    state["star_cov"] = 1.0
                elif key_name == "SetSpeed75":
                    st_sca = {**sc_open, "Flags2": Flags2SupercruiseAssistActive}
                    (jdir / "Status.json").write_text(json.dumps(st_sca), encoding="utf-8")

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)
            mock_ap.is_sun_dead_ahead = lambda _sr: False
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)
            ports._select_station_in_nav_panel = lambda *a, **k: True

            def _align(*a, **k):
                state["align_calls"] += 1
                return True, False

            ports._align_compass_in_supercruise = _align

            orig_find, orig_sleep, orig_mono, orig_banner, orig_star = (
                tla._find_game_window,
                tla.time.sleep,
                tla.time.monotonic,
                shr.detect_sc_target_obscured_banner,
                shr.star_ahead_coverage,
            )

            def _banner(_img, _ocr):
                state["banner_calls"] += 1
                return (True, "Цель не в прямой видимости, переместитесь") if state["banner_calls"] == 1 else (False, "")

            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = _sleep
            tla.time.monotonic = _mono
            shr.detect_sc_target_obscured_banner = _banner
            shr.star_ahead_coverage = lambda _img, center_only=False: state["star_cov"]
            try:
                rcpt = ports.select_and_approach_station(
                    dest, use_sca=True, timeout_s=90, allow_occlusion_bypass=True
                )
            finally:
                tla._find_game_window, tla.time.sleep, tla.time.monotonic = orig_find, orig_sleep, orig_mono
                shr.detect_sc_target_obscured_banner, shr.star_ahead_coverage = orig_banner, orig_star

            self.assertEqual(rcpt.station, dest.station)
            names = [k for k, _ in keys.sent]
            self.assertIn("PitchUpButton", names)
            self.assertIn("SetSpeed100", names)
            # Star MUST be cleared via PitchUpButton BEFORE SetSpeed100 is ever sent!
            self.assertLess(names.index("PitchUpButton"), names.index("SetSpeed100"))
            self.assertLess(state["star_cov"], 2.5)

    def test_live_market_stays_open_uses_relative_cursor_and_resyncs_on_drift(self):
        """Multi-commodity buys in LiveTradeLoopPorts keep Commodities Market open (no goto_commodities_market
        re-entry), track depleted stock rows, navigate by relative delta, and auto-resync once if OCR detects drift.
        """
        from trade_loop_config import CommodityOrder

        route, _ = self._make_route_and_dest()
        origin = route.outbound.origin
        docked_st = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsDocked,
            "GuiFocus": 0,
            "Balance": 100_000_000,
        }
        docked_st.pop("Altitude", None)

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, docked_st)
            (jdir / "Cargo.json").write_text(json.dumps({"Count": 0, "Inventory": []}), encoding="utf-8")
            jfile = jdir / "Journal.2026-12-31T155102.01.log"
            market_items = [
                {"Name": "$aluminium_name;", "Name_Localised": "Алюминий", "Category_Localised": "Металлы", "BuyPrice": 200, "SellPrice": 190, "Stock": 1000, "Demand": 0, "Consumer": False, "Producer": True, "Rare": False},
                {"Name": "$beryllium_name;", "Name_Localised": "Бериллий", "Category_Localised": "Металлы", "BuyPrice": 3980, "SellPrice": 3900, "Stock": 13, "Demand": 0, "Consumer": False, "Producer": True, "Rare": False},
                {"Name": "$gallium_name;", "Name_Localised": "Галлий", "Category_Localised": "Металлы", "BuyPrice": 2500, "SellPrice": 2400, "Stock": 40, "Demand": 0, "Consumer": False, "Producer": True, "Rare": False},
                {"Name": "$gold_name;", "Name_Localised": "Золото", "Category_Localised": "Металлы", "BuyPrice": 4514, "SellPrice": 4450, "Stock": 74, "Demand": 0, "Consumer": False, "Producer": True, "Rare": False},
                {"Name": "$silver_name;", "Name_Localised": "Серебро", "Category_Localised": "Металлы", "BuyPrice": 3452, "SellPrice": 3400, "Stock": 617, "Demand": 0, "Consumer": False, "Producer": True, "Rare": False},
            ]
            (jdir / "Market.json").write_text(
                json.dumps({"MarketID": origin.market_id, "StationName": origin.station, "Items": market_items}, ensure_ascii=False),
                encoding="utf-8",
            )

            state = {
                "goto_calls": 0,
                "select_buy_calls": 0,
                "gui_focus": 0,
                "cargo": 0,
                "bal": 100_000_000,
                "active_item": None,
                "modal_focus": "action",
                "simulate_grey_buy_focus": False,
                "grey_buy_fixed": False,
                "simulate_drift": False,
                "drift_triggered": False,
            }

            def _write_st():
                st = {**docked_st, "GuiFocus": state["gui_focus"], "Balance": state["bal"]}
                (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")
                (jdir / "Cargo.json").write_text(json.dumps({"Count": state["cargo"], "Inventory": []}), encoding="utf-8")

            def _on_key(key_name: str, kwargs: dict):
                if key_name == "UI_Up" and state["simulate_grey_buy_focus"] and state["active_item"] and state["active_item"].get("modal_open"):
                    state["simulate_grey_buy_focus"] = False
                    state["grey_buy_fixed"] = True
                elif key_name == "UI_Back" and kwargs.get("repeat", 1) >= 3:
                    state["gui_focus"] = 0
                    _write_st()
                elif key_name == "UI_Select" and state["active_item"] is not None:
                    # Second UI_Select submits trade (first opens modal)
                    if state["active_item"].get("modal_open"):
                        it = state["active_item"]
                        total = it["qty"] * it["price"]
                        state["cargo"] += it["qty"]
                        state["bal"] -= total
                        _write_st()
                        with jfile.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps({
                                "timestamp": "2026-12-31T20:25:00Z",
                                "event": "MarketBuy",
                                "MarketID": origin.market_id,
                                "Type": it["comm"],
                                "Count": it["qty"],
                                "BuyPrice": it["price"],
                                "TotalCost": total,
                            }) + "\n")
                        it["modal_open"] = False
                    else:
                        state["active_item"]["modal_open"] = True

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)

            class _FakeMarketParser:
                def get_market_data(self):
                    return {"Items": market_items}
                def get_buyable_items(self):
                    return list(market_items)

            class _FakeCM:
                market_parser = _FakeMarketParser()
                def select_buy(self, _k):
                    state["select_buy_calls"] += 1
                    return True

            class _FakeStn:
                commodities_market = _FakeCM()
                def goto_commodities_market(self):
                    state["goto_calls"] += 1
                    state["gui_focus"] = 5
                    _write_st()
                    return True

            mock_ap.stn_svcs_in_ship = _FakeStn()
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            orig_inspect, orig_sleep = shr.inspect_market_modal, tla.time.sleep

            def _fake_inspect(*a, **kw):
                if state["simulate_grey_buy_focus"]:
                    return {"verified": False, "reason": "ambiguous_modal_focus(action=0.00,qty=0.00)", "focus": None, "quantity": None}
                if state["simulate_drift"] and not state["drift_triggered"]:
                    state["drift_triggered"] = True
                    state["active_item"]["modal_open"] = False
                    return {
                        "verified": False,
                        "reason": "modal_identity_mismatch",
                        "focus": None,
                        "quantity": None,
                        "evidence": {"item_match": {"top1": "Алюминий", "top1_score": 100.0}},
                    }
                return {
                    "verified": True,
                    "focus": "action",
                    "quantity": state["active_item"]["qty"],
                    "quantity_max": state["active_item"]["qty"],
                    "unit": state["active_item"]["price"],
                    "total": state["active_item"]["qty"] * state["active_item"]["price"],
                    "reason": "ok",
                }

            shr.inspect_market_modal = _fake_inspect
            tla.time.sleep = lambda _s: None
            try:
                # 1. Buy Gold (row 3, stock 74 -> depleted!) keeping market open
                state["active_item"] = {"comm": "gold", "qty": 74, "price": 4514, "modal_open": False}
                ports.execute_market_trade(
                    endpoint=origin, side="buy",
                    order=CommodityOrder("gold", "Золото", 74, 5000, 10000, 1),
                    quantity=74, expected_unit_price=4514, expected_balance=state["bal"],
                    expected_cargo=state["cargo"], cargo_capacity=1232, wait_timeout_s=5.0,
                    keep_market_open=True,
                )
                self.assertEqual(state["goto_calls"], 1)
                self.assertEqual(state["select_buy_calls"], 1)
                self.assertEqual(state["gui_focus"], 5)
                self.assertIn("gold", ports._market_depleted_buys)
                self.assertEqual(ports._market_cursor_row, 3)

                # 2. Buy Beryllium (row 1, delta=-2) with remembered inactive grey Buy focus -> nudges UI_Up once and succeeds!
                keys.sent.clear()
                state["simulate_grey_buy_focus"] = True
                state["active_item"] = {"comm": "beryllium", "qty": 13, "price": 3980, "modal_open": False}
                ports.execute_market_trade(
                    endpoint=origin, side="buy",
                    order=CommodityOrder("beryllium", "Бериллий", 13, 5000, 10000, 1),
                    quantity=13, expected_unit_price=3980, expected_balance=state["bal"],
                    expected_cargo=state["cargo"], cargo_capacity=1232, wait_timeout_s=5.0,
                    keep_market_open=True,
                )
                self.assertEqual(state["goto_calls"], 1)
                self.assertEqual(state["select_buy_calls"], 1)
                self.assertTrue(state["grey_buy_fixed"])
                up_moves = [kw.get("repeat", 1) for k, kw in keys.sent if k == "UI_Up"]
                self.assertEqual(up_moves, [2, 1])  # delta=-2 to row 1, then 1x UI_Up inside modal!
                self.assertIn("beryllium", ports._market_depleted_buys)

                # 3. Buy Silver (now row 2 after Gold & Beryllium removed) when modal initially opens on
                #    Aluminium (row 0, off by -2) -> closed-loop OCR delta steps +2 rows directly WITHOUT select_buy!
                keys.sent.clear()
                state["simulate_drift"] = True
                state["active_item"] = {"comm": "silver", "qty": 617, "price": 3452, "modal_open": False}
                ports.execute_market_trade(
                    endpoint=origin, side="buy",
                    order=CommodityOrder("silver", "Серебро", 617, 5000, 10000, 1),
                    quantity=617, expected_unit_price=3452, expected_balance=state["bal"],
                    expected_cargo=state["cargo"], cargo_capacity=1232, wait_timeout_s=5.0,
                    keep_market_open=False,
                )
                self.assertEqual(state["goto_calls"], 1)        # still NEVER left Commodities Market!
                self.assertEqual(state["select_buy_calls"], 1)  # corrected directly via OCR delta (+2 rows)!
                down_moves = [kw.get("repeat", 1) for k, kw in keys.sent if k == "UI_Down"]
                self.assertIn(2, down_moves)
                self.assertTrue(state["drift_triggered"])
                self.assertEqual(state["gui_focus"], 0)         # closed cleanly at the end
            finally:
                shr.inspect_market_modal, tla.time.sleep = orig_inspect, orig_sleep

    def test_market_modal_accepts_eurostile_ll_to_m_ocr_ligature_and_rejects_wrong_item(self):
        """Regression for live-20261231-233214: Elite Eurostile 'лл' read as 'м' ('Галлий' -> 'Гамий',
        'Бериллий' -> 'Беримий', 'Палладий' -> 'Памадий') verifies cleanly while unrelated items still fail.
        """
        img = np.zeros((1600, 2560, 3), dtype=np.uint8)
        _, prof = shr.get_ship_hud_profile("panthermkii")
        mm = prof["market_modal"]
        # Paint orange focus on quantity boxes (qty_focused=True, action_focused=False)
        for key in ("qty_fill_a", "qty_fill_b"):
            l, t, r, b = mm[key]
            img[t:b, l:r] = (0, 140, 255)

        def _make_batch(item_text: str):
            return lambda _crops: [
                shr.TextObs("Jerry Garcia - Bob Weir", 0.99),
                shr.TextObs("Купить товар", 0.99),
                shr.TextObs(item_text, 0.90),
                shr.TextObs("0/40", 0.98),
                shr.TextObs("0 КР.", 0.85),
                shr.TextObs("За единицу: 2 496 КР.", 0.93),
                shr.TextObs("317 560 912 КР.", 0.97),
                shr.TextObs("704/1232", 1.0),
                shr.TextObs("Купить", 0.98),
            ]

        for expected, ocr_txt in (("Галлий", "Гамий"), ("Бериллий", "Беримий"), ("Палладий", "Памадий")):
            obs = shr.inspect_market_modal(
                img,
                _make_batch(ocr_txt),
                ship_type="panthermkii",
                side="buy",
                expected_station="Jerry Garcia - Bob Weir",
                expected_commodity_label=expected,
                expected_unit_price=2496,
                expected_balance=317_560_912,
                expected_cargo_count=704,
                cargo_capacity=1232,
            )
            self.assertTrue(obs["verified"], f"{expected}/{ocr_txt}: {obs}")

        bad = shr.inspect_market_modal(
            img,
            _make_batch("Индий"),
            ship_type="panthermkii",
            side="buy",
            expected_station="Jerry Garcia - Bob Weir",
            expected_commodity_label="Галлий",
            expected_unit_price=2496,
            expected_balance=317_560_912,
            expected_cargo_count=704,
            cargo_capacity=1232,
        )
        self.assertFalse(bad["verified"])
        self.assertEqual(bad["reason"], "modal_identity_mismatch")

    def test_verify_commodity_ocr_top1_margin_and_length_thresholds(self):
        """Full-dictionary Top-1 + Margin classification accepts noisy long names and Eurostile ligatures
        while strictly rejecting confusable short names, low margins, low scores, and low confidence.
        """
        vocab = [
            "Чай", "Кофе", "Галлий", "Таллий", "Палладий", "Бериллий", "Индий",
            "Очистители воды", "Средство очистки почвы", "Сверхпроводники",
            "Сплав титановый", "Сплав титанов",
        ]
        # 1. Long label with multiple OCR typos + homoglyphs ('0' -> 'о', Latin 'e'/'c'/'o') passes with big margin
        ok, why, dbg = shr.verify_commodity_ocr("Oчиcтигeли в0ды", 0.88, "Очистители воды", vocab)
        self.assertTrue(ok, (why, dbg))
        self.assertEqual(why, "fuzzy_verified")
        self.assertGreaterEqual(dbg["margin"], 25.0)

        # 2. Eurostile ligature ('лл' -> 'м') hits exact normalized fast-path
        ok_l, why_l, _ = shr.verify_commodity_ocr("Гамий", 0.90, "Галлий", vocab)
        self.assertTrue(ok_l)
        self.assertEqual(why_l, "exact_normalized")

        # 3. Short confusable commodity ('Таллий' read when expecting 'Галлий') -> rejected (Top-1 is Таллий)
        ok_c, why_c, dbg_c = shr.verify_commodity_ocr("Таллий", 0.95, "Галлий", vocab)
        self.assertFalse(ok_c)
        self.assertEqual(why_c, "modal_identity_mismatch")
        self.assertEqual(dbg_c["top1"], "Таллий")

        # 4. Short name with 1 typo ('Чий' for 'Чай') fails length-adaptive score threshold (66.7 < 90.0)
        ok_s, why_s, _ = shr.verify_commodity_ocr("Чий", 0.90, "Чай", vocab)
        self.assertFalse(ok_s)
        self.assertEqual(why_s, "fuzzy_score_too_low")

        # 5. Ambiguous pair where expected is Top-1 but margin < 10 -> rejected (fuzzy_ambiguous_margin)
        ok_m, why_m, dbg_m = shr.verify_commodity_ocr("Сплав титановы", 0.90, "Сплав титановый", vocab)
        self.assertFalse(ok_m, dbg_m)
        self.assertEqual(why_m, "fuzzy_ambiguous_margin")

        # 6. Low OCR confidence -> rejected immediately
        ok_lc, why_lc, _ = shr.verify_commodity_ocr("Галлий", 0.55, "Галлий", vocab)
        self.assertFalse(ok_lc)
        self.assertEqual(why_lc, "low_ocr_confidence")

        # 7. Duplicate entries in all_known_labels must NOT collapse margin to 0
        ok_dup, why_dup, dbg_dup = shr.verify_commodity_ocr(
            "Очистигели воды", 0.90, "Очистители воды", vocab + ["Очистители воды"]
        )
        self.assertTrue(ok_dup, (why_dup, dbg_dup))
        self.assertGreaterEqual(dbg_dup["margin"], 25.0)

    def test_unified_ui_labels_station_peers_service_and_banners_ocr(self):
        """Top-1 + Margin and homoglyph normalization apply cleanly to UI buttons/tabs,
        station names against Nav Panel peer rows, service tooltips, and HUD warning banners.
        """
        # 1. Closed UI button/tab dictionaries tolerate homoglyphs ('A'/'0'/'c') without confusing actions
        ok_s, _, _ = shr.verify_ui_label_ocr("Службы к0смоп0рта", 0.90, shr.RU_QUICK_SERVICES, shr._UI_QUICK_MENU_LABELS)
        self.assertTrue(ok_s)
        ok_a, _, _ = shr.verify_ui_label_ocr("Aвтозапуcк", 0.90, shr.RU_QUICK_AUTOLAUNCH, shr._UI_QUICK_MENU_LABELS)
        self.assertTrue(ok_a)
        # Never confuse 'Купить' vs 'Продать'
        ok_wrong, _, _ = shr.verify_ui_label_ocr("Продать", 0.95, "Купить", shr._UI_MARKET_ACTIONS)
        self.assertFalse(ok_wrong)

        # 2. Service tooltip with Latin/digit homoglyphs ('Д0зaпрaвкa', 'П0лн0стью 0трем0нтир0ван0') parses exact integer cost strictly
        svc = shr.parse_service_tooltip("refuel", "Д0зaпрaвкa | 1 250 КР.", 0.90)
        self.assertTrue(svc["recognized"])
        self.assertTrue(svc["needed"])
        self.assertEqual(svc["cost"], 1250)
        svc_full = shr.parse_service_tooltip("repair", "П0лн0стью 0трем0нтир0ван0", 0.90)
        self.assertTrue(svc_full["recognized"])
        self.assertTrue(svc_full["already_full"])

        # 3. Nav Panel station matching against peer rows accepts minor OCR typo on target while rejecting close sibling
        peers = ("Tascheter Sector MS-T a3-2 1", "Jerry Garcia - Bob Weir", "Port Saint Maur", "Port Saint Clair")
        self.assertTrue(shr.match_nav_station_name("lerry Garcia - Bob Weir", 0.90, "Jerry Garcia - Bob Weir", peer_labels=peers))
        self.assertTrue(shr.match_nav_station_name("Port Saint Maur", 0.95, "Port Saint Maur", peer_labels=peers))
        # Confusing sibling 'Port Saint Clair' must NOT match 'Port Saint Maur'
        self.assertFalse(shr.match_nav_station_name("Port Saint Clair", 0.95, "Port Saint Maur", peer_labels=peers))

        # 4. Warning banner with Latin homoglyphs ('Цeль не в прямoй видuмости') still detected
        blank = np.zeros((1600, 2560, 3), dtype=np.uint8)
        ok_bn, _ = shr.detect_sc_target_obscured_banner(
            blank, lambda crops: [shr.TextObs("Цeль не в прям0й видuм0сти, пeремeститеcь", 0.80)] * len(crops)
        )
        self.assertTrue(ok_bn)

        # 5. Inside-station banner ('Покинуть станцию - 4:03') detected to prevent premature SetSpeed75 in airlock
        ok_in, _ = shr.detect_inside_station_or_adc_banner(
            blank, lambda crops: [shr.TextObs("Покину станиию-403", 0.72)] * len(crops)
        )
        self.assertTrue(ok_in)
        ok_out, _ = shr.detect_inside_station_or_adc_banner(
            blank, lambda crops: [shr.TextObs("", 0.0)] * len(crops)
        )
        self.assertFalse(ok_out)

    def test_undock_waits_through_starport_music_and_inside_banner_before_masslock_thrust(self):
        """Regression for live-20270101-000426: during an airlock traffic queue (>50s) when Music
        switches DockingComputer -> Starport or 'Покинуть станцию' banner is visible, request_undock_and_clear
        must NOT fire SetSpeed75 until Music transitions to NoTrack and the inside-station banner clears.
        """
        route, _ = self._make_route_and_dest()
        origin = route.outbound.origin
        docked_st = {**self.ARCHIVED_DROP_STATUS, "Flags": FlagsInMainShip | FlagsDocked}
        docked_st.pop("Altitude", None)

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, docked_st)
            jfile = jdir / "Journal.2026-12-31T155102.01.log"
            state = {"tick": 0, "inside_banner": True, "clear_called": False}
            clock = [100.0]

            def _mono():
                clock[0] += 4.0
                return clock[0]

            def _on_key(key_name: str, _kw: dict):
                if key_name == "UI_Select":
                    # Undock starts inside station (mass-locked, gear retracted, DockingComputer music)
                    und_st = {**docked_st, "Flags": FlagsInMainShip | FlagsFsdMassLocked}
                    (jdir / "Status.json").write_text(json.dumps(und_st), encoding="utf-8")
                    with jfile.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"timestamp": "2026-12-31T21:05:41Z", "event": "Undocked", "StationName": origin.station, "MarketID": origin.market_id}) + "\n")
                        fh.write(json.dumps({"timestamp": "2026-12-31T21:05:41Z", "event": "Music", "MusicTrack": "DockingComputer"}) + "\n")

            def _sleep(_s):
                state["tick"] += 1
                if state["tick"] == 5:
                    # 20+s later: Music switches to Starport while STILL in airlock (must NOT trigger _clear_mass_lock!)
                    with jfile.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"timestamp": "2026-12-31T21:06:31Z", "event": "Music", "MusicTrack": "Starport"}) + "\n")
                elif state["tick"] == 16:
                    # >60s later: ADC finishes directly with NoTrack (without needing a second DockingComputer event!)
                    # even while inside_banner briefly lingers for 2 ticks, then clears!
                    with jfile.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"timestamp": "2026-12-31T21:07:35Z", "event": "Music", "MusicTrack": "NoTrack"}) + "\n")
                elif state["tick"] == 20:
                    # Inside banner disappears after exiting slot; no further Music event fires!
                    state["inside_banner"] = False

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

            def _fake_clear(ap_arg, **kw):
                self.assertFalse(state["inside_banner"], "_clear_mass_lock fired while still inside station!")
                self.assertGreaterEqual(state["tick"], 20, "_clear_mass_lock fired prematurely before NoTrack!")
                state["clear_called"] = True
                free_st = {**docked_st, "Flags": FlagsInMainShip}
                (jdir / "Status.json").write_text(json.dumps(free_st), encoding="utf-8")
                return read_live_game_snapshot(jdir, require_fresh_status=False)

            ports._clear_mass_lock = _fake_clear

            orig_qm, orig_in, orig_sleep, orig_mono = (
                shr.inspect_quick_menu,
                shr.detect_inside_station_or_adc_banner,
                tla.time.sleep,
                tla.time.monotonic,
            )
            shr.inspect_quick_menu = lambda *a, **k: {"verified": True, "selected_row": 1, "reason": "ok"}
            shr.detect_inside_station_or_adc_banner = lambda *a, **k: (state["inside_banner"], "Покинуть станцию" if state["inside_banner"] else "")
            tla.time.sleep = _sleep
            tla.time.monotonic = _mono
            try:
                rcpt = ports.request_undock_and_clear(origin, queue_timeout_s=240)
            finally:
                shr.inspect_quick_menu, shr.detect_inside_station_or_adc_banner, tla.time.sleep, tla.time.monotonic = (
                    orig_qm, orig_in, orig_sleep, orig_mono
                )

            self.assertTrue(state["clear_called"])
            self.assertEqual(rcpt.station, origin.station)

    def test_video_recorder_tracks_held_and_recent_keys_and_writes_key_log(self):
        """GameSessionRecorder overlays live HOLD / recent keys on frames and writes keys.log."""
        from trade_loop_recorder import GameSessionRecorder

        with tempfile.TemporaryDirectory() as td:
            out_mp4 = Path(td) / "session.mp4"
            key_log = Path(td) / "keys.log"
            rec = GameSessionRecorder(out_mp4, fps=4.0, max_width=640, key_log_path=key_log)
            line0, held0 = rec._current_key_overlay()
            self.assertFalse(held0)
            self.assertIn("idle", line0)

            rec.record_key_event("down", "PitchUpButton", "Key_F4")
            rec.record_key_event("down", "RollRightButton", "Key_F3")
            line1, held1 = rec._current_key_overlay()
            self.assertTrue(held1)
            self.assertIn("HOLD:", line1)
            self.assertIn("PitchUp[F4]", line1)
            self.assertIn("RollRight[F3]", line1)

            rec.record_key_event("up", "PitchUpButton", "Key_F4")
            rec.record_key_event("release_all", "")
            rec.record_key_event("tap_down", "UI_Down", "Key_S", hold=0.04, repeat=21)
            rec.record_key_event("tap_up", "UI_Down", "Key_S", hold=0.04, repeat=21)
            line2, held2 = rec._current_key_overlay()
            self.assertFalse(held2)
            self.assertIn("UI_Down[S]x21", line2)

            frame = rec._prepare_frame(np.zeros((400, 640, 3), dtype=np.uint8), (640, 400))
            self.assertEqual(frame.shape, (400, 640, 3))
            self.assertTrue(key_log.is_file())
            txt = key_log.read_text(encoding="utf-8")
            self.assertIn("PitchUp[F4]", txt)
            self.assertIn("UI_Down[S]x21", txt)

    def test_market_modal_item_2x_fallback_and_exact_match_min_conf(self):
        """Regression for live-20270101-010128: exact normalized commodity ('Рутил', conf=0.596)
        runs 2x upscale re-OCR fallback and passes at exact_min_conf=0.55 when all other modal
        fields are strictly valid, while fuzzy matches stay strictly gated at min_conf=0.70.
        """
        vocab = ["Рутил", "Очистители воды", "Индий", "Галлий", "Таллий"]
        # 1. verify_commodity_ocr honors exact_min_conf ONLY for exact_normalized, never fuzzy
        ok_exact, why_exact, _ = shr.verify_commodity_ocr("Рутил", 0.596, "Рутил", vocab, exact_min_conf=0.55)
        self.assertTrue(ok_exact)
        self.assertEqual(why_exact, "exact_normalized")

        ok_too_low, why_too_low, _ = shr.verify_commodity_ocr("Рутил", 0.54, "Рутил", vocab, exact_min_conf=0.55)
        self.assertFalse(ok_too_low)
        self.assertEqual(why_too_low, "low_ocr_confidence")

        ok_fuzzy_low, why_fuzzy_low, _ = shr.verify_commodity_ocr(
            "Очистигели воды", 0.65, "Очистители воды", vocab, exact_min_conf=0.55
        )
        self.assertFalse(ok_fuzzy_low)
        self.assertEqual(why_fuzzy_low, "low_ocr_confidence")

        # 2. inspect_market_modal runs 2x fallback when item conf < 0.70 and verifies cleanly
        img = np.zeros((1600, 2560, 3), dtype=np.uint8)
        _, prof = shr.get_ship_hud_profile("panthermkii")
        mm = prof["market_modal"]
        for key in ("qty_fill_a", "qty_fill_b"):
            l, t, r, b = mm[key]
            img[t:b, l:r] = (0, 140, 255)

        calls = []

        def _make_batch(first_obs: shr.TextObs, alt_obs: shr.TextObs, *, unit_text: str = "За единицу: 1 597 КР."):
            def _batch(crops):
                calls.append([c.shape for c in crops])
                if len(crops) == 1:
                    return [alt_obs]
                return [
                    shr.TextObs("Port Saint Maur", 0.97),
                    shr.TextObs("Купить товар", 1.0),
                    first_obs,
                    shr.TextObs("0/1232", 0.99),
                    shr.TextObs("0 КР.", 0.88),
                    shr.TextObs(unit_text, 0.97),
                    shr.TextObs("195 145 441 КР.", 0.96),
                    shr.TextObs("0/1232", 0.97),
                    shr.TextObs("Купить", 0.99),
                ]
            return _batch

        # Exact 'Рутил' at 0.596 -> 2x fallback yields 0.631 -> verified=True, item_alt recorded
        obs = shr.inspect_market_modal(
            img,
            _make_batch(shr.TextObs("Рутил", 0.596), shr.TextObs("Рутил", 0.631)),
            ship_type="panthermkii",
            side="buy",
            expected_station="Port Saint Maur",
            expected_commodity_label="Рутил",
            expected_unit_price=1597,
            expected_balance=195_145_441,
            expected_cargo_count=0,
            cargo_capacity=1232,
            all_commodity_labels=vocab,
        )
        self.assertTrue(obs["verified"], obs)
        self.assertEqual(obs["evidence"]["item"]["confidence"], 0.631)
        self.assertEqual(obs["evidence"]["item_alt"]["confidence"], 0.631)
        # Verify the 2x fallback crop actually doubled dimensions (without horizontal clipping)
        self.assertEqual(len(calls), 2)
        orig_h, orig_w = calls[0][2][:2]
        alt_h, alt_w = calls[1][0][:2]
        self.assertEqual((alt_h, alt_w), (orig_h * 2, orig_w * 2))

        # 1x below 0.55 recovers cleanly via 2x upscale fallback
        obs_rec = shr.inspect_market_modal(
            img,
            _make_batch(shr.TextObs("Рутил", 0.51), shr.TextObs("Рутил", 0.61)),
            ship_type="panthermkii",
            side="buy",
            expected_station="Port Saint Maur",
            expected_commodity_label="Рутил",
            expected_unit_price=1597,
            expected_balance=195_145_441,
            expected_cargo_count=0,
            cargo_capacity=1232,
            all_commodity_labels=vocab,
        )
        self.assertTrue(obs_rec["verified"], obs_rec)

        # Fuzzy match below 0.70 on both 1x and 2x stays rejected as low_ocr_confidence
        obs_fuzzy_fail = shr.inspect_market_modal(
            img,
            _make_batch(shr.TextObs("Очистигели воды", 0.62), shr.TextObs("Очистигели воды", 0.66)),
            ship_type="panthermkii",
            side="buy",
            expected_station="Port Saint Maur",
            expected_commodity_label="Очистители воды",
            expected_unit_price=1597,
            expected_balance=195_145_441,
            expected_cargo_count=0,
            cargo_capacity=1232,
            all_commodity_labels=vocab,
        )
        self.assertFalse(obs_fuzzy_fail["verified"])
        self.assertEqual(obs_fuzzy_fail["reason"], "low_ocr_confidence")

        # Invalid numeric field (wrong unit price) still fails even when exact 'Рутил' passes
        obs_bad_unit = shr.inspect_market_modal(
            img,
            _make_batch(shr.TextObs("Рутил", 0.596), shr.TextObs("Рутил", 0.631), unit_text="За единицу: 9 999 КР."),
            ship_type="panthermkii",
            side="buy",
            expected_station="Port Saint Maur",
            expected_commodity_label="Рутил",
            expected_unit_price=1597,
            expected_balance=195_145_441,
            expected_cargo_count=0,
            cargo_capacity=1232,
            all_commodity_labels=vocab,
        )
        self.assertFalse(obs_bad_unit["verified"])
        self.assertIn("modal_numeric_mismatch", obs_bad_unit["reason"])

    def test_edjournal_undocked_location_event_does_not_raise_station_name_keyerror(self):
        """Undocked Location journal events omit StationName/StationType/MarketID and must not print KeyError."""
        import contextlib
        import io
        from EDJournal import EDJournal, StationType

        jn = EDJournal.__new__(EDJournal)
        jn.ship = {
            "time": 0,
            "status": "in_space",
            "type": "panthermkii",
            "location": None,
            "cur_star_system": "",
            "cur_station": "Old Station",
            "cur_station_type": "Coriolis",
            "StationServices": ["commodities"],
            "exp_station_type": StationType.Starport,
            "MarketID": 12345,
            "fuel_level": 128.0,
            "fuel_capacity": 128.0,
            "fuel_percent": 100,
            "is_scooping": False,
        }
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            jn.parse_line({
                "timestamp": "2027-01-01T00:00:00Z",
                "event": "Location",
                "Docked": False,
                "StarSystem": "Tascheter Sector MS-T a3-2",
                "SystemAddress": 40550396742424,
            })
        self.assertEqual(buf.getvalue(), "")
        self.assertEqual(jn.ship["cur_star_system"], "Tascheter Sector MS-T a3-2")
        self.assertEqual(jn.ship["cur_station"], "")
        self.assertEqual(jn.ship["cur_station_type"], "")
        self.assertEqual(jn.ship["exp_station_type"], StationType.Unknown)
        self.assertIsNone(jn.ship["MarketID"])
        self.assertEqual(jn.ship["status"], "in_space")

    def test_sc_obscured_banner_fuzzy_and_dashed_reticle_bypass_fallback(self):
        """Regression for live-20270101-011059:
        1) Garbled center banner 'Цельнев прмойвиимости, ерместтсь' matches via rapidfuzz while
           normal SCA banner 'Помощь в гиперкрейсерском режиме' never false-triggers.
        2) In SC approach loop, when Flags2SupercruiseAssistActive drops and YOLO reports dashed
           target reticle (occ=True) on 2 checks, planet bypass triggers even if banner OCR misses.
        """
        from EDAP_data import Flags2SupercruiseAssistActive

        blank = np.zeros((1600, 2560, 3), dtype=np.uint8)
        ok_garbled, txt_garbled = shr.detect_sc_target_obscured_banner(
            blank,
            lambda crops: [shr.TextObs("Цельнев прмойвиимости, ерместтсь", 0.62)] + [shr.TextObs("", 0.0)] * (len(crops) - 1),
        )
        self.assertTrue(ok_garbled, txt_garbled)

        ok_sca, _ = shr.detect_sc_target_obscured_banner(
            blank,
            lambda crops: [shr.TextObs("Помощь в гиперкрейсерском режиме", 0.99)] + [shr.TextObs("", 0.0)] * (len(crops) - 1),
        )
        self.assertFalse(ok_sca)

        ok_dis, _ = shr.detect_sc_target_obscured_banner(
            blank,
            lambda crops: [shr.TextObs("Безопасный выход готов", 0.98)] + [shr.TextObs("", 0.0)] * (len(crops) - 1),
        )
        self.assertFalse(ok_dis)

        route, dest = self._make_route_and_dest()
        sc_sca = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsSupercruise,
            "Flags2": Flags2SupercruiseAssistActive,
        }
        sc_sca.pop("Altitude", None)

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, sc_sca)
            jfile = jdir / "Journal.2026-12-31T155102.01.log"
            state = {"ticks": 0, "bypass_pitched": False, "realigned": False, "exited": False}
            clock = [100.0]

            def _mono():
                clock[0] += 0.45
                return clock[0]

            def _sleep(_dt):
                state["ticks"] += 1
                if state["ticks"] == 2:
                    # Native SCA drops when planet starts blocking station
                    st_drop_sca = {**sc_sca, "Flags2": 0}
                    (jdir / "Status.json").write_text(json.dumps(st_drop_sca), encoding="utf-8")
                if state["realigned"] and not state["exited"]:
                    state["exited"] = True
                    st_normal = {**sc_sca, "Flags": FlagsInMainShip, "Flags2": 0}
                    (jdir / "Status.json").write_text(json.dumps(st_normal), encoding="utf-8")
                    with jfile.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "timestamp": "2027-01-01T01:17:00Z",
                            "event": "SupercruiseDestinationDrop",
                            "Type": dest.station,
                            "Threat": 0,
                            "MarketID": dest.market_id,
                        }) + "\n")
                        fh.write(json.dumps({
                            "timestamp": "2027-01-01T01:17:01Z",
                            "event": "SupercruiseExit",
                            "StarSystem": dest.system,
                            "SystemAddress": dest.system_address,
                            "Body": dest.station,
                            "BodyID": 21,
                            "BodyType": "Station",
                        }) + "\n")

            def _on_key(key_name: str, kwargs: dict):
                if key_name == "PitchUpButton":
                    state["bypass_pitched"] = True

            def _align(*a, **k):
                if state["bypass_pitched"]:
                    state["realigned"] = True
                return True, False

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)
            mock_ap.is_sun_dead_ahead = lambda _sr: False
            mock_ap.get_target_offset = lambda *a, **k: {"pit": 0.2, "yaw": -0.1, "occ": not state["bypass_pitched"]}
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)
            ports._select_station_in_nav_panel = lambda *a, **k: True
            ports._align_compass_in_supercruise = _align
            ports._capture_bgr = lambda: (blank, 0.0)
            ports._hold_key_guarded = lambda ap_obj, key_name, dur, **kw: _on_key(key_name, {"hold": dur})

            orig_find, orig_sleep, orig_mono, orig_obs, orig_dis = (
                tla._find_game_window,
                tla.time.sleep,
                tla.time.monotonic,
                shr.detect_sc_target_obscured_banner,
                shr.detect_sc_disengage_banner,
            )
            tla._find_game_window = lambda: (1234, True)
            tla.time.sleep = _sleep
            tla.time.monotonic = _mono
            # Banner OCR intentionally returns False to prove dashed-reticle fallback triggers bypass!
            shr.detect_sc_target_obscured_banner = lambda *a, **k: (False, "")
            shr.detect_sc_disengage_banner = lambda *a, **k: (False, "")
            try:
                rcpt = ports.select_and_approach_station(
                    dest, use_sca=True, timeout_s=60, allow_occlusion_bypass=True
                )
            finally:
                tla._find_game_window, tla.time.sleep, tla.time.monotonic = orig_find, orig_sleep, orig_mono
                shr.detect_sc_target_obscured_banner, shr.detect_sc_disengage_banner = orig_obs, orig_dis

            self.assertTrue(state["bypass_pitched"], "Expected planet bypass via dashed target reticle fallback")
            self.assertEqual(rcpt.station, dest.station)

    def test_market_sell_retries_dropped_submit_only_when_modal_unchanged(self):
        """Regression for live-20270101-014344:
        1) When Frontier silently drops the first UI_Select submit (button flashes white then stays open
           with unchanged cargo/balance and no MarketSell receipt), execute_market_trade proves all 4
           invariants and safely sends ONE retry UI_Select.
        2) When the modal already closed (slow server processing first click), execute_market_trade must
           NOT send a duplicate UI_Select and simply waits for the delayed journal receipt.
        """
        from trade_loop_config import CommodityOrder

        route, _ = self._make_route_and_dest()
        origin = route.outbound.origin
        market_items = [
            {"Name": "$indium_name;", "Name_Localised": "Индий", "Stock": 0, "BuyPrice": 0, "SellPrice": 21969, "Demand": 1, "Consumer": True, "Producer": False},
        ]

        def _run_case(*, drop_first_submit: bool):
            with tempfile.TemporaryDirectory() as td:
                jdir = Path(td)
                state = {"bal": 256_579_779, "cargo": 192, "gui_focus": 5, "modal_open": False, "submit_clicks": 0, "wait_calls": 0}
                jfile = jdir / "Journal.2026-12-31T155102.01.log"

                def _write_st():
                    st = {
                        **self.ARCHIVED_DROP_STATUS,
                        "Flags": FlagsInMainShip | FlagsDocked,
                        "GuiFocus": state["gui_focus"],
                        "Balance": state["bal"],
                        "Cargo": float(state["cargo"]),
                        "Fuel": {"FuelMain": 128.0, "FuelReservoir": 0.5},
                    }
                    (jdir / "Status.json").write_text(json.dumps(st), encoding="utf-8")
                    (jdir / "Cargo.json").write_text(
                        json.dumps({"Count": state["cargo"], "Inventory": [{"Name": "indium", "Count": 86}]}),
                        encoding="utf-8",
                    )

                self._write_offline_session(
                    jdir,
                    {**self.ARCHIVED_DROP_STATUS, "Flags": FlagsInMainShip | FlagsDocked, "GuiFocus": 5, "Balance": state["bal"], "Cargo": float(state["cargo"])},
                )
                _write_st()

                def _commit_sale():
                    total = 86 * 21969
                    state["bal"] += total
                    state["cargo"] -= 86
                    state["modal_open"] = False
                    _write_st()
                    with jfile.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "timestamp": "2027-01-01T02:13:33Z",
                            "event": "MarketSell",
                            "MarketID": origin.market_id,
                            "Type": "indium",
                            "Count": 86,
                            "SellPrice": 21969,
                            "TotalSale": total,
                        }) + "\n")

                def _on_key(key_name: str, _kw: dict):
                    if key_name == "UI_Select":
                        if not state["modal_open"]:
                            state["modal_open"] = True
                        else:
                            state["submit_clicks"] += 1
                            if drop_first_submit:
                                # First click silently dropped by server; second click succeeds!
                                if state["submit_clicks"] >= 2:
                                    _commit_sale()
                            else:
                                # Slow server: modal closes immediately on click 1, receipt arrives on 2nd wait!
                                state["modal_open"] = False

                keys = _RecordingKeys(on_send=_on_key)
                mock_ap = _MockAutopilot(keys)

                class _FakeMarketParser:
                    def get_market_data(self):
                        return {"Items": market_items}
                    def get_sellable_items(self, *_a):
                        return list(market_items)

                class _FakeCM:
                    market_parser = _FakeMarketParser()
                    def select_sell(self, _k):
                        return True

                class _FakeStn:
                    commodities_market = _FakeCM()
                    def goto_commodities_market(self):
                        state["gui_focus"] = 5
                        _write_st()
                        return True

                mock_ap.stn_svcs_in_ship = _FakeStn()
                ports = self._build_mock_live_ports(jdir, route, mock_ap)
                ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)

                orig_wait = ports._wait_journal_event

                def _wrapped_wait(baseline_cursor, event_names, timeout_s):
                    state["wait_calls"] += 1
                    if not drop_first_submit and state["wait_calls"] == 1:
                        # Simulate first wait timing out while slow server is still processing
                        raise LoopHalt(f"journal_timeout_waiting_for_{event_names}", status="UNCERTAIN_NEEDS_REVIEW")
                    if not drop_first_submit and state["wait_calls"] == 2:
                        _commit_sale()
                    return orig_wait(baseline_cursor, event_names, timeout_s=min(timeout_s, 0.4))

                ports._wait_journal_event = _wrapped_wait

                orig_inspect, orig_sleep = shr.inspect_market_modal, tla.time.sleep

                def _fake_inspect(*a, **kw):
                    if not state["modal_open"]:
                        return {"verified": False, "reason": "ambiguous_modal_focus", "focus": None, "quantity": None}
                    return {
                        "verified": True,
                        "focus": "action",
                        "quantity": 86,
                        "quantity_max": 86,
                        "unit": 21969,
                        "total": 86 * 21969,
                        "reason": "ok",
                    }

                shr.inspect_market_modal = _fake_inspect
                tla.time.sleep = lambda _s: None
                try:
                    rcpt = ports.execute_market_trade(
                        endpoint=origin, side="sell",
                        order=CommodityOrder("indium", "Индий", 86, 5000, 10000, 1),
                        quantity=86, expected_unit_price=21969, expected_balance=256_579_779,
                        expected_cargo=192, cargo_capacity=1232, wait_timeout_s=20.0,
                        keep_market_open=True,
                    )
                finally:
                    shr.inspect_market_modal, tla.time.sleep = orig_inspect, orig_sleep
                return rcpt, state

        # Case 1: Dropped first submit with modal still open -> safely retries ONCE (2 total submit clicks)
        rcpt1, st1 = _run_case(drop_first_submit=True)
        self.assertEqual(rcpt1.quantity, 86)
        self.assertEqual(st1["submit_clicks"], 2)

        # Case 2: Slow server with modal already closed -> NO duplicate click (1 total submit click)
        rcpt2, st2 = _run_case(drop_first_submit=False)
        self.assertEqual(rcpt2.quantity, 86)
        self.assertEqual(st2["submit_clicks"], 1)

    def test_occluded_jump_unconfirmed_forward_target_triggers_supercruise_bypass_and_jumps(self):
        self._exercise_obscured_jump(False)

    def test_disagreeing_target_needs_dashed_ring_and_realign_before_jump(self):
        self._exercise_obscured_jump(True)

    def _exercise_obscured_jump(self, disagreement):
        """Regression for live-20270101-022600: when a planet blocks the hyperspace target so
        realtime_align aborts with unconfirmed_forward_target while compass is dead-center,
        align_and_jump probes FSD -> detects obscured target -> runs Supercruise planet bypass -> jumps.
        """
        from types import SimpleNamespace
        from EDAP_data import FlagsFsdJump

        route, _ = self._make_route_and_dest()
        target_sys = route.outbound.destination.system
        ns_clear = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip,
            "Flags2": 0,
            "GuiFocus": 0,
            "Destination": {"System": route.outbound.destination.system_address, "Body": 0, "Name": target_sys},
        }
        ns_clear.pop("Altitude", None)

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, ns_clear)
            jfile = jdir / "Journal.2026-12-31T155102.01.log"
            state = {"align_calls": 0, "bypass_calls": 0, "fsd_presses": 0}
            clock = [100.0]

            def _mono():
                clock[0] += 0.4
                return clock[0]

            def _on_key(key_name: str, _kw: dict):
                if key_name == "HyperSuperCombination":
                    state["fsd_presses"] += 1
                    if state["bypass_calls"] >= 1:
                        st_jmp = {**ns_clear, "Flags": FlagsInMainShip | FlagsSupercruise | FlagsFsdJump}
                        (jdir / "Status.json").write_text(json.dumps(st_jmp), encoding="utf-8")
                        with jfile.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps({
                                "timestamp": "2027-01-01T02:30:30Z",
                                "event": "FSDJump",
                                "StarSystem": target_sys,
                                "SystemAddress": route.outbound.destination.system_address,
                                "FuelUsed": 3.81,
                                "FuelLevel": 124.19,
                            }) + "\n")

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)

            def _rt_align(_sr):
                state["align_calls"] += 1
                if state["align_calls"] == 1:
                    # Target behind dark planet: compass dead-center, weak/missing dashed HUD reticle
                    mock_ap._rt_last_abort = (
                        clock[0],
                        "compass_target_disagreement" if disagreement else "unconfirmed_forward_target",
                        SimpleNamespace(pitch=0.6, yaw=-0.6, confidence=0.90, behind=False),
                        None,
                    )
                    return False
                mock_ap._rt_last_alignment = (
                    clock[0], None, SimpleNamespace(behind=False), SimpleNamespace(occluded=False)
                )
                return True

            mock_ap.realtime_align = _rt_align
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)
            ports._capture_bgr = lambda: (np.zeros((1600, 2560, 3), dtype=np.uint8), 0.0)

            if disagreement:
                frame = np.zeros((1600, 2560, 3), dtype=np.uint8)
                cv2.circle(frame, (1333, 800), 60, (0, 160, 240), 1)
                self.assertFalse(shr.detect_centered_dashed_jump_target(frame))
                frame.fill(0)
                for angle in range(0, 360, 20):
                    cv2.ellipse(frame, (1333, 800), (60, 60), 0, angle, angle+11, (0, 160, 240), 1)
                self.assertTrue(shr.detect_centered_dashed_jump_target(frame))
                ports._capture_bgr = lambda: (frame, 0.0)

            def _mock_bypass(ap_obj, snap_obj, *, attempt, leg_seconds):
                state["bypass_calls"] += 1
                st_sc = {**ns_clear, "Flags": FlagsInMainShip | FlagsSupercruise}
                (jdir / "Status.json").write_text(json.dumps(st_sc), encoding="utf-8")
                return ports.snapshot()

            ports._bypass_obscured_jump_target = _mock_bypass

            orig_find, orig_sleep, orig_mono, orig_obs = (
                tla._find_game_window, tla.time.sleep, tla.time.monotonic, shr.detect_info_banner_obscured
            )
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            tla.time.monotonic = _mono
            shr.detect_info_banner_obscured = lambda *a, **k: (True, ">FSD не включен: назначенная цель затемнена")
            try:
                jr = ports.align_and_jump(target_sys, jump_timeout_s=30)
            finally:
                tla._find_game_window, tla.time.sleep, tla.time.monotonic, shr.detect_info_banner_obscured = (
                    orig_find, orig_sleep, orig_mono, orig_obs
                )

            self.assertEqual(state["bypass_calls"], 1)
            self.assertEqual(state["fsd_presses"], 1 if disagreement else 2)
            self.assertGreaterEqual(state["align_calls"], 2)
            self.assertEqual(jr.target_system, target_sys)

    def test_scoop_heat_prediction_and_rate_confirmation(self):
        def action(heats, rate=43, gain=0.043):
            return tla.scoop_control([(t, h, 100+t*gain, rate) for t,h in enumerate(heats)], 343)[0]
        self.assertEqual(action([51,51,51,52,53]), "advance")
        self.assertEqual(action([51]*5, 340, 0.34), "hold")
        self.assertEqual(action([51]*5, 43, 0.01), "hold")
        self.assertEqual(action([51]*5, None), "hold")
        self.assertEqual(action([64,65,66,67,68]), "hold")
        self.assertEqual(action([57,57,57,59,61]), "retreat")
        self.assertEqual(action([75]), "retreat")
        self.assertEqual(action([82]), "clear")
        image = np.zeros((800,1280,3), np.uint8)
        image[280:284,551:598,2] = 190
        read = lambda crops: [shr.TextObs(t, 0.98) for t in ("51%", "51%", "42,79/с")]
        self.assertEqual(shr.read_scoop_hud(image, read), (51, 42.79))
        image[280:284,551:628,2] = 190
        self.assertEqual(shr.read_scoop_hud(image, read), (None, None))

    def test_blest_arrival_class_and_interrupted_relocation(self):
        from unittest.mock import patch
        route, _ = self._make_route_and_dest()
        nodes = [dict(StarSystem=name, SystemAddress=addr, StarClass=kind)
                 for name, addr, kind in (("Origin", 1, "T"), ("Blest", 2, "F"), ("LHS 1731", 3, "M"))]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            self._write_offline_session(path, dict(timestamp="2026-12-31T14:18:00Z", Flags=FlagsInMainShip | FlagsSupercruise,
                Fuel={"FuelMain":108.58}, Destination=dict(Name="LHS 1731", System=3, Body=0)))
            (path/"Cargo.json").write_text(json.dumps(dict(Count=0, Inventory=[])))
            nav = path/"NavRoute.json"
            nav.write_text(json.dumps(dict(Route=nodes)))
            journal = next(path.glob("Journal.*.log"))
            events = [
                dict(event="Docked", StationName="Port", MarketID=42, **nodes[0]),
                dict(event="Undocked", StationName="Port", MarketID=42),
                dict(event="StartJump", JumpType="Hyperspace", **nodes[1]),
                dict(event="FSDTarget", Name="LHS 1731", SystemAddress=3, StarClass="M"),
                dict(event="FSDJump", StarSystem="Blest", SystemAddress=2),
            ]
            original = journal.read_text()
            def read():
                journal.write_text(original + "".join(json.dumps(dict(e, timestamp="2026-12-31T14:18:00Z"))+"\n"
                                                      for e in events))
                return read_live_game_snapshot(path, require_fresh_status=False)
            snap = read()
            self.assertEqual(snap.last_star_class, "F")
            self.assertEqual(snap.verified_departure.system, "Blest")
            ports = self._build_mock_live_ports(path, route, _MockAutopilot(_RecordingKeys()))
            ports.route = replace(route, fuel_scoop=replace(route.fuel_scoop, enabled=True, scoop_below_pct=97))
            ports.snapshot = lambda: replace(snap, has_fuel_scoop=True)
            with patch.object(ports, "_scoop_fuel_at_star") as scoop:
                ports.clear_star_after_jump()
                scoop.assert_called_once_with(ports._ap, star_class="F")
            # A matching suffix alone is insufficient without an intervening NavRoute event.
            events[0]["StarSystem"], events[0]["SystemAddress"] = "Earlier", 99
            events.insert(2, dict(event="FSDJump", StarSystem="Origin", SystemAddress=1))
            self.assertIsNone(read().verified_departure)
            events.insert(3, dict(event="NavRoute"))
            self.assertEqual(read().verified_departure.system, "Blest")
            del events[2:4]
            events[0].update(nodes[0])
            status_path = path/"Status.json"
            status = json.loads(status_path.read_text())
            status_path.write_text(json.dumps(dict(status, Flags=FlagsInMainShip)))
            self.assertIsNone(read().verified_departure)
            events.append(dict(event="SupercruiseExit", BodyType="Star", BodyID=0, Body="Blest",
                               StarSystem="Blest", SystemAddress=2))
            self.assertTrue(read().dropped_at_primary)
            self.assertIsNotNone(read().verified_departure)
            events.append(dict(event="HullDamage", Health=0.98))
            self.assertIsNone(read().verified_departure)
            del events[-2:]
            status_path.write_text(json.dumps(status))
            nodes[-1]["SystemAddress"] = 4
            nav.write_text(json.dumps(dict(Route=nodes)))
            self.assertIsNone(read().verified_departure)
            for key, value in (("SystemAddress", 5), ("StarSystem", "Other"), ("JumpType", "Supercruise")):
                events[2] = dict(dict(event="StartJump", JumpType="Hyperspace", **nodes[1]), **{key:value})
                self.assertEqual(read().last_star_class, "")

    def test_cancel_jump_once_only_when_charge_still_present(self):
        from EDAP_data import Flags2FsdHyperdriveCharging, FlagsFsdCharging, FlagsFsdJump
        from unittest.mock import Mock, patch, call
        idle = dict(Flags=FlagsInMainShip, Flags2=0, GuiFocus=0)
        sc = dict(idle, Flags=FlagsInMainShip | FlagsFsdCharging)
        hyper = dict(sc, Flags2=Flags2FsdHyperdriveCharging)
        keys = Mock(keys=dict(SetSpeedZero=True, Supercruise=True, HyperSuperCombination=True))
        with (patch.object(tla, "_find_game_window", return_value=(1, True)) as fg,
              patch.object(tla, "_read_stable_json") as read, patch.object(tla.time, "sleep")):
            for charge, key in ((sc, "Supercruise"), (hyper, "HyperSuperCombination")):
                keys.reset_mock()
                read.side_effect = [charge, charge, charge, idle]
                self.assertTrue(tla.cancel_fsd_charge(keys=keys)["cancelled"])
                self.assertEqual(keys.send.call_args_list, [call("SetSpeedZero", hold=0.1), call(key, hold=0.1)])
            keys.reset_mock()
            read.side_effect = [idle]
            self.assertFalse(tla.cancel_fsd_charge(keys=keys)["cancelled"])
            for seq in ([sc, idle], [dict(sc, Flags=sc["Flags"] | FlagsFsdJump)], [dict(sc, GuiFocus=5)]):
                read.side_effect = seq
                with self.assertRaises(LoopHalt):
                    tla.cancel_fsd_charge(keys=keys)
            fg.return_value = (1, False)
            read.side_effect = [sc]
            with self.assertRaises(LoopHalt):
                tla.cancel_fsd_charge(keys=keys)
            keys.send.assert_not_called()

    def test_star_escape_cools_before_charge_and_tracks_first_frame(self):
        from EDAP_data import FlagsFsdCharging
        from unittest.mock import Mock, patch, call
        route, source = self._make_route_and_dest()
        snap = replace(tla.VirtualTradeLoopPorts(route).snapshot(), docked=False, dropped_at_primary=True,
                       verified_departure=source)
        port, ap = Mock(), Mock()
        port.snapshot.return_value = snap
        port.should_stop.return_value = (False, "")
        port._capture_bgr.return_value = (None, 0)
        port.journal_dir = Path(".")
        idle = dict(Flags=FlagsInMainShip)
        charging = dict(Flags=FlagsInMainShip | FlagsFsdCharging)
        with (patch.object(tla, "_find_game_window", return_value=(1, True)),
              patch.object(tla, "_read_stable_json", side_effect=[idle, idle, charging, charging]),
              patch.object(tla, "read_live_game_snapshot", return_value=snap),
              patch.object(tla.time, "sleep"),
              patch.object(shr, "detect_escape_vector_reticle", return_value=(0.12,0))):
            port._hold_axes_guarded.side_effect = LoopHalt("test_stop_after_first_correction")
            with self.assertRaisesRegex(LoopHalt, "test_stop_after_first_correction"):
                tla.LiveTradeLoopPorts._ensure_supercruise_for_station_approach(port, ap, star_escape=True)
            self.assertEqual(ap.keys.send.call_args_list[:2], [
                call("DeployHeatSink", hold=0.10), call("Supercruise", hold=0.10)])
            self.assertIn("YawRightButton", port._hold_axes_guarded.call_args.args[1])

    def test_free_space_roll_only_for_large_offsets(self):
        axes = tla.space_alignment_axes(51.83, 31.06, 12, 6, 30, True, cap=0.45)
        self.assertEqual(set(axes), {"PitchUpButton", "YawRightButton", "RollRightButton"})
        self.assertLessEqual(max(axes.values()), 0.45)
        for pit, yaw, bank in [(51, 31, False), (6, 4, True)]:
            self.assertEqual(set(tla.space_alignment_axes(pit, yaw, 12, 6, 30, bank)),
                             {"PitchUpButton", "YawRightButton"})

    def test_no_full_throttle_bypass_inside_corona(self):
        from unittest.mock import Mock, patch, call
        from EDAP_data import FlagsScoopingFuel
        route, _ = self._make_route_and_dest()
        snap = tla.VirtualTradeLoopPorts(route).snapshot()
        port, ap = Mock(), Mock()
        status = {"Flags": FlagsInMainShip | FlagsSupercruise | FlagsScoopingFuel}
        port._assert_safe_supercruise.return_value = status
        port.journal_dir = Path(".")
        with patch.object(tla, "_read_stable_json", return_value=status), patch.object(tla.time, "sleep"):
            with self.assertRaisesRegex(LoopHalt, "still_scooping_before_bypass"):
                tla.LiveTradeLoopPorts._bypass_obscured_jump_target(port, ap, snap, attempt=0, leg_seconds=18)
        self.assertEqual(ap.keys.send.call_args_list, [call("SetSpeedZero", repeat=2)])

    def test_empty_departure_scan_requires_clear_flag_and_no_attack(self):
        from unittest.mock import Mock, patch
        from types import SimpleNamespace
        route, source = self._make_route_and_dest()
        port = Mock()
        base = replace(tla.VirtualTradeLoopPorts(route).snapshot(), docked=False, in_danger=True,
                       verified_departure=source, cursor=dict(file="test"))
        clear = replace(base, in_danger=False)
        scan = SimpleNamespace(data=dict(event="Scanned", ScanType="Cargo"))
        batch = SimpleNamespace(records=[scan], cursor=tla.Cursor("test"), capped=False, pending_line=False)
        with patch.object(tla, "read_events", return_value=batch), patch.object(tla.time, "sleep"):
            port.snapshot.side_effect = [base, clear, clear]
            self.assertEqual(tla.LiveTradeLoopPorts.wait_departure_scan(port, base, Mock()), clear)
            batch.records.append(SimpleNamespace(data=dict(event="UnderAttack")))
            with self.assertRaises(LoopHalt):
                tla.LiveTradeLoopPorts.wait_departure_scan(port, base, Mock())
            port._ensure_ap.assert_not_called()

    def test_restart_station_menu_only_cancels_verified_station_dialogs(self):
        from unittest.mock import Mock, patch, call
        import trade_loop_live_adapter as live
        base = replace(live.VirtualTradeLoopPorts(self._make_route_and_dest()[0]).snapshot(), gui_focus=5)
        restore = live.LiveTradeLoopPorts.restore_station_menu
        with patch.object(live.time, "sleep"):
            port, guard = Mock(), Mock()
            port.snapshot.side_effect = [base, base, replace(base, gui_focus=0)]
            self.assertEqual(restore(port, base, guard).gui_focus, 0)
            self.assertEqual(port._ensure_ap().keys.send.call_args_list, [call("UI_Back")] * 2)
            self.assertEqual(guard.call_count, 3)
            for change in (dict(gui_focus=2), dict(balance=base.balance-1), dict(docked=False),
                           dict(cargo_count=1), dict(in_danger=True), dict(market_id=None)):
                port = Mock()
                port.snapshot.return_value = replace(base, **change)
                with self.assertRaises(LoopHalt):
                    restore(port, base, guard)
                port._ensure_ap().keys.send.assert_not_called()
            port = Mock()
            port.snapshot.return_value = base
            with self.assertRaises(LoopHalt):
                restore(port, base, Mock(side_effect=LoopHalt("game_foreground_lost")))
            port._ensure_ap().keys.send.assert_not_called()
            with self.assertRaises(LoopHalt):
                restore(port, base, guard)
            self.assertEqual(port._ensure_ap().keys.send.call_count, 4)

    def test_same_pad_repeat_docking_uses_distinct_journal_records(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        import trade_loop_live_adapter as live
        from trade_snapshot_adapter import Cursor, Record

        dest = self._make_route_and_dest()[0].outbound.destination
        port = Mock()
        port._capture_bgr.return_value = (None, 0)
        ids = set()
        for offset in (100, 200):
            cursor = Cursor("Journal.test.log", offset, offset)
            port.snapshot.return_value = SimpleNamespace(
                ship_type="panthermkii", docked=True, market_id=dest.market_id,
                cursor=live._cursor_dict(cursor))
            req, grant, dock = [
                Record(cursor.file, offset+i, offset+i, dict(
                    event=event, StationName=dest.station, MarketID=dest.market_id, LandingPad=32))
                for i, event in enumerate(("DockingRequested", "DockingGranted", "Docked"))
            ]
            batches = [SimpleNamespace(capped=False, pending_line=False,
                        cursor=replace(cursor, offset=rec.offset+1), records=[rec])
                       for rec in (req, grant)]
            port._wait_journal_event.return_value = (dock, cursor)
            with patch.object(live, "read_events", side_effect=batches), \
                    patch.object(live.time, "sleep"), \
                    patch.object(shr, "inspect_contacts_request", return_value={"verified": True}):
                receipt = live.LiveTradeLoopPorts.request_docking_and_wait(port, dest, 60)
            actual = (receipt.request_event_id, receipt.grant_event_id, receipt.docked_event_id)
            self.assertEqual(actual, (req.identity, grant.identity, dock.identity))
            ids.update(actual)
        self.assertEqual(len(ids), 6)

    def test_autonomous_route_discovery_economic_math_and_fuel_feasibility(self):
        """Autonomous discovery compares candidate hourly rate & stock-sustainable horizon
        against relocation opportunity cost, fuel feasibility (scoop vs no-scoop), and blacklist.
        """
        import time as _time
        import autonomous_route_discovery as ard
        from trade_loop_config import parse_route_json, route_to_dict
        from trade_loop_engine import MarketQuote

        # 1. Config schema parses & validates autonomous + fuel_scoop
        base_d = route_to_dict(self._make_route_and_dest()[0])
        base_d["autonomous"] = {"enabled": True, "search_radius_ly": 80.0, "min_switch_net_gain": 10_000_000}
        base_d["fuel_scoop"] = {"enabled": True, "scoop_below_pct": 80.0, "scoop_target_pct": 98.0, "max_scoop_seconds": 60.0}
        parsed = parse_route_json(json.dumps(base_d))
        self.assertTrue(parsed.autonomous.enabled)
        self.assertEqual(parsed.fuel_scoop.scoop_below_pct, 80.0)
        # Reject invalid fuel_scoop target <= below
        bad_d = {**base_d, "fuel_scoop": {"enabled": True, "scoop_below_pct": 90.0, "scoop_target_pct": 85.0}}
        with self.assertRaises(Exception):
            parse_route_json(json.dumps(bad_d))

        # 2. Spansh commodity alias mapping
        self.assertEqual(ard.spansh_commodity_to_symbol("Agri-Medicines"), "agriculturalmedicines")
        self.assertEqual(ard.spansh_commodity_to_symbol("H.E. Suits"), "hazardousenvironmentsuits")
        self.assertEqual(ard.spansh_commodity_to_symbol("Marine Equipment"), "marinesupplies")
        self.assertEqual(ard.spansh_commodity_to_symbol("Land Enrichment Systems"), "terrainenrichmentsystems")

        def _mk_station(mid, name, sys_name, sys_addr, x, dist_ly, ls, items):
            quotes = {
                c: MarketQuote(mid, name, c, bp, sp, stk, dem, {}, display_name=c)
                for c, bp, sp, stk, dem in items
            }
            return ard.SpanshStation(
                market_id=mid, station=name, system=sys_name, system_address=sys_addr,
                x=x, y=0.0, z=0.0, distance_ly=dist_ly, distance_to_arrival_ls=ls,
                station_type="Orbis Starport", is_planetary=False, has_large_pad=True,
                market_updated_wall=_time.time(), services=("Refuel", "Repair"), quotes=quotes,
            )

        # Pair 1: nearby (20 ly), huge profit (+50,000/t * 1000t = 50M/cycle, deep stock 5000t)
        s_a = _mk_station(5001, "Alpha Hub", "Sys Alpha", 9001, 20.0, 20.0, 200.0, [
            ("gold", 5000, 4800, 5000, 1),
            ("rutile", 0, 5000, 0, 5000),
        ])
        s_b = _mk_station(5002, "Beta Port", "Sys Beta", 9002, 32.0, 32.0, 250.0, [
            ("gold", 0, 55000, 0, 5000),
            ("rutile", 1000, 900, 5000, 1),
        ])
        # Pair 2: far away (180 ly -> ~9 jumps, needs Fuel Scoop for small tank!)
        s_c = _mk_station(5003, "Far Hub", "Sys Far C", 9003, 180.0, 180.0, 150.0, [
            ("silver", 2000, 1900, 5000, 1),
        ])
        s_d = _mk_station(5004, "Far Port", "Sys Far D", 9004, 190.0, 190.0, 150.0, [
            ("silver", 0, 92000, 0, 5000),
        ])

        # live-20270101-045755: straight-line estimate said one hop, but the
        # laden NavRoute went through both LFT 325 and LFT 300 (three hops).
        from trade_loop_live_adapter import VirtualTradeLoopPorts
        snap = replace(VirtualTradeLoopPorts(
            parsed, cargo_capacity=1152, fuel_capacity=128, max_jump_range_ly=22.54,
        ).snapshot(), unladen_mass=1632.6)
        self.assertAlmostEqual(snap.laden_jump_range_ly, 12.63, places=2)
        a = replace(s_a, x=-6.4375, y=-29.0625, z=-74.21875)
        b = replace(s_b, x=-15.53125, y=-33.625, z=-56.46875)
        via1 = replace(s_c, x=-15.28125, y=-25.59375, z=-68.28125, quotes={})
        via2 = replace(s_d, x=-16.9375, y=-27.21875, z=-59.9375, quotes={})
        def find_loops(stations):
            return ard.discover_best_trade_loops(
                stations, current_market_id=a.market_id, current_pair_market_ids=None,
                cargo_capacity=1152, spendable_credits=100_000_000,
                laden_jump_range_ly=snap.laden_jump_range_ly, fuel_capacity=128,
                max_fuel_per_jump=8, min_fuel_tons=8, has_fuel_scoop=True,
                current_cycle_profit=0, current_credits_per_hour=0, min_cycle_profit=2_000_000,
            )
        self.assertFalse(find_loops([a, b, via1, via2]))
        midpoint = replace(via1, x=(a.x+b.x)/2, y=(a.y+b.y)/2, z=(a.z+b.z)/2)
        self.assertEqual(find_loops([a, b, midpoint])[0].loop_hops_per_leg, 2)

        # Case A: Current route already earns 60M/cycle -> nearby 54M/cycle must NOT trigger switch
        dec_stay = ard.evaluate_route_switch(
            [s_a, s_b],
            current_market_id=1001, current_pair_market_ids=(1001, 1002),
            cargo_capacity=1000, spendable_credits=200_000_000, laden_jump_range_ly=22.0,
            fuel_capacity=128.0, max_fuel_per_jump=8.0, min_fuel_tons=8.0, has_fuel_scoop=False,
            current_cycle_profit=60_000_000, current_cycle_seconds=900.0,
            min_cycle_profit=2_000_000, min_switch_net_gain=10_000_000, min_switch_ratio=1.25,
        )
        self.assertFalse(dec_stay.should_switch)

        # Case B: Current route earns only 15M/cycle -> nearby 54M/cycle easily overcomes relocation cost!
        dec_go = ard.evaluate_route_switch(
            [s_a, s_b],
            current_market_id=1001, current_pair_market_ids=(1001, 1002),
            cargo_capacity=1000, spendable_credits=200_000_000, laden_jump_range_ly=22.0,
            fuel_capacity=128.0, max_fuel_per_jump=8.0, min_fuel_tons=8.0, has_fuel_scoop=False,
            current_cycle_profit=15_000_000, current_cycle_seconds=900.0,
            min_cycle_profit=2_000_000, min_switch_net_gain=10_000_000, min_switch_ratio=1.25,
        )
        self.assertTrue(dec_go.should_switch, dec_go.reason)
        self.assertEqual(dec_go.best_candidate.station_a.market_id, 5001)
        self.assertGreater(dec_go.best_candidate.expected_net_gain_cr, 50_000_000)

        # Case C: Far 180 ly pair with small 32t tank -> rejected without Fuel Scoop, accepted WITH Fuel Scoop!
        dec_no_scoop = ard.evaluate_route_switch(
            [s_c, s_d],
            current_market_id=1001, current_pair_market_ids=(1001, 1002),
            cargo_capacity=1000, spendable_credits=200_000_000, laden_jump_range_ly=22.0,
            fuel_capacity=32.0, max_fuel_per_jump=8.0, min_fuel_tons=8.0, has_fuel_scoop=False,
            current_cycle_profit=0, current_cycle_seconds=900.0,
            min_cycle_profit=2_000_000, max_relocation_hops=12,
        )
        self.assertFalse(dec_no_scoop.should_switch)
        dec_with_scoop = ard.evaluate_route_switch(
            [s_c, s_d],
            current_market_id=1001, current_pair_market_ids=(1001, 1002),
            cargo_capacity=1000, spendable_credits=200_000_000, laden_jump_range_ly=22.0,
            fuel_capacity=32.0, max_fuel_per_jump=8.0, min_fuel_tons=8.0, has_fuel_scoop=True,
            current_cycle_profit=0, current_cycle_seconds=900.0,
            min_cycle_profit=2_000_000, max_relocation_hops=12,
        )
        self.assertTrue(dec_with_scoop.should_switch, dec_with_scoop.reason)

        # Case D: Blacklist persistence hides blacklisted pair until expiry
        with tempfile.TemporaryDirectory() as td:
            bl_path = Path(td) / "bl.json"
            ard.blacklist_route_pair(bl_path, 5001, 5002, reason="stale_test", cooldown_s=3600)
            bl = ard.load_route_blacklist(bl_path)
            self.assertIn((5001, 5002), bl)
            dec_bl = ard.evaluate_route_switch(
                [s_a, s_b],
                current_market_id=1001, current_pair_market_ids=(1001, 1002),
                cargo_capacity=1000, spendable_credits=200_000_000, laden_jump_range_ly=22.0,
                fuel_capacity=128.0, max_fuel_per_jump=8.0, min_fuel_tons=8.0, has_fuel_scoop=True,
                current_cycle_profit=0, current_cycle_seconds=900.0,
                min_cycle_profit=2_000_000, blacklist=bl,
            )
            self.assertFalse(dec_bl.should_switch)

    def test_autonomous_engine_relocation_and_fuel_scoop_guards(self):
        """End-to-end test:
        1) TradeLoopEngine in autonomous mode detects exhausted current route, relocates to Spansh
           candidate C <-> D (with Fuel Scoop enabled on VirtualTradeLoopPorts), and completes cycle.
        2) LiveTradeLoopPorts.clear_star_after_jump scoops KGBFOAM stars to target %, aborts immediately
           on FlagsOverHeating, and skips non-scoopable stars (class L/T/N).
        """
        import time as _time
        import autonomous_route_discovery as ard
        from EDAP_data import FlagsOverHeating, FlagsScoopingFuel
        from trade_loop_config import parse_route_json, route_to_dict
        from trade_loop_engine import MarketQuote, TradeLoopEngine
        from trade_loop_live_adapter import VirtualTradeLoopPorts, is_scoopable_star_class
        from trade_loop_store import CheckpointStore

        # 1. Star class helper
        for good in ("O", "B", "A", "F", "G", "K", "M", "K_OrangeGiant", "M_RedSuperGiant"):
            self.assertTrue(is_scoopable_star_class(good), good)
        for bad in ("L", "T", "Y", "N", "H", "DA", "TTS", "W", ""):
            self.assertFalse(is_scoopable_star_class(bad), bad)

        # 2. Virtual engine autonomous relocation when current loop A<->B is exhausted
        route_base, _ = self._make_route_and_dest()
        d = route_to_dict(route_base)
        d["limits"]["cycles"] = 1
        d["dynamic_trade"] = {
            "enabled": True, "min_cycle_profit": 2_000_000, "min_leg_profit_per_ton": 1,
            "max_commodities_per_leg": 3, "allow_empty_leg_if_cycle_profitable": True, "market_cache_max_age_s": 3600,
        }
        d["autonomous"] = {
            "enabled": True, "search_radius_ly": 80.0, "max_arrival_ls": 2500, "max_loop_leg_ly": 35.0,
            "horizon_cycles": 3, "min_switch_net_gain": 5_000_000, "min_switch_ratio": 1.2,
        }
        d["fuel_scoop"] = {"enabled": True, "scoop_below_pct": 95.0, "scoop_target_pct": 99.0, "max_scoop_seconds": 60.0}
        route = parse_route_json(json.dumps(d))

        orig_a = route.outbound.origin
        orig_b = route.outbound.destination
        dead_a = {"cobalt": MarketQuote(orig_a.market_id, orig_a.station, "cobalt", 10000, 9900, 5000, 1, {}, "Кобальт")}
        dead_b = {"cobalt": MarketQuote(orig_b.market_id, orig_b.station, "cobalt", 10000, 9900, 5000, 1, {}, "Кобальт")}

        new_c_q = {
            "gold": MarketQuote(7001, "New Gold Origin", "gold", 5000, 4800, 5000, 1, {}, "Золото"),
            "rutile": MarketQuote(7001, "New Gold Origin", "rutile", 0, 5000, 0, 5000, {}, "Рутил"),
        }
        new_d_q = {
            "gold": MarketQuote(7002, "New Gold Dest", "gold", 0, 45000, 0, 5000, {}, "Золото"),
            "rutile": MarketQuote(7002, "New Gold Dest", "rutile", 1000, 900, 5000, 1, {}, "Рутил"),
        }
        st_c = ard.SpanshStation(
            7001, "New Gold Origin", "Auto Sys C", 77001, 25.0, 0.0, 0.0, 25.0, 200.0,
            "Orbis Starport", False, True, _time.time(), ("Refuel",), new_c_q,
        )
        st_d = ard.SpanshStation(
            7002, "New Gold Dest", "Auto Sys D", 77002, 35.0, 0.0, 0.0, 35.0, 300.0,
            "Coriolis Starport", False, True, _time.time(), ("Refuel",), new_d_q,
        )

        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(Path(td), route_digest=route.digest)
            ports = VirtualTradeLoopPorts(
                route,
                starting_balance=100_000_000,
                fuel_capacity=32.0,
                has_fuel_scoop=True,
                max_jump_range_ly=24.0,
                station_markets={orig_a.market_id: dead_a, orig_b.market_id: dead_b, 7001: new_c_q, 7002: new_d_q},
                cached_markets={orig_b.market_id: dead_b},
                autonomous_stations=[st_c, st_d],
            )
            eng = TradeLoopEngine(route, store, ports)
            res = eng.run()
            self.assertEqual(res.status, "COMPLETED", res.reason)
            self.assertEqual(eng.route.outbound.origin.market_id, 7001)
            self.assertEqual(eng.route.outbound.destination.market_id, 7002)
            self.assertGreater(ports.scoop_count, 0)
            self.assertGreater(res.gross_trade_profit, 40_000_000)

        # Empty interrupted relocation must go directly to the new origin.
        from unittest.mock import Mock
        from trade_loop_engine import evaluate_preflight
        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(Path(td), route_digest=route.digest)
            ports = VirtualTradeLoopPorts(
                route, station_markets={7001: new_c_q, 7002: new_d_q},
                autonomous_stations=[st_c, st_d], has_fuel_scoop=True)
            ports.docked = False
            ports.system, ports.system_address = orig_b.system, orig_b.system_address
            ports.station = ports.market_id = None
            snapshot = ports.snapshot
            ports.snapshot = lambda: replace(snapshot(), verified_departure=orig_b,
                last_undocked_market_id=orig_b.market_id, destination_system_address=77001)
            for change in (dict(verified_departure=None), dict(mass_locked=True), dict(overheating=True),
                           dict(destination_system_address=None), dict(last_undocked_market_id=0),
                           dict(foreground=False), dict(in_danger=True), dict(gui_focus=5)):
                self.assertFalse(evaluate_preflight(route, replace(ports.snapshot(), **change))["ok"])
            ports.plot_system_route = Mock(wraps=ports.plot_system_route)
            ports.discover_better_route = Mock(wraps=ports.discover_better_route)
            eng = TradeLoopEngine(route, store, ports)
            res = eng.run()
            self.assertEqual(res.status, "COMPLETED", res.reason)
            self.assertEqual(ports.plot_system_route.call_args_list[0].args[0].market_id, 7001)
            self.assertEqual(ports.discover_better_route.call_count, 1)
            self.assertEqual(res.cycles_completed, 1)
            self.assertEqual(len(eng._cycle_durations), 1)

        # 3. LiveTradeLoopPorts._scoop_fuel_at_star scoops to target % and aborts on overheating
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            sc_st = {
                **self.ARCHIVED_DROP_STATUS,
                "Flags": FlagsInMainShip | FlagsSupercruise | FlagsScoopingFuel,
                "Fuel": {"FuelMain": 64.0, "FuelReservoir": 0.5},
            }
            sc_st.pop("Altitude", None)
            self._write_offline_session(jdir, sc_st)
            # Patch Loadout in journal to include a Fuel Scoop!
            jfile = jdir / "Journal.2026-12-31T155102.01.log"
            new_lines = []
            for ln in jfile.read_text(encoding="utf-8").splitlines():
                obj = json.loads(ln)
                if obj.get("event") == "Loadout":
                    obj.setdefault("Modules", []).append({"Slot": "Slot06", "Item": "int_fuelscoop_size6_class5"})
                new_lines.append(json.dumps(obj))
            jfile.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

            keys = _RecordingKeys()
            mock_ap = _MockAutopilot(keys)
            mock_ap.is_sun_dead_ahead = lambda _sr: False
            ports_live = self._build_mock_live_ports(jdir, route, mock_ap)
            ports_live.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)
            ports_live._capture_bgr = lambda: (np.zeros((1600, 2560, 3), dtype=np.uint8), 0.0)
            cleared = []
            ports_live._pitch_clear_of_star = lambda ap, **kw: cleared.append(kw)

            ticks = [0]

            def _sleep_scoop(_dt):
                ticks[0] += 1
                if ticks[0] >= 2:
                    full_st = {**sc_st, "Fuel": {"FuelMain": 127.0, "FuelReservoir": 0.5}}
                    (jdir / "Status.json").write_text(json.dumps(full_st), encoding="utf-8")

            orig_find, orig_sleep = tla._find_game_window, tla.time.sleep
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = _sleep_scoop
            try:
                ports_live.clear_star_after_jump(star_class="G")
            finally:
                tla._find_game_window, tla.time.sleep = orig_find, orig_sleep
            self.assertEqual(len(cleared), 1)
            self.assertGreaterEqual(ticks[0], 2)

            # Thermal guard: FlagsOverHeating halts fail-closed AND pitches clear of corona
            # (with allow_overheating_escape=True) so the ship is never left stranded overheating inside the star!
            hot_st = {**sc_st, "Flags": FlagsInMainShip | FlagsSupercruise | FlagsScoopingFuel | FlagsOverHeating}
            (jdir / "Status.json").write_text(json.dumps(hot_st), encoding="utf-8")
            cleared.clear()
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            try:
                with self.assertRaisesRegex(LoopHalt, "fuel_scoop_overheating"):
                    ports_live._scoop_fuel_at_star(mock_ap, star_class="K")
            finally:
                tla._find_game_window, tla.time.sleep = orig_find, orig_sleep
            self.assertEqual(len(cleared), 1)
            self.assertTrue(cleared[0].get("allow_overheating_escape"))

            # Non-thermal stop/focus loss still aborts cleanly with ZERO star-clearance inputs!
            cleared.clear()
            tla._find_game_window = lambda: (1, False)
            tla.time.sleep = lambda _s: None
            try:
                with self.assertRaisesRegex(LoopHalt, "stopped_or_lost_focus_during_scoop"):
                    ports_live._scoop_fuel_at_star(mock_ap, star_class="K")
            finally:
                tla._find_game_window, tla.time.sleep = orig_find, orig_sleep
            self.assertEqual(len(cleared), 0)

    def test_sc_compass_align_nudges_off_90deg_rim_ambiguity(self):
        """Regression for live-20270101-034416: when the navpoint sits exactly on the 90-deg
        compass rim so YOLO vs color disagrees (nav=None on every stationary frame),
        _align_compass_in_supercruise issues a bounded PitchUp nudge to move the dot off the rim
        instead of stalling 14 frames and failing without pressing any key.
        """
        route, _ = self._make_route_and_dest()
        sc_st = {
            **self.ARCHIVED_DROP_STATUS,
            "Flags": FlagsInMainShip | FlagsSupercruise,
            "Flags2": 0,
        }
        sc_st.pop("Altitude", None)

        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            self._write_offline_session(jdir, sc_st)
            state = {"nudged": False}

            def _on_key(key_name: str, _kw: dict):
                if key_name == "PitchUpButton":
                    state["nudged"] = True

            keys = _RecordingKeys(on_send=_on_key)
            mock_ap = _MockAutopilot(keys)
            mock_ap.get_nav_offset = lambda *a, **k: (
                {"z": 1.0, "pit": 0.4, "yaw": -0.3, "confidence": 0.92} if state["nudged"] else None
            )
            mock_ap.get_target_offset = lambda *a, **k: (
                {"pit": 0.3, "yaw": -0.2, "occ": False} if state["nudged"] else None
            )
            ports = self._build_mock_live_ports(jdir, route, mock_ap)
            ports.snapshot = lambda: read_live_game_snapshot(jdir, require_fresh_status=False)
            ports._capture_bgr = lambda: (np.zeros((1600, 2560, 3), dtype=np.uint8), 0.0)
            ports._rt_models = object()

            orig_find, orig_sleep = tla._find_game_window, tla.time.sleep
            tla._find_game_window = lambda: (1, True)
            tla.time.sleep = lambda _s: None
            try:
                ok, occ = ports._align_compass_in_supercruise(mock_ap, tolerance_deg=1.2, timeout_s=15.0)
            finally:
                tla._find_game_window, tla.time.sleep = orig_find, orig_sleep

            self.assertTrue(state["nudged"])
            self.assertTrue(ok)
            self.assertFalse(occ)

    def test_market_modal_dim_station_exact_retry(self):
        img = np.zeros((1600, 2560, 3), dtype=np.uint8)
        img[838:896, 695:1320] = (0, 120, 255)
        for primary, alt, confidence, accepted in (
            (0.74, "Schaeffer City", 0.96, True),
            (0.74, "Schaeffer City", 0.89, False),
            (0.74, "Schaeffer Cty", 0.99, False),
            (0.95, "Schaeffer City", 0.99, False),
        ):
            def read(crops):
                if len(crops) == 1:
                    self.assertLess(primary, 0.80)
                    return [shr.TextObs(alt, confidence)]
                title = "chaeffer Cty" if primary < 0.80 else "Port Saint Maur"
                return [shr.TextObs(title, primary)] + [
                    shr.TextObs(t, 0.98) for t in ("Купить товар", "Защитные костюмы",
                    "1152/1152", "529 920 КР.", "За единицу: 460 КР.", "184 124 123 КР.",
                    "0/1152", "Купить")]
            result = shr.inspect_market_modal(
                img, read, ship_type="panthermkii", side="buy", expected_station="Schaeffer City",
                expected_commodity_label="Защитные костюмы", expected_unit_price=460,
                expected_balance=184124123, expected_cargo_count=0, cargo_capacity=1152)
            self.assertEqual(result["verified"], accepted, result)

    def test_market_modal_qty_tight_fallback_and_corroborated_slash_recovery(self):
        """Regression for live-20270101-035445: Eurostile '/' in '77/77' misread as '77177'.
        1) Tight 2x upscale re-OCR recovers '77/77' cleanly.
        2) If tight re-OCR still reads '77177', exact arithmetic corroboration against Total ROI
           (77 * 2314 == 178178, conf >= 0.85) recovers (77, 77) fail-closed.
        3) Mismatched Total or low Total confidence is strictly rejected.
        """
        img = np.zeros((1600, 2560, 3), dtype=np.uint8)
        # Paint orange focus fill on action button (action_fill: [695, 838, 1320, 896])
        img[838:896, 695:1320] = (0, 120, 255)  # BGR orange

        base_obs = [
            shr.TextObs("Jerry Garcia - Bob Weir", 0.99),  # station
            shr.TextObs("Купить товар", 0.99),             # heading
            shr.TextObs("Индий", 0.95),                    # item
            shr.TextObs("77177", 0.90),                    # qty (slash misread as '1')
            shr.TextObs("178 178 КР.", 0.96),              # total (exact 77 * 2314)
            shr.TextObs("За единицу: 2 314 КР.", 0.91),    # unit
            shr.TextObs("109 446 182 КР.", 0.96),          # balance
            shr.TextObs("891/1152", 0.95),                 # cargo
            shr.TextObs("Купить", 0.98),                   # action_text
        ]

        # Case 1: tight 2x fallback returns '77/77'
        calls_1 = [0]

        def _ocr_tight_ok(crops):
            calls_1[0] += 1
            if calls_1[0] == 1:
                return list(base_obs)
            return [shr.TextObs("77/77", 0.94) for _ in crops]

        res1 = shr.inspect_market_modal(
            img, _ocr_tight_ok,
            ship_type="panthermkii", side="buy",
            expected_station="Jerry Garcia - Bob Weir",
            expected_commodity_label="Индий",
            expected_unit_price=2314,
            expected_balance=109446182,
            expected_cargo_count=891,
            cargo_capacity=1152,
        )
        self.assertTrue(res1["verified"], res1)
        self.assertEqual(res1["quantity"], 77)
        self.assertEqual(res1["quantity_max"], 77)
        self.assertEqual(calls_1[0], 2)

        # Case 2: tight 2x still returns '77177', corroborated by Total == 77 * 2314
        calls_2 = [0]

        def _ocr_still_slashless(crops):
            calls_2[0] += 1
            if calls_2[0] == 1:
                return list(base_obs)
            return [shr.TextObs("77177", 0.90) for _ in crops]

        res2 = shr.inspect_market_modal(
            img, _ocr_still_slashless,
            ship_type="panthermkii", side="buy",
            expected_station="Jerry Garcia - Bob Weir",
            expected_commodity_label="Индий",
            expected_unit_price=2314,
            expected_balance=109446182,
            expected_cargo_count=891,
            cargo_capacity=1152,
        )
        self.assertTrue(res2["verified"], res2)
        self.assertEqual(res2["quantity"], 77)
        self.assertEqual(res2["evidence"].get("qty_slash_recovered"), [77, 77])

        # Case 3: mismatched Total must REJECT fail-closed (no blind slash insertion!)
        bad_total_obs = list(base_obs)
        bad_total_obs[4] = shr.TextObs("180 492 КР.", 0.96)  # 78 * 2314 != 77 * 2314
        calls_3 = [0]

        def _ocr_bad_total(crops):
            calls_3[0] += 1
            if calls_3[0] == 1:
                return list(bad_total_obs)
            return [shr.TextObs("77177", 0.90) for _ in crops]

        res3 = shr.inspect_market_modal(
            img, _ocr_bad_total,
            ship_type="panthermkii", side="buy",
            expected_station="Jerry Garcia - Bob Weir",
            expected_commodity_label="Индий",
            expected_unit_price=2314,
            expected_balance=109446182,
            expected_cargo_count=891,
            cargo_capacity=1152,
        )
        self.assertFalse(res3["verified"])
        self.assertIn("modal_numeric_mismatch", res3["reason"])

        # Direct helper guard: low total confidence rejected
        self.assertIsNone(
            shr._recover_corroborated_qty_fraction("77177", 0.90, 178178, 0.75, 2314, 1152)
        )

    def test_partial_resumed_cycle_does_not_pollute_cycle_durations(self):
        """Resuming mid-cycle (e.g. docked at Station B on leg 1) must NOT append that
        partial cycle's elapsed time to TradeLoopEngine._cycle_durations, while a full
        2-leg cycle starting docked at Station A DOES record its duration.
        """
        from trade_loop_config import parse_route_json, route_to_dict
        from trade_loop_engine import TradeLoopEngine
        from trade_loop_live_adapter import VirtualTradeLoopPorts
        from trade_loop_store import CheckpointStore

        route_base, _ = self._make_route_and_dest()
        d = route_to_dict(route_base)
        d["limits"]["cycles"] = 2
        route = parse_route_json(json.dumps(d))

        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(Path(td), route_digest=route.digest)
            ports = VirtualTradeLoopPorts(route, starting_balance=100_000_000)
            # Start docked at Station B (destination) -> Cycle 1 resumes on leg 1 (partial!)
            dest = route.outbound.destination
            ports.system = dest.system
            ports.system_address = dest.system_address
            ports.station = dest.station
            ports.market_id = dest.market_id
            ports.docked = True

            ticks = [0.0]

            def _mono():
                ticks[0] += 100.0
                return ticks[0]

            eng = TradeLoopEngine(route, store, ports, monotonic=_mono)
            res = eng.run()
            self.assertEqual(res.status, "COMPLETED", res.reason)
            # Only Cycle 2 (full 2-leg cycle) should be recorded, NOT partial Cycle 1!
            self.assertEqual(len(eng._cycle_durations), 1)

    def test_segmented_video_recorder_rotation_quota_low_disk_error_preserve_and_continuous_numbering(self):
        """Verify all 5 segmented recorder guarantees:
        1) Splits video into 15-min segments (default 900s), each individually playable MP4.
        2) Continuous numbering across session resume (same dir) and new runs (same storage_root).
        3) Rolling total size cap (default 20 GiB) auto-deletes oldest unprotected segments.
        4) Free disk space floor (default 10 GiB) cleanly stops recording without crashing.
        5) Autopilot error preservation protects the latest segments from future quota cleanup.
        """
        from collections import namedtuple
        import os as _os
        import time as _time
        import cv2
        import trade_loop_recorder as tlr
        from trade_loop_recorder import GameSessionRecorder

        # Verify production defaults match specification
        self.assertEqual(tlr.DEFAULT_SEGMENT_DURATION_S, 15.0 * 60.0)
        self.assertEqual(tlr.DEFAULT_MAX_TOTAL_BYTES, 20 * 1024 * 1024 * 1024)
        self.assertEqual(tlr.DEFAULT_MIN_FREE_BYTES, 10 * 1024 * 1024 * 1024)

        Usage = namedtuple("Usage", ["total", "used", "free"])

        def _make_frame(val: int) -> np.ndarray:
            arr = np.full((240, 320, 3), val % 250, dtype=np.uint8)
            cv2.putText(arr, f"F{val}", (20, 120), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
            return arr

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "runs"
            run1 = root / "live-001"
            run1.mkdir(parents=True)

            # 1) Segment rotation: 3 playable segments (session_0001..0003.mp4)
            clock = [1000.0]
            frame_i = [0]

            def _mono():
                return clock[0]

            def _grab_rotate():
                idx = frame_i[0]
                frame_i[0] += 1
                # 2 frames per segment (advance synthetic clock past 900s every 2 frames)
                if idx in (2, 4):
                    clock[0] += 905.0
                else:
                    clock[0] += 1.0
                return _make_frame(idx * 30)

            rec1 = GameSessionRecorder(
                run1 / "session.mp4",
                fps=10.0,
                max_width=320,
                segment_duration_s=900.0,
                max_total_bytes=50 * 1024 * 1024,
                min_free_bytes=10 * 1024**3,
                storage_root=root,
                disk_check_interval_s=60.0,
                frame_source=_grab_rotate,
                disk_usage_fn=lambda _p: Usage(100 * 1024**3, 50 * 1024**3, 50 * 1024**3),
                monotonic_fn=_mono,
            )
            rec1.start()
            deadline = _time.monotonic() + 5.0
            while frame_i[0] < 6 and _time.monotonic() < deadline:
                _time.sleep(0.02)
            info1 = rec1.stop(preserve_on_error=True, error_reason="BLOCKED: simulated_fault")
            self.assertIsNone(info1["error"], info1)
            seg_names1 = [Path(p).name for p in info1["segments"]]
            self.assertEqual(seg_names1[:3], ["session_0001.mp4", "session_0002.mp4", "session_0003.mp4"])

            # Every finalized segment must be a valid playable MP4
            for sp in info1["segments"]:
                cap = cv2.VideoCapture(sp)
                ok_f, frm = cap.read()
                cap.release()
                self.assertTrue(ok_f and frm is not None, f"segment not playable: {sp}")

            # 5) Autopilot error preservation: last 2 segments (0002 & 0003) recorded in manifest
            preserved_names = [Path(p).name for p in info1["preserved_segments"]]
            self.assertEqual(preserved_names, seg_names1[-2:])
            manifest = run1 / "error_preserved_videos.json"
            self.assertTrue(manifest.is_file())
            mdata = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertIn("simulated_fault", mdata["reason"])
            for pn in preserved_names:
                self.assertIn(pn, mdata["files"])

            # 2) Continuous numbering on resume in the SAME run_dir -> continues from next index!
            next_expected = len(seg_names1) + 1
            frame_i2 = [0]
            clock2 = [2000.0]

            def _grab_resume():
                frame_i2[0] += 1
                clock2[0] += 1.0
                return _make_frame(frame_i2[0] * 40)

            rec2 = GameSessionRecorder(
                run1 / "session.mp4",
                fps=10.0,
                max_width=320,
                segment_duration_s=900.0,
                max_total_bytes=50 * 1024 * 1024,
                min_free_bytes=10 * 1024**3,
                storage_root=root,
                frame_source=_grab_resume,
                disk_usage_fn=lambda _p: Usage(100 * 1024**3, 50 * 1024**3, 50 * 1024**3),
                monotonic_fn=lambda: clock2[0],
            )
            rec2.start()
            deadline = _time.monotonic() + 3.0
            while frame_i2[0] < 2 and _time.monotonic() < deadline:
                _time.sleep(0.02)
            info2 = rec2.stop()
            self.assertEqual(Path(info2["segments"][0]).name, f"session_{next_expected:04d}.mp4")

            # 3) Rolling quota (20 GB cap): deletes oldest UNPROTECTED files (legacy session.mp4 + run1/0001)
            # while NEVER deleting error-preserved segments (0002 & 0003)!
            old_run = root / "live-000"
            old_run.mkdir()
            legacy_vid = old_run / "session.mp4"
            legacy_vid.write_bytes(b"X" * 40_000)
            _os.utime(legacy_vid, (1000, 1000))  # oldest mtime

            run2 = root / "live-002"
            run2.mkdir()
            frame_i3 = [0]
            clock3 = [3000.0]

            def _grab_quota():
                frame_i3[0] += 1
                clock3[0] += 1.0
                return _make_frame(frame_i3[0] * 50)

            # Set tight quota so legacy_vid and unprotected session_0001.mp4 MUST be pruned,
            # while preserved segments in run1 survive!
            preserved_total = sum((run1 / pn).stat().st_size for pn in preserved_names)
            rec3 = GameSessionRecorder(
                run2 / "session.mp4",
                fps=10.0,
                max_width=320,
                segment_duration_s=900.0,
                max_total_bytes=preserved_total + 15_000,
                min_free_bytes=10 * 1024**3,
                storage_root=root,
                frame_source=_grab_quota,
                disk_usage_fn=lambda _p: Usage(100 * 1024**3, 50 * 1024**3, 50 * 1024**3),
                monotonic_fn=lambda: clock3[0],
            )
            rec3.start()
            deadline = _time.monotonic() + 3.0
            while frame_i3[0] < 2 and _time.monotonic() < deadline:
                _time.sleep(0.02)
            info3 = rec3.stop()
            # Continuous numbering across new run dir too!
            self.assertEqual(Path(info3["segments"][0]).name, f"session_{next_expected + 1:04d}.mp4")
            # Oldest unprotected legacy file was deleted
            self.assertFalse(legacy_vid.exists(), "oldest unprotected legacy video should be pruned")
            self.assertIn(str(legacy_vid), info3["deleted_segments"])
            # Preserved error segments MUST still exist!
            for pn in preserved_names:
                self.assertTrue((run1 / pn).is_file(), f"preserved error segment {pn} must not be pruned!")

            # 4a) Free disk space < 10 GiB at start -> refuses to write & stops cleanly
            run_low = root / "live-low-start"
            run_low.mkdir()
            rec_low = GameSessionRecorder(
                run_low / "session.mp4",
                fps=10.0,
                max_width=320,
                min_free_bytes=10 * 1024**3,
                storage_root=root,
                frame_source=lambda: _make_frame(10),
                disk_usage_fn=lambda _p: Usage(100 * 1024**3, 95 * 1024**3, 5 * 1024**3),
            )
            rec_low.start()
            _time.sleep(0.15)
            info_low = rec_low.stop()
            self.assertEqual(info_low["stopped_reason"], "low_disk_space")
            self.assertEqual(info_low["frames"], 0)
            self.assertEqual(info_low["segments"], [])

            # 4b) Free disk space drops < 10 GiB MID-recording -> finalizes active playable segment & stops
            run_mid = root / "live-low-mid"
            run_mid.mkdir()
            mid_frames = [0]
            mid_clock = [4000.0]
            free_gb = [50 * 1024**3]

            def _grab_mid():
                mid_frames[0] += 1
                mid_clock[0] += 6.0  # triggers disk_check_interval_s=10.0 after 2 frames
                if mid_frames[0] >= 2:
                    free_gb[0] = 8 * 1024**3  # drop below 10 GiB!
                return _make_frame(mid_frames[0] * 25)

            rec_mid = GameSessionRecorder(
                run_mid / "session.mp4",
                fps=10.0,
                max_width=320,
                min_free_bytes=10 * 1024**3,
                disk_check_interval_s=10.0,
                storage_root=root,
                frame_source=_grab_mid,
                disk_usage_fn=lambda _p: Usage(100 * 1024**3, 92 * 1024**3, free_gb[0]),
                monotonic_fn=lambda: mid_clock[0],
            )
            rec_mid.start()
            deadline = _time.monotonic() + 3.0
            while rec_mid._thread is not None and rec_mid._thread.is_alive() and _time.monotonic() < deadline:
                _time.sleep(0.02)
            info_mid = rec_mid.stop()
            self.assertEqual(info_mid["stopped_reason"], "low_disk_space")
            self.assertGreaterEqual(info_mid["frames"], 2)
            self.assertEqual(len(info_mid["segments"]), 1)
            cap_m = cv2.VideoCapture(info_mid["segments"][0])
            ok_m, frm_m = cap_m.read()
            cap_m.release()
            self.assertTrue(ok_m and frm_m is not None, "mid-run low-disk segment must be finalized & playable")

    def test_standalone_cli_commands_config_runs_videos_menu_and_fail_closed_live_guard(self):
        """Verify standalone edap_cli.py:
        1) validate, simulate, config show/set (with strict validation), runs & videos summaries
        2) --json flag works both before and after subcommand
        3) run refuses live execution without --yes / --confirm-live in non-interactive stdin
        4) interactive menu toggles video pref and exits cleanly without Tkinter
        """
        import contextlib
        import io
        import subprocess
        import sys
        import edap_cli

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            route_path = td_path / "route.json"
            ui_prefs = td_path / "ui.json"
            d = example_route_dict()
            d["limits"]["cycles"] = 2
            route_path.write_text(json.dumps(d, indent=2), encoding="utf-8")

            # 1) config show & config set
            cfg0 = edap_cli.cmd_config_show(route_path, ui_prefs_path=ui_prefs)
            self.assertTrue(cfg0["ok"])
            self.assertFalse(cfg0["record_video_pref"])

            upd = edap_cli.cmd_config_set(
                route_path,
                cycles=7,
                autonomous=True,
                fuel_scoop=True,
                scoop_below_pct=92.0,
                scoop_target_pct=98.0,
                max_commodities=5,
                record_video=True,
                ui_prefs_path=ui_prefs,
            )
            self.assertTrue(upd["ok"])
            self.assertTrue(upd["record_video_pref"])
            cfg1 = edap_cli.cmd_config_show(route_path, ui_prefs_path=ui_prefs)
            self.assertEqual(cfg1["config"]["limits"]["cycles"], 7)
            self.assertTrue(cfg1["config"]["autonomous"]["enabled"])
            self.assertTrue(cfg1["config"]["fuel_scoop"]["enabled"])
            self.assertEqual(cfg1["config"]["fuel_scoop"]["scoop_below_pct"], 92.0)
            self.assertEqual(cfg1["config"]["dynamic_trade"]["max_commodities_per_leg"], 5)

            # Invalid update (cycles = 0) rejected without corrupting saved route file
            with self.assertRaises(Exception):
                edap_cli.cmd_config_set(route_path, cycles=0, ui_prefs_path=ui_prefs)
            self.assertEqual(edap_cli.cmd_config_show(route_path, ui_prefs_path=ui_prefs)["config"]["limits"]["cycles"], 7)

            # 2) runs & videos summaries detect preserved error clips
            fake_runs = td_path / "runs"
            r_dir = fake_runs / "live-20270101-050000"
            r_dir.mkdir(parents=True)
            (r_dir / "checkpoint.json").write_text(json.dumps({
                "status": "BLOCKED",
                "reason": "test_halt",
                "updated_wall": 1800000000.0,
                "stats": {"cycles_completed": 1, "gross_trade_profit": 15_000_000, "tons_delivered": 1152, "trades_committed": 4},
            }), encoding="utf-8")
            (r_dir / "session_0001.mp4").write_bytes(b"A" * 2048)
            (r_dir / "error_preserved_videos.json").write_text(json.dumps({
                "reason": "test_halt",
                "files": ["session_0001.mp4"],
            }), encoding="utf-8")

            rs = edap_cli.cmd_runs_summary(runs_dir=fake_runs)
            self.assertEqual(rs["count"], 1)
            self.assertEqual(rs["runs"][0]["status"], "BLOCKED")
            self.assertTrue(rs["runs"][0]["error_preserved"])

            vs = edap_cli.cmd_videos_summary(runs_dir=fake_runs)
            self.assertEqual(vs["video_count"], 1)
            self.assertEqual(vs["protected_count"], 1)
            self.assertEqual(vs["protected_bytes"], 2048)

            # 3) CLI subcommand --json after subcommand + fail-closed live run without --yes
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_val = edap_cli.main(["validate", "--route", str(route_path), "--json"])
            self.assertEqual(rc_val, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])

            proc = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve().parent / "edap_cli.py"), "run", "--route", str(route_path), "--json"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(proc.returncode, 0)
            out_j = json.loads(proc.stdout)
            self.assertFalse(out_j["ok"])
            self.assertIn("--yes", out_j["error"])

            # 4) Interactive menu toggles video pref and exits cleanly
            inputs = iter(["9", "0"])
            buf_m = io.StringIO()
            with contextlib.redirect_stdout(buf_m):
                rc_m = edap_cli.run_interactive_menu(route_path, ui_prefs_path=ui_prefs, input_fn=lambda _p: next(inputs))
            self.assertEqual(rc_m, 0)
            self.assertFalse(edap_cli.cmd_config_show(route_path, ui_prefs_path=ui_prefs)["record_video_pref"])

    def test_cli_agent_self_healing_inspect_run_stop_signal_extract_frames_and_station_apply(self):
        """Verify agent-oriented CLI capabilities:
        1) inspect-run returns checkpoint, diagnosis_hint, log/events/keys tails, halt_frame, and extracts tail PNG frames from MP4.
        2) stop writes .stop_requested for a live PID and cleans up stale PID lock files automatically.
        3) _apply_station_endpoints updates and validates Station A/B symmetrically.
        4) run --ndjson refuses execution without --yes / --confirm-live.
        """
        import cv2
        import os as _os
        import subprocess
        import sys
        import edap_cli

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            run_dir = td_path / "live-20270101-050000"
            run_dir.mkdir(parents=True)

            # Build a tiny real MP4 with 8 frames so --extract-frames works end-to-end
            vid_path = run_dir / "session_0001.mp4"
            vw = cv2.VideoWriter(str(vid_path), cv2.VideoWriter_fourcc(*"mp4v"), 4.0, (160, 120))
            for i in range(8):
                vw.write(np.full((120, 160, 3), i * 30, dtype=np.uint8))
            vw.release()

            (run_dir / "checkpoint.json").write_text(json.dumps({
                "status": "UNCERTAIN_NEEDS_REVIEW",
                "phase": "MARKET_BUY",
                "cycle": 3,
                "leg_index": 0,
                "reason": "market_modal_verification_failed: modal_numeric_mismatch(amt=None)",
                "updated_wall": 1800000000.0,
                "pending_action": {"token": "c3:l0:buy:indium"},
                "stats": {"cycles_completed": 2, "gross_trade_profit": 34_000_000},
            }), encoding="utf-8")
            (run_dir / "run.log").write_text("[04:21:51] line1\n[04:21:52] HALT\n", encoding="utf-8")
            (run_dir / "events.jsonl").write_text(json.dumps({"event": "phase", "phase": "MARKET_BUY"}) + "\n", encoding="utf-8")
            (run_dir / "keys.log").write_text("[04:21:50] tap_down UI_Select[Space]\n", encoding="utf-8")
            (run_dir / "halt_frame.png").write_bytes(b"PNG")

            # 1) inspect-run with frame extraction + diagnosis_hint
            act_file = td_path / ".active_run.json"
            rep = edap_cli.cmd_inspect_run(
                run_dir,
                extract_frames=3,
                include_live_game=False,
                active_file=act_file,
            )
            self.assertTrue(rep["ok"])
            self.assertFalse(rep["active"])
            self.assertEqual(rep["diagnosis_hint"]["category"], "market_modal_ocr")
            self.assertIn("ship_hud_runtime.py", rep["diagnosis_hint"]["primary_files"])
            self.assertTrue(any("reconcile" in s for s in rep["diagnosis_hint"]["next_steps"]))
            self.assertEqual(len(rep["log_tail"]), 2)
            self.assertEqual(len(rep["events_tail"]), 1)
            self.assertEqual(len(rep["keys_tail"]), 1)
            self.assertEqual(len(rep["artifacts"]["extracted_frames"]), 3)
            for fp in rep["artifacts"]["extracted_frames"]:
                self.assertTrue(Path(fp).is_file())

            # 2a) stop writes .stop_requested when active PID is alive (use our own PID)
            stop_sig = run_dir / ".stop_requested"
            act_file.write_text(json.dumps({
                "pid": _os.getpid(),
                "run_id": run_dir.name,
                "run_dir": str(run_dir),
                "stop_file": str(stop_sig),
            }), encoding="utf-8")
            st_live = edap_cli.cmd_stop_active(active_file=act_file, wait_s=0.0)
            self.assertTrue(st_live["ok"])
            self.assertTrue(st_live["stopped"])
            self.assertTrue(stop_sig.is_file())

            # 2b) stop cleans stale lock file when PID is dead
            act_file.write_text(json.dumps({
                "pid": 99999999,
                "run_id": run_dir.name,
                "run_dir": str(run_dir),
                "stop_file": str(stop_sig),
            }), encoding="utf-8")
            st_stale = edap_cli.cmd_stop_active(active_file=act_file, wait_s=0.0)
            self.assertTrue(st_stale["ok"])
            self.assertFalse(st_stale["active"])
            self.assertFalse(st_stale["stopped"])
            self.assertFalse(act_file.exists())

            # 3) _apply_station_endpoints mirrors A/B and validates strictly
            route_path = td_path / "route.json"
            route_path.write_text(json.dumps(example_route_dict(), indent=2), encoding="utf-8")
            applied = edap_cli._apply_station_endpoints(
                route_path,
                station_a={"system": "Sys Alpha", "system_address": 111111, "station": "Alpha Hub", "market_id": 222222},
                station_b={"system": "Sys Beta", "system_address": 333333, "station": "Beta Dock", "market_id": 444444},
            )
            self.assertTrue(applied["ok"])
            reloaded = load_route_file(route_path)
            self.assertEqual(reloaded.outbound.origin.station, "Alpha Hub")
            self.assertEqual(reloaded.return_leg.destination.station, "Alpha Hub")
            self.assertEqual(reloaded.outbound.destination.station, "Beta Dock")
            self.assertEqual(reloaded.return_leg.origin.station, "Beta Dock")

            # 4) run --ndjson refuses without --yes
            proc = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve().parent / "edap_cli.py"), "run", "--route", str(route_path), "--ndjson"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(json.loads(proc.stdout)["ok"])

    def test_universal_fuel_scoop_limit_lookup_and_exit_game_cli_guards(self):
        """Verify universal Fuel Scoop rate table (1E..8A) and fail-closed exit-game CLI guards."""
        import contextlib
        import io
        import os as _os
        from unittest.mock import patch
        import edap_cli

        self.assertEqual(tla._fuel_scoop_limit_kg_s(["int_fuelscoop_size4_class5"]), 343.0)
        self.assertEqual(tla._fuel_scoop_limit_kg_s(["int_fuelscoop_size6_class5"]), 878.0)
        self.assertEqual(tla._fuel_scoop_limit_kg_s(["int_fuelscoop_size8_class5"]), 1680.0)
        self.assertEqual(tla._fuel_scoop_limit_kg_s(["int_fuelscoop_size1_class1"]), 18.0)
        self.assertIsNone(tla._fuel_scoop_limit_kg_s(["int_cargorack_size6_class1"]))

        # exit-game requires --yes
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = edap_cli.main(["exit-game", "--json"])
        self.assertNotEqual(rc, 0)
        self.assertFalse(json.loads(buf.getvalue())["ok"])

        # exit-game refuses if autopilot is active, and succeeds cleanly when game window already closed
        with tempfile.TemporaryDirectory() as td:
            act_file = Path(td) / ".active_run.json"
            act_file.write_text(json.dumps({"pid": _os.getpid(), "run_id": "live-1", "run_dir": td}), encoding="utf-8")
            res_busy = edap_cli.cmd_exit_game(active_file=act_file)
            self.assertFalse(res_busy["ok"])
            self.assertEqual(res_busy["error"], "stop_autopilot_first")

            act_file.unlink()
            with patch("trade_loop_live_adapter._find_game_window", return_value=(0, False)):
                res_closed = edap_cli.cmd_exit_game(active_file=act_file)
                self.assertTrue(res_closed["ok"])
                self.assertTrue(res_closed["closed"])

    def test_empty_relocation_hops_use_unladen_jump_range_while_loop_uses_laden(self):
        """Empty relocation flights use unladen_jump_range_ly (not laden_jump_range_ly),
        while loaded A <-> B trade loop hops still use laden_jump_range_ly.
        """
        import time as _time
        import autonomous_route_discovery as ard
        from trade_loop_engine import MarketQuote

        qa = {"gold": MarketQuote(8001, "St A", "gold", 4000, 3800, 5000, 0, {}, "Золото")}
        qb = {"gold": MarketQuote(8002, "St B", "gold", 0, 30000, 0, 5000, {}, "Золото")}
        # 60 ly from current system, 18 ly between A and B, with intermediate via star 10 ly from both
        st_a = ard.SpanshStation(8001, "St A", "Sys A", 88001, 60.0, 0.0, 0.0, 60.0, 200.0, "Orbis Starport", False, True, _time.time(), ("Refuel",), qa)
        st_b = ard.SpanshStation(8002, "St B", "Sys B", 88002, 78.0, 0.0, 0.0, 78.0, 200.0, "Coriolis Starport", False, True, _time.time(), ("Refuel",), qb)
        st_via = ard.SpanshStation(8003, "Via", "Sys Via", 88003, 69.0, 0.0, 0.0, 69.0, 200.0, "Orbis Starport", False, True, _time.time(), ("Refuel",), {})

        cands = ard.discover_best_trade_loops(
            [st_a, st_b, st_via],
            current_market_id=1001,
            current_pair_market_ids=(1001, 1002),
            cargo_capacity=1152,
            spendable_credits=200_000_000,
            laden_jump_range_ly=12.6,
            unladen_jump_range_ly=22.5,
            fuel_capacity=128.0,
            max_fuel_per_jump=8.0,
            min_fuel_tons=8.0,
            has_fuel_scoop=True,
            current_cycle_profit=10_000_000,
            current_credits_per_hour=40_000_000.0,
            min_cycle_profit=2_000_000,
        )
        self.assertEqual(len(cands), 1)
        # Loaded A <-> B (18 ly / 12.6 ly laden) = 2 jumps per leg
        self.assertEqual(cands[0].loop_hops_per_leg, 2)
        # Empty relocation (60 ly / 22.5 ly unladen) = 3 jumps (instead of 5 with laden!)
        self.assertEqual(cands[0].relocation_hops, 3)


if __name__ == "__main__":
    unittest.main()
