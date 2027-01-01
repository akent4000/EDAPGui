"""Universal ship HUD & RPY profile resolver, recognizer, and read-only calibrator.

Supports any Elite Dangerous cargo ship (Panther Clipper Mk II, Type-9, Type-8,
Cutter, Anaconda, Type-6, etc.), any orbital station name, and any commodity at
2560x1600 (with resolution scaling for non-2560x1600 layouts).

Design principles:
- Screen-space overlays (Commodities Market dialog, Contacts tab, Station Services)
  share consistent normalized coordinates across all ships; NO hardcoded station,
  ship, or 784-ton cargo assumptions.
- Cockpit-space elements (dock quick-menu rows/tiles, normal-space target/distance/speed)
  resolve from per-ship profiles in configs/ship_hud_profiles.json, with built-in
  verified defaults for panthermkii and type9 plus a universal fallback profile.
- Read-only calibration helpers measure exact pixel coordinates on real frames
  and verify high-confidence OCR before saving any profile.
- Never sends keyboard/mouse input.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Callable

import cv2
import numpy as np
try:
    from rapidfuzz import fuzz as _rapidfuzz_fuzz
except ImportError:
    _rapidfuzz_fuzz = None

from EDAP_data import ship_rpy_sc_50, ship_rpy_sc_100
from docking_validation_lab import normalized
from normal_hud_recognition import bare_speed, quantity_km
from rpy_guard import DEFAULTS as RPY_DEFAULTS, safe_curve_points
from trade_dialog_recognition import credits as parse_credits
from trade_dialog_recognition import fraction as parse_fraction
from trade_dialog_recognition import orange_ratio, unit_credits

PROFILE_SCHEMA = "edap.universal-ship-hud.v1"
BASE_HW = (1600, 2560)  # (height, width) reference layout
DEFAULT_PROFILES_PATH = Path(__file__).resolve().parent / "configs" / "ship_hud_profiles.json"

# Russian & English exact UI anchors
RU_QUICK_SERVICES = "Службы космопорта"
RU_QUICK_AUTOLAUNCH = "Автозапуск"
RU_QUICK_LAUNCH = "Запуск"
RU_CONTACTS_TAB = "Контакты"
RU_REQUEST_DOCKING = "Запросить стыковку"
RU_CANCEL_DOCKING = "Отменить стыковку"
RU_SERVICE_LABELS = {
    "refuel": ("Дозаправка", 0),
    "repair": ("Ремонт", 1),
    "restock": ("Пополнение запасов", 2),
}
RU_SERVICE_FULL = {
    "refuel": ("Макс. запас топлива",),
    "repair": ("Полностью отремонтировано", "Ремонт"),
    "restock": ("Макс. запас",),
}
RU_MARKET_LABELS = {
    "buy": ("Купить товар", "Купить"),
    "sell": ("Продать товар", "Продать"),
}
RU_MARKET_TABS = {
    "buy": ("Купить",),
    "sell": ("Продать",),
}


@dataclass(frozen=True)
class TextObs:
    text: str
    confidence: float


@dataclass(frozen=True)
class ShipRPYProfile:
    ship_type: str
    roll_50: float
    pitch_50: float
    yaw_50: float
    roll_100: float
    pitch_100: float
    yaw_100: float
    sun_pitch_up_time: float
    source: str


def resolve_rpy_profile(ship_type: str, ship_configs_path: Path | None = None) -> ShipRPYProfile:
    """Resolve safe, bounded RPY turn rates for any Elite Dangerous ship."""
    key = (ship_type or "default").strip().casefold()
    cfg_path = ship_configs_path or (Path(__file__).resolve().parent / "configs" / "ship_configs.json")
    roll50 = float(RPY_DEFAULTS["roll"])
    pitch50 = float(RPY_DEFAULTS["pitch"])
    yaw50 = float(RPY_DEFAULTS["yaw"])
    sc50 = ship_rpy_sc_50.get(key, {})
    sc100 = ship_rpy_sc_100.get(key, {})
    roll50 = float(sc50.get("RollRate", roll50))
    pitch50 = float(sc50.get("PitchRate", pitch50))
    yaw50 = float(sc50.get("YawRate", yaw50))
    roll100 = float(sc100.get("RollRate", roll50 * 0.8))
    pitch100 = float(sc100.get("PitchRate", pitch50 * 0.65))
    yaw100 = float(sc100.get("YawRate", yaw50 * 0.6))
    sun_time = float(sc50.get("SunPitchUp+Time", 1.0))
    source = "EDAP_data"

    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            sc = raw.get("Ship_Configs", {}).get(key)
            if isinstance(sc, dict):
                r = sc.get("RollRate")
                p = sc.get("PitchRate")
                y = sc.get("YawRate")
                if all(type(v) in (int, float) and math.isfinite(v) and 1.0 <= float(v) <= 150.0 for v in (r, p, y)):
                    roll50, pitch50, yaw50 = float(r), float(p), float(y)
                    sun_time = float(sc.get("SunPitchUp+Time", sun_time))
                    source = "ship_configs.json"
        except Exception:
            pass

    return ShipRPYProfile(
        ship_type=key,
        roll_50=roll50,
        pitch_50=pitch50,
        yaw_50=yaw50,
        roll_100=roll100,
        pitch_100=pitch100,
        yaw_100=yaw100,
        sun_pitch_up_time=sun_time,
        source=source,
    )


def builtin_hud_profiles() -> dict:
    """Built-in 2560x1600 reference HUD geometry profiles (universal + verified ships)."""
    universal = {
        "base_hw": [1600, 2560],
        "verified": False,
        "notes": "Universal 2560x1600 baseline; screen-space market/contacts shared across ships.",
        "quick_menu": {
            "station_title": [1175, 975, 1465, 1035],
            "tooltip": [1100, 1055, 1460, 1111],
            "tiles": [
                [1075, 1114, 1175, 1160],
                [1181, 1114, 1281, 1160],
                [1287, 1114, 1387, 1160],
                [1393, 1114, 1493, 1160],
            ],
            "rows": [
                [1075, 1169, 1490, 1224],
                [1075, 1232, 1490, 1287],
                [1075, 1295, 1490, 1350],
            ],
        },
        "cockpit_range": {
            "name_quad": [[190, 1183], [491, 1167], [492, 1197], [190, 1214]],
            "name_dst_wh": [602, 62],
            "distance_rect": [526, 1182, 597, 1218],
            "distance_angle_deg": -5.0,
            "speed_rect": [1500, 1192, 1555, 1234],
        },
        "contacts": {
            "tab_fill": [700, 412, 920, 466],
            "tab_label": [700, 412, 920, 466],
            "row_fill": [715, 505, 1085, 558],
            "row_label": [715, 505, 1085, 558],
            "detail_header": [1120, 505, 1650, 565],
            "action_fill": [1120, 620, 1580, 678],
            "action_label": [1120, 620, 1580, 678],
            "hud_name_quad": [[2035, 801], [2380, 853], [2370, 892], [2030, 839]],
            "hud_name_dst_wh": [650, 65],
            "hud_dist_rect": [2428, 906, 2532, 955],
            "hud_dist_angle_deg": 10.0,
        },
        "market_modal": {
            "action_fill": [695, 838, 1320, 896],
            "qty_fill_a": [775, 572, 875, 634],
            "qty_fill_b": [1130, 572, 1245, 634],
            "station": [185, 216, 560, 270],
            "heading": [680, 349, 1040, 440],
            "item": [765, 488, 1180, 535],
            "qty": [875, 562, 1140, 642],
            "total": [840, 702, 1180, 758],
            "total_alt_a": [825, 698, 1190, 762],
            "total_alt_b": [810, 704, 1200, 770],
            "unit": [864, 751, 1175, 809],
            "balance": [1118, 1051, 1323, 1100],
            "cargo": [1195, 1095, 1360, 1145],
            "action_text": [890, 836, 1125, 898],
        },
        "compass_rect": [690, 960, 1254, 1600],
    }

    panther = json.loads(json.dumps(universal))
    panther["verified"] = True
    panther["notes"] = (
        "Panther Clipper Mk II quick_menu verified on real Ford Dock & Jerry Garcia 2560x1600 captures; "
        "cockpit_range verified on real normal-space 2560x1600 captures (name 0.96, dist 0.81-0.84, speed 0.81-1.00)."
    )
    panther["cockpit_range"] = {
        "name_quad": [[135, 1368], [520, 1322], [525, 1384], [140, 1430]],
        "name_quad_alt": [[80, 1380], [490, 1330], [495, 1392], [85, 1442]],
        "name_dst_wh": [620, 72],
        "distance_rect": [472, 1140, 576, 1184],
        "distance_rect_alt": [445, 1152, 555, 1198],
        "distance_angle_deg": -6.0,
        "speed_rect": [1505, 1185, 1558, 1232],
        "speed_rect_alt": [1485, 1170, 1565, 1218],
        "speed_angle_deg": 0.0,
        "speed_alt_angle_deg": 14.0,
    }

    type9 = json.loads(json.dumps(universal))
    type9["verified"] = True
    type9["notes"] = "Type-9 Heavy verified on Havilland/Reagan 2560x1600 captures."
    type9["quick_menu"] = {
        "station_title": [1175, 975, 1465, 1035],
        "tooltip": [1100, 1047, 1460, 1103],
        "tiles": [
            [1075, 1105, 1175, 1151],
            [1181, 1105, 1281, 1151],
            [1287, 1105, 1387, 1151],
            [1393, 1105, 1493, 1151],
        ],
        "rows": [
            [1075, 1159, 1490, 1214],
            [1075, 1222, 1490, 1277],
            [1075, 1285, 1490, 1340],
        ],
    }
    type9["cockpit_range"]["speed_rect"] = [1519, 1194, 1551, 1226]

    return {
        "schema_version": PROFILE_SCHEMA,
        "ships": {
            "universal": universal,
            "panthermkii": panther,
            "type9": type9,
        },
    }


def load_hud_profiles(path: Path | None = None) -> dict:
    base = builtin_hud_profiles()
    p = path or DEFAULT_PROFILES_PATH
    if p.is_file():
        try:
            disk = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(disk, dict) and isinstance(disk.get("ships"), dict):
                for k, v in disk["ships"].items():
                    if isinstance(v, dict):
                        base["ships"][k.casefold()] = v
        except Exception:
            pass
    return base


def save_hud_profile(ship_type: str, profile: dict, path: Path | None = None) -> Path:
    p = path or DEFAULT_PROFILES_PATH
    data = load_hud_profiles(p)
    data["ships"][ship_type.strip().casefold()] = profile
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return p


def get_ship_hud_profile(ship_type: str, path: Path | None = None) -> tuple[str, dict]:
    """Return (resolved_profile_name, profile_dict) for any ship_type."""
    data = load_hud_profiles(path)
    key = (ship_type or "universal").strip().casefold()
    if key in data["ships"]:
        return key, data["ships"][key]
    return "universal", data["ships"]["universal"]


def scale_rect(rect: list[int] | tuple[int, int, int, int], img_hw: tuple[int, int], base_hw: tuple[int, int] = BASE_HW) -> tuple[int, int, int, int]:
    """Scale a [l, t, r, b] rectangle from reference base_hw to actual img_hw."""
    bh, bw = base_hw
    ih, iw = img_hw
    sx, sy = iw / bw, ih / bh
    l, t, r, b = rect
    return (
        max(0, min(iw - 1, int(round(l * sx)))),
        max(0, min(ih - 1, int(round(t * sy)))),
        max(1, min(iw, int(round(r * sx)))),
        max(1, min(ih, int(round(b * sy)))),
    )


def scale_quad(quad: list[list[float]], img_hw: tuple[int, int], base_hw: tuple[int, int] = BASE_HW) -> np.ndarray:
    bh, bw = base_hw
    ih, iw = img_hw
    sx, sy = iw / bw, ih / bh
    return np.float32([[pt[0] * sx, pt[1] * sy] for pt in quad])


def _crop(img: np.ndarray, rect: tuple[int, int, int, int]) -> np.ndarray:
    l, t, r, b = rect
    return img[t:b, l:r]


def _exact_text(obs: TextObs | None, expected: str, *, min_conf: float = 0.85, prefix: bool = False) -> bool:
    if obs is None or not isinstance(obs.text, str) or not math.isfinite(obs.confidence) or obs.confidence < min_conf:
        return False
    got = normalized(obs.text)
    want = normalized(expected)
    if not got or not want:
        return False
    return got.startswith(want) if prefix else got == want


def _parse_fraction(text: str) -> tuple[int, int] | None:
    """Strict fraction parser supporting both '784/784' and '1 200 / 1 200' for >999t holds."""
    val = parse_fraction(text)
    if val is not None:
        return val
    s = normalized(text)
    m = re.fullmatch(r"([0-9]{1,4}|[0-9]{1,2} [0-9]{3})\s*/\s*([0-9]{1,4}|[0-9]{1,2} [0-9]{3})", s)
    if not m:
        return None
    return int(m.group(1).replace(" ", "")), int(m.group(2).replace(" ", ""))


def _recover_corroborated_qty_fraction(
    qty_text: str,
    qty_conf: float,
    total_val: int | None,
    total_conf: float,
    expected_unit_price: int,
    cargo_capacity: int,
) -> tuple[int, int] | None:
    """Fail-closed recovery when Eurostile '/' in qty (e.g. '77/77') is misread as '1'/'|'/'I'/'l'.

    Requires exact arithmetic corroboration from the independent Total ROI:
      total_val == q * expected_unit_price  with high confidence (>= 0.85)
    and a unique valid split (q, q_max) with 1 <= q <= q_max <= cargo_capacity.
    """
    if not isinstance(qty_text, str) or not math.isfinite(qty_conf) or qty_conf < 0.85:
        return None
    if total_val is None or total_val <= 0 or not math.isfinite(total_conf) or total_conf < 0.85:
        return None
    if expected_unit_price <= 0 or total_val % expected_unit_price != 0:
        return None
    q_exact = total_val // expected_unit_price
    if not (1 <= q_exact <= cargo_capacity):
        return None
    compact = re.sub(r"\s+", "", qty_text.strip())
    if len(compact) < 3:
        return None
    matches: set[tuple[int, int]] = set()
    for idx, ch in enumerate(compact):
        if ch not in ("1", "|", "l", "I", "\\", "!"):
            continue
        left, right = compact[:idx], compact[idx + 1 :]
        if not (left.isdigit() and right.isdigit()):
            continue
        lhs, rhs = int(left), int(right)
        if lhs == q_exact and lhs <= rhs <= cargo_capacity:
            matches.add((lhs, rhs))
    if len(matches) == 1:
        return next(iter(matches))
    return None


def _parse_total_credits(text: str) -> int | None:
    """Parse integer credits from strings like '8 228 080 кр.', '-1 200 кр.', '8228080'."""
    if not isinstance(text, str):
        return None
    val = parse_credits(text)
    if val is not None:
        return val
    s = normalized(text)
    m = re.search(r"(-?[0-9][0-9 ]{0,14})\s*(?:кр|cr|kp)?\.?$", s)
    if not m:
        return None
    digits = m.group(1).replace(" ", "")
    try:
        return abs(int(digits))
    except ValueError:
        return None


def _orange_mask_ratio(img: np.ndarray, rect: tuple[int, int, int, int]) -> float:
    return float(orange_ratio(img, rect))


def inspect_quick_menu(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
    ship_type: str,
    *,
    expected_station: str | None = None,
    profiles_path: Path | None = None,
) -> dict:
    """Inspect docked cockpit quick menu for any ship and any orbital station."""
    out = {
        "verified": False,
        "profile_used": None,
        "station_text": None,
        "rows": [],
        "selected_row": None,
        "selected_tile": None,
        "tooltip": None,
        "reason": "",
    }
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        out["reason"] = "invalid_image"
        return out
    name, prof = get_ship_hud_profile(ship_type, profiles_path)
    out["profile_used"] = name
    base_hw = tuple(prof.get("base_hw", BASE_HW))
    ih, iw = img.shape[:2]
    qm = prof["quick_menu"]

    title_rect = scale_rect(qm["station_title"], (ih, iw), base_hw)
    tooltip_rect = scale_rect(qm["tooltip"], (ih, iw), base_hw)
    tile_rects = [scale_rect(r, (ih, iw), base_hw) for r in qm["tiles"]]
    row_rects = [scale_rect(r, (ih, iw), base_hw) for r in qm["rows"]]

    crops = [_crop(img, title_rect), _crop(img, tooltip_rect)] + [_crop(img, r) for r in row_rects]
    vals = ocr_batch(crops)
    if not vals or len(vals) != len(crops):
        out["reason"] = "ocr_unavailable"
        return out

    title_obs, tip_obs = vals[0], vals[1]
    row_obs = vals[2:]
    out["station_text"] = title_obs.text
    out["station_confidence"] = title_obs.confidence
    out["tooltip"] = {"text": tip_obs.text, "confidence": tip_obs.confidence}
    out["rows"] = [{"text": r.text, "confidence": r.confidence, "orange": round(_orange_mask_ratio(img, rr), 3)} for r, rr in zip(row_obs, row_rects)]

    tile_ratios = [round(_orange_mask_ratio(img, r), 3) for r in tile_rects]
    out["tile_ratios"] = tile_ratios
    strong_tiles = [i for i, v in enumerate(tile_ratios) if v >= 0.50]
    if len(strong_tiles) == 1:
        out["selected_tile"] = strong_tiles[0]
    else:
        # Already-full/disabled quick-service tiles highlight bright white/blue-gray
        # instead of orange when focused. Detect unique high-brightness tile.
        bright_ratios = []
        for r in tile_rects:
            hsv = cv2.cvtColor(_crop(img, r), cv2.COLOR_BGR2HSV)
            bright_ratios.append(round(float((hsv[:, :, 2] >= 165).mean()), 3))
        out["tile_bright_ratios"] = bright_ratios
        bright_tiles = [i for i, v in enumerate(bright_ratios) if v >= 0.40]
        if len(bright_tiles) == 1 and max(
            (v for i, v in enumerate(bright_ratios) if i != bright_tiles[0]),
            default=0.0,
        ) < 0.25:
            out["selected_tile"] = bright_tiles[0]

    strong_rows = [i for i, r in enumerate(out["rows"]) if r["orange"] >= 0.55]
    if len(strong_rows) == 1:
        out["selected_row"] = strong_rows[0]

    has_services, _, _ = verify_ui_label_ocr(
        row_obs[0].text, row_obs[0].confidence, RU_QUICK_SERVICES, _UI_QUICK_MENU_LABELS, min_conf=0.75, min_margin=12.0
    )
    has_launch_auto, _, _ = verify_ui_label_ocr(
        row_obs[1].text, row_obs[1].confidence, RU_QUICK_AUTOLAUNCH, _UI_QUICK_MENU_LABELS, min_conf=0.75, min_margin=12.0
    )
    has_launch_man, _, _ = verify_ui_label_ocr(
        row_obs[1].text, row_obs[1].confidence, RU_QUICK_LAUNCH, _UI_QUICK_MENU_LABELS, min_conf=0.75, min_margin=12.0
    )
    has_launch = has_launch_auto or has_launch_man
    station_ok = True if expected_station is None else verify_station_name_ocr(
        title_obs.text, title_obs.confidence, expected_station, min_conf=0.75
    )

    # Long station names wrap onto two lines in the docked cockpit header
    # (e.g. "Jerry Garcia -\nBob Weir"). Fall back to two-line split OCR when needed.
    if not station_ok and expected_station is not None:
        tl, tt, tr, tb = qm["station_title"]
        t_top = tt - 15
        t_bot = tb + 15
        t_mid = (t_top + t_bot) // 2
        line1_rect = scale_rect([tl, t_top, tr + 30, t_mid + 4], (ih, iw), base_hw)
        line2_rect = scale_rect([tl, t_mid - 4, tr + 30, t_bot], (ih, iw), base_hw)
        pair = ocr_batch([_crop(img, line1_rect), _crop(img, line2_rect)])
        if pair and len(pair) == 2 and pair[0].confidence >= 0.75 and pair[1].confidence >= 0.75:
            combined = TextObs(
                f"{pair[0].text.strip()} {pair[1].text.strip()}".strip(),
                min(pair[0].confidence, pair[1].confidence),
            )
            if verify_station_name_ocr(combined.text, combined.confidence, expected_station, min_conf=0.75):
                station_ok = True
                out["station_text"] = combined.text
                out["station_confidence"] = combined.confidence

    if has_services and has_launch and station_ok:
        out["verified"] = True
        out["reason"] = "ok"
    else:
        out["reason"] = f"quick_menu_mismatch(services={has_services},launch={has_launch},station={station_ok})"
    return out


def parse_service_tooltip(kind: str, tip_text: str, confidence: float) -> dict:
    """Parse quick-service tooltip for refuel/repair/restock (quote vs already_full)."""
    if kind not in RU_SERVICE_LABELS or not isinstance(tip_text, str) or confidence < 0.70:
        return {"recognized": False, "needed": False, "already_full": False, "cost": None}
    norm_txt = normalized(tip_text)
    if not norm_txt:
        return {"recognized": False, "needed": False, "already_full": False, "cost": None}

    # Check 'already full' Russian labels with homoglyph/Top-1 safety
    full_pool = tuple(lbl for grp in RU_SERVICE_FULL.values() for lbl in grp)
    for full_lbl in RU_SERVICE_FULL.get(kind, ()):
        ok_full, _, _ = verify_ui_label_ocr(tip_text, confidence, full_lbl, full_pool, min_conf=0.70, min_margin=10.0)
        if ok_full:
            return {"recognized": True, "needed": False, "already_full": True, "cost": 0}

    # Check '<ServiceLabel> [|] <cost> кр.' (strict number parsing; homoglyph-tolerant label prefix)
    expected_lbl = normalized(RU_SERVICE_LABELS[kind][0])
    m = re.fullmatch(
        re.escape(expected_lbl) + r"[\s|]*([0-9]{1,9}|[0-9]{1,3}(?: [0-9]{3}){1,2})\s*[кk][рp]\.?",
        norm_txt,
    )
    if not m:
        m_num = re.search(r"^(.*?)[\s|]+([0-9]{1,9}|[0-9]{1,3}(?: [0-9]{3}){1,2})\s*[кk][рp]\.?$", norm_txt)
        if m_num:
            svc_pool = tuple(v[0] for v in RU_SERVICE_LABELS.values())
            ok_lbl, _, _ = verify_ui_label_ocr(
                m_num.group(1), confidence, RU_SERVICE_LABELS[kind][0], svc_pool, min_conf=0.70, min_margin=12.0
            )
            if ok_lbl:
                cost = int(m_num.group(2).replace(" ", ""))
                return {"recognized": True, "needed": cost > 0, "already_full": cost == 0, "cost": cost}
    if m:
        cost = int(m.group(1).replace(" ", ""))
        return {"recognized": True, "needed": cost > 0, "already_full": cost == 0, "cost": cost}

    return {"recognized": False, "needed": False, "already_full": False, "cost": None}


def calibrate_quick_menu_from_frame(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
    ship_type: str,
    *,
    expected_station: str | None = None,
) -> dict:
    """Read-only auto-calibration of docked quick-menu vertical offset for ANY ship.

    Locates the highlighted central dock button (width ~350-460 px at 2560x1600)
    and verifies OCR of station_title + 3 rows without any game input.
    """
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3:
        return {"ok": False, "reason": "invalid_image"}
    ih, iw = img.shape[:2]
    sx, sy = iw / 2560.0, ih / 1600.0

    # First try existing profile directly.
    direct = inspect_quick_menu(img, ocr_batch, ship_type, expected_station=expected_station)
    if direct["verified"]:
        _, prof = get_ship_hud_profile(ship_type)
        return {
            "ok": True,
            "method": "existing_profile",
            "ship_type": ship_type.casefold(),
            "profile": prof,
            "inspection": direct,
            "frame_sha256": hashlib.sha256(np.ascontiguousarray(img).tobytes()).hexdigest(),
        }

    # Auto-search highlighted dock button in center column x=[980..1580], y=[980..1450] (scaled).
    x0, y0, x1, y1 = scale_rect([980, 980, 1580, 1450], (ih, iw))
    hsv = cv2.cvtColor(img[y0:y1, x0:x1], cv2.COLOR_BGR2HSV)
    orange = ((hsv[:, :, 0] >= 10) & (hsv[:, :, 0] <= 35) & (hsv[:, :, 1] >= 140) & (hsv[:, :, 2] >= 140)).astype(np.uint8)
    _, _, stats, _ = cv2.connectedComponentsWithStats(orange, 8)
    candidates = []
    for l, t, w, h, area in stats[1:]:
        w_ref, h_ref = w / sx, h / sy
        if 340 <= w_ref <= 480 and 38 <= h_ref <= 72 and area > int(8000 * sx * sy):
            candidates.append((int((l + x0) / sx), int((t + y0) / sy), int((l + x0 + w) / sx), int((t + y0 + h) / sy)))
    if not candidates:
        return {"ok": False, "reason": "highlighted_dock_button_not_found"}

    # Treat candidate as row 0 ('Службы космопорта') or row 1 ('Автозапуск') and verify OCR.
    _, base_prof = get_ship_hud_profile("universal")
    for l, t, r, b in candidates:
        row_h = b - t
        for row_idx in (0, 1):
            r0_top = t - row_idx * (row_h + 8)
            cand_prof = json.loads(json.dumps(base_prof))
            cand_prof["verified"] = True
            cand_prof["notes"] = f"Auto-calibrated from real docked frame for {ship_type}."
            cand_prof["quick_menu"] = {
                "station_title": [l + 100, r0_top - 194, r - 25, r0_top - 134],
                "tooltip": [l + 25, r0_top - 114, r - 30, r0_top - 58],
                "tiles": [
                    [l, r0_top - 55, l + 100, r0_top - 9],
                    [l + 106, r0_top - 55, l + 206, r0_top - 9],
                    [l + 212, r0_top - 55, l + 312, r0_top - 9],
                    [l + 318, r0_top - 55, l + 418, r0_top - 9],
                ],
                "rows": [
                    [l, r0_top, r, r0_top + row_h],
                    [l, r0_top + row_h + 8, r, r0_top + 2 * row_h + 8],
                    [l, r0_top + 2 * (row_h + 8), r, r0_top + 3 * row_h + 16],
                ],
            }
            qm = cand_prof["quick_menu"]
            row_rects = [scale_rect(rr, (ih, iw)) for rr in qm["rows"]]
            title_rect = scale_rect(qm["station_title"], (ih, iw))
            vals = ocr_batch([_crop(img, title_rect)] + [_crop(img, rr) for rr in row_rects])
            if vals and len(vals) == 4:
                has_svc = _exact_text(vals[1], RU_QUICK_SERVICES, min_conf=0.85)
                has_lnc = _exact_text(vals[2], RU_QUICK_AUTOLAUNCH, min_conf=0.85) or _exact_text(vals[2], RU_QUICK_LAUNCH, min_conf=0.85)
                stn_ok = True if expected_station is None else _exact_text(vals[0], expected_station, min_conf=0.80)
                if has_svc and has_lnc and stn_ok:
                    return {
                        "ok": True,
                        "method": "auto_calibrated_button_anchor",
                        "ship_type": ship_type.casefold(),
                        "profile": cand_prof,
                        "ocr": [{"text": v.text, "confidence": v.confidence} for v in vals],
                        "frame_sha256": hashlib.sha256(np.ascontiguousarray(img).tobytes()).hexdigest(),
                    }
    return {"ok": False, "reason": "ocr_verification_failed_for_all_candidates"}


def _parse_km_relaxed(obs: TextObs | None, *, min_conf: float = 0.75) -> float | None:
    """Strict km/m distance parser accepting standard Cyrillic/Latin unit variants."""
    if obs is None:
        return None
    val = quantity_km(obs)
    if val is not None:
        return val
    if not isinstance(obs.text, str) or not math.isfinite(obs.confidence) or obs.confidence < min_conf:
        return None
    s = normalized(obs.text)
    m = re.fullmatch(r"(\d{1,5}(?:[.,]\d{1,3})?)\s*([kк][mм]|[mм])", s)
    if not m:
        return None
    n = float(m.group(1).replace(",", "."))
    return n / 1000.0 if len(m.group(2)) == 1 else n


def _parse_speed_relaxed(obs: TextObs | None, *, min_conf: float = 0.75) -> int | None:
    if obs is None:
        return None
    val = bare_speed(obs)
    if val is not None:
        return val
    if not isinstance(obs.text, str) or not math.isfinite(obs.confidence) or obs.confidence < min_conf:
        return None
    s = obs.text.strip()
    if not re.fullmatch(r"\d{1,4}", s):
        return None
    return int(s)


def inspect_cockpit_range(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
    ship_type: str,
    target_station: str,
    *,
    profiles_path: Path | None = None,
) -> dict:
    """Read normal-space target station name, distance (km), and speed (m/s) for ANY ship & station."""
    out = {"verified": False, "distance_km": None, "speed_mps": None, "reason": ""}
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        out["reason"] = "invalid_image"
        return out
    if not target_station or not target_station.strip():
        out["reason"] = "missing_target_station"
        return out

    _, prof = get_ship_hud_profile(ship_type, profiles_path)
    base_hw = tuple(prof.get("base_hw", BASE_HW))
    ih, iw = img.shape[:2]
    cr = prof["cockpit_range"]

    def _prep_name(quad_cfg):
        src_quad = scale_quad(quad_cfg, (ih, iw), base_hw)
        dw, dh = cr["name_dst_wh"]
        dst_quad = np.float32([[0, 0], [dw, 0], [dw, dh], [0, dh]])
        return cv2.warpPerspective(img, cv2.getPerspectiveTransform(src_quad, dst_quad), (dw, dh))

    def _name_matches(obs: TextObs | None) -> bool:
        if obs is None or not isinstance(obs.text, str) or not math.isfinite(obs.confidence):
            return False
        return verify_station_name_ocr(obs.text, obs.confidence, target_station, min_conf=0.78)

    def _prep_dist(rect_cfg):
        dc = _crop(img, scale_rect(rect_cfg, (ih, iw), base_hw))
        h, w = dc.shape[:2]
        dr = cv2.warpAffine(dc, cv2.getRotationMatrix2D((w / 2, h / 2), float(cr["distance_angle_deg"]), 1.0), (w, h))
        return cv2.resize(dr, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)

    def _prep_spd(rect_cfg, ang):
        sc = _crop(img, scale_rect(rect_cfg, (ih, iw), base_hw))
        if abs(ang) > 0.1:
            sh, sw = sc.shape[:2]
            sc = cv2.warpAffine(sc, cv2.getRotationMatrix2D((sw / 2, sh / 2), ang, 1.0), (sw, sh))
        return cv2.resize(sc, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)

    name_crop = _prep_name(cr["name_quad"])
    dist_primary = _prep_dist(cr["distance_rect"])
    spd_primary = _prep_spd(cr["speed_rect"], float(cr.get("speed_angle_deg", 0.0)))
    vals = ocr_batch([name_crop, dist_primary, spd_primary])
    if not vals or len(vals) != 3:
        out["reason"] = "ocr_unavailable"
        return out
    n_obs, d_obs, s_obs = vals
    name_ok = _name_matches(n_obs)
    km = _parse_km_relaxed(d_obs, min_conf=0.75)
    spd = _parse_speed_relaxed(s_obs, min_conf=0.75)

    # Fallback to head-bob / top-line alt ROIs if primary name/distance/speed missed
    # or primary distance looks like a dropped-decimal outlier (> 50 km in normal space).
    alt_crops = []
    alt_tags = []
    if not name_ok and "name_quad_alt" in cr:
        alt_crops.append(_prep_name(cr["name_quad_alt"]))
        alt_tags.append("name")
    if (km is None or km > 50.0) and "distance_rect_alt" in cr:
        alt_crops.append(_prep_dist(cr["distance_rect_alt"]))
        alt_tags.append("dist")
    if spd is None and "speed_rect_alt" in cr:
        alt_crops.append(_prep_spd(cr["speed_rect_alt"], float(cr.get("speed_alt_angle_deg", 0.0))))
        alt_tags.append("spd")
    if alt_crops:
        alt_vals = ocr_batch(alt_crops)
        if alt_vals and len(alt_vals) == len(alt_crops):
            for tag, obs in zip(alt_tags, alt_vals):
                vals.append(obs)
                if tag == "name" and not name_ok:
                    name_ok = _name_matches(obs)
                elif tag == "dist":
                    alt_km = _parse_km_relaxed(obs, min_conf=0.75)
                    if alt_km is not None and (km is None or (km > 50.0 and alt_km <= 50.0)):
                        km = alt_km
                elif tag == "spd" and spd is None:
                    spd = _parse_speed_relaxed(obs, min_conf=0.75)

    out.update(
        distance_km=km,
        speed_mps=spd,
        evidence=[asdict(v) for v in vals],
    )
    if name_ok and km is not None and spd is not None:
        out["verified"] = True
        out["reason"] = "ok"
    else:
        out["reason"] = f"cockpit_range_unverified(name={name_ok},km={km},spd={spd})"
    return out


def inspect_contacts_request(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
    ship_type: str,
    target_station: str,
    *,
    profiles_path: Path | None = None,
) -> dict:
    """Verify Left Panel -> Contacts -> exact station selected -> 'Запросить стыковку' -> range <= 7.5 km."""
    out = {"verified": False, "range_km": None, "reason": ""}
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        out["reason"] = "invalid_image"
        return out
    _, prof = get_ship_hud_profile(ship_type, profiles_path)
    base_hw = tuple(prof.get("base_hw", BASE_HW))
    ih, iw = img.shape[:2]
    ct = prof["contacts"]

    tab_r = scale_rect(ct["tab_fill"], (ih, iw), base_hw)
    row_r = scale_rect(ct["row_fill"], (ih, iw), base_hw)
    act_r = scale_rect(ct["action_fill"], (ih, iw), base_hw)
    hdr_r = scale_rect(ct["detail_header"], (ih, iw), base_hw)

    tab_orange = _orange_mask_ratio(img, tab_r)
    row_orange = _orange_mask_ratio(img, row_r)
    act_orange = _orange_mask_ratio(img, act_r)
    if not (tab_orange > 0.65 and row_orange < 0.25 and act_orange > 0.65):
        out["reason"] = f"contacts_highlight_unverified(tab={tab_orange:.2f},row={row_orange:.2f},act={act_orange:.2f})"
        return out

    src_quad = scale_quad(ct["hud_name_quad"], (ih, iw), base_hw)
    dw, dh = ct["hud_name_dst_wh"]
    dst_quad = np.float32([[0, 0], [dw, 0], [dw, dh], [0, dh]])
    hud_name = cv2.warpPerspective(img, cv2.getPerspectiveTransform(src_quad, dst_quad), (dw, dh))

    hud_dist = _crop(img, scale_rect(ct["hud_dist_rect"], (ih, iw), base_hw))
    h, w = hud_dist.shape[:2]
    hud_dist = cv2.warpAffine(hud_dist, cv2.getRotationMatrix2D((w / 2, h / 2), float(ct["hud_dist_angle_deg"]), 1.0), (w, h))
    hud_dist = cv2.resize(hud_dist, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)

    crops = [
        _crop(img, scale_rect(ct["tab_label"], (ih, iw), base_hw)),
        _crop(img, scale_rect(ct["row_label"], (ih, iw), base_hw)),
        _crop(img, hdr_r),
        _crop(img, scale_rect(ct["action_label"], (ih, iw), base_hw)),
        hud_name,
        hud_dist,
    ]
    vals = ocr_batch(crops)
    if not vals or len(vals) != 6:
        out["reason"] = "ocr_unavailable"
        return out
    tab_o, row_o, hdr_o, act_o, name_o, dist_o = vals
    out["evidence"] = {
        k: asdict(v) for k, v in zip(("tab", "row", "header", "action", "hud_target", "hud_distance"), vals)
    }
    tab_ok, _, _ = verify_ui_label_ocr(
        tab_o.text, tab_o.confidence, RU_CONTACTS_TAB, _UI_NAV_TABS, min_conf=0.75, min_margin=12.0
    )
    act_ok, _, _ = verify_ui_label_ocr(
        act_o.text, act_o.confidence, RU_REQUEST_DOCKING, _UI_CONTACTS_ACTIONS, min_conf=0.75, min_margin=12.0
    )
    if not (
        tab_ok
        and verify_station_name_ocr(row_o.text, row_o.confidence, target_station, min_conf=0.78, prefix=True)
        and verify_station_name_ocr(hdr_o.text, hdr_o.confidence, target_station, min_conf=0.78)
        and act_ok
        and verify_station_name_ocr(name_o.text, name_o.confidence, target_station, min_conf=0.78)
    ):
        out["reason"] = "contacts_exact_station_or_action_mismatch"
        return out
    km = quantity_km(dist_o)
    if km is None or not (0.0 < km <= 7.5):
        out["reason"] = f"contacts_range_outside_7.5km({km})"
        return out
    out.update(verified=True, range_km=km, reason="ok")
    return out


# Homoglyph translation table for PaddleOCR on stylized Elite Dangerous Eurostile HUD font
_COMMODITY_HOMOGLYPHS = str.maketrans({
    "a": "а", "c": "с", "e": "е", "h": "н", "k": "к",
    "m": "м", "o": "о", "p": "р", "t": "т", "x": "х",
    "y": "у", "0": "о", "3": "з", "6": "б", "ё": "е",
})

_DEFAULT_COMMODITY_LABELS: tuple[str, ...] = (
    "Алюминий", "Бериллий", "Боксит", "Бокситы", "Галлий", "Галлит", "Золото",
    "Индий", "Кобальт", "Колтан", "Литий", "Очистители воды", "Палладий",
    "Платина", "Полимеры", "Полупроводники", "Рутил", "Сверхпроводники",
    "Серебро", "Средство очистки почвы", "Сталь", "Стимуляторы", "Таллий",
    "Тантал", "Титан", "Уран", "Вода", "Чай", "Кофе", "Медь",
)


# Closed UI label dictionaries for Top-1 + Margin OCR verification
_UI_QUICK_MENU_LABELS: tuple[str, ...] = (
    RU_QUICK_SERVICES,
    RU_QUICK_AUTOLAUNCH,
    RU_QUICK_LAUNCH,
    "Высадиться",
)
_UI_NAV_TABS: tuple[str, ...] = ("Навигация", "Транзакции", "Контакты", "Цель")
_UI_CONTACTS_ACTIONS: tuple[str, ...] = (RU_REQUEST_DOCKING, "Отменить стыковку", "Связаться")
_UI_MARKET_HEADINGS: tuple[str, ...] = ("Купить товар", "Продать товар")
_UI_MARKET_ACTIONS: tuple[str, ...] = ("Купить", "Продать", "Отмена")


@lru_cache(maxsize=4096)
def normalize_ui_text(text: str) -> str:
    """Normalize HUD/UI text for PaddleOCR + Eurostile ligatures and Cyrillic/Latin homoglyphs."""
    if not isinstance(text, str):
        return ""
    s = text.lower().strip()
    s = re.sub(r"\s+", " ", s)
    s = s.replace("rn", "m")
    s = s.translate(_COMMODITY_HOMOGLYPHS)
    s = s.replace("лл", "м").replace("ии", "м")
    s = re.sub(r"[^а-яa-z0-9 ]+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_commodity(text: str) -> str:
    """Normalize commodity UI label for PaddleOCR + Eurostile ligatures and homoglyphs."""
    return normalize_ui_text(text)


def _commodity_ratio(a: str, b: str) -> float:
    if _rapidfuzz_fuzz is not None:
        return float(_rapidfuzz_fuzz.ratio(a, b))
    return float(SequenceMatcher(None, a, b).ratio() * 100.0)


def min_score_for_length(length: int) -> float:
    if length <= 5:
        return 90.0
    if length <= 10:
        return 80.0
    if length <= 16:
        return 74.0
    return 70.0


def verify_ui_label_ocr(
    ocr_text: str,
    ocr_conf: float,
    expected_label: str,
    all_known_labels: list[str] | tuple[str, ...],
    *,
    min_conf: float = 0.70,
    min_margin: float = 10.0,
    exact_min_conf: float | None = None,
) -> tuple[bool, str, dict]:
    """Generic Top-1 + Margin OCR verifier for any finite UI/market dictionary."""
    if not isinstance(ocr_text, str) or not math.isfinite(ocr_conf):
        return False, "low_ocr_confidence", {"conf": round(float(ocr_conf), 3) if math.isfinite(ocr_conf) else None}

    conf = float(ocr_conf)
    exact_floor = float(min_conf) if exact_min_conf is None else min(float(min_conf), float(exact_min_conf))
    if conf < exact_floor:
        return False, "low_ocr_confidence", {"conf": round(conf, 3)}

    ocr_norm = normalize_ui_text(ocr_text)
    exp_norm = normalize_ui_text(expected_label)
    if not ocr_norm or not exp_norm:
        return False, "modal_identity_mismatch", {"ocr_norm": ocr_norm, "exp_norm": exp_norm}

    by_norm: dict[str, str] = {}
    for lbl in all_known_labels:
        n = normalize_ui_text(str(lbl))
        if n and n not in by_norm:
            by_norm[n] = str(lbl)
    by_norm.setdefault(exp_norm, expected_label)

    if ocr_norm == exp_norm:
        return True, "exact_normalized", {
            "ocr_norm": ocr_norm,
            "top1": expected_label,
            "top1_score": 100.0,
            "margin": 100.0,
            "conf": round(conf, 3),
        }

    if conf < float(min_conf):
        return False, "low_ocr_confidence", {"conf": round(conf, 3), "ocr_norm": ocr_norm}

    scored = [(_commodity_ratio(ocr_norm, norm), label, norm) for norm, label in by_norm.items()]
    scored.sort(key=lambda x: x[0], reverse=True)
    top1_score, top1_label, top1_norm = scored[0]
    top2_score = scored[1][0] if len(scored) > 1 else 0.0
    top2_label = scored[1][1] if len(scored) > 1 else None
    margin = top1_score - top2_score

    debug_info = {
        "ocr_norm": ocr_norm,
        "top1": top1_label,
        "top1_score": round(top1_score, 1),
        "top2": top2_label,
        "top2_score": round(top2_score, 1),
        "margin": round(margin, 1),
    }

    if top1_norm != exp_norm:
        return False, "modal_identity_mismatch", debug_info

    required_score = min_score_for_length(len(exp_norm))
    if top1_score < required_score:
        debug_info["required_score"] = required_score
        return False, "fuzzy_score_too_low", debug_info

    if len(scored) > 1 and margin < float(min_margin):
        debug_info["min_margin"] = float(min_margin)
        return False, "fuzzy_ambiguous_margin", debug_info

    return True, "fuzzy_verified", debug_info


def verify_station_name_ocr(
    ocr_text: str,
    ocr_conf: float,
    expected_station: str,
    *,
    peer_labels: list[str] | tuple[str, ...] | None = None,
    min_conf: float = 0.75,
    prefix: bool = False,
) -> bool:
    """Homoglyph-normalized, length-adaptive station name verifier with optional Top-1 + Margin
    against peer visible rows (e.g. Left Nav Panel rows so similar bodies/stations cannot collide).
    """
    if not isinstance(ocr_text, str) or not isinstance(expected_station, str):
        return False
    if not math.isfinite(ocr_conf) or float(ocr_conf) < float(min_conf):
        return False

    ocr_norm = normalize_ui_text(ocr_text)
    exp_norm = normalize_ui_text(expected_station)
    if not ocr_norm or not exp_norm:
        return False

    if ocr_norm == exp_norm:
        return True
    if prefix and ocr_norm.startswith(exp_norm):
        return True

    # If visible peer rows exist (Nav Panel), check Top-1 + Margin against all distinct peer labels
    if peer_labels:
        by_norm: dict[str, str] = {}
        for lbl in peer_labels:
            n = normalize_ui_text(str(lbl))
            if n and n not in by_norm:
                by_norm[n] = str(lbl)
        by_norm.setdefault(exp_norm, expected_station)
        scored = [(_commodity_ratio(ocr_norm, norm), norm) for norm in by_norm]
        scored.sort(key=lambda x: x[0], reverse=True)
        top1_score, top1_norm = scored[0]
        top2_score = scored[1][0] if len(scored) > 1 else 0.0
        req = 92.0 if len(exp_norm) <= 6 else (86.0 if len(exp_norm) <= 12 else 82.0)
        if top1_norm != exp_norm or top1_score < req:
            return False
        if len(scored) > 1 and (top1_score - top2_score) < 8.0:
            return False
        return True

    # Single-field station header/HUD check: strict length-adaptive floor (no peer dictionary)
    req = 95.0 if len(exp_norm) <= 6 else (88.0 if len(exp_norm) <= 12 else 84.0)
    if prefix and len(ocr_norm) > len(exp_norm):
        return _commodity_ratio(ocr_norm[: len(exp_norm)], exp_norm) >= req
    return _commodity_ratio(ocr_norm, exp_norm) >= req


def verify_commodity_ocr(
    ocr_text: str,
    ocr_conf: float,
    expected_label: str,
    all_known_labels: list[str] | tuple[str, ...] | None = None,
    *,
    min_conf: float = 0.70,
    min_margin: float = 10.0,
    exact_min_conf: float | None = None,
) -> tuple[bool, str, dict]:
    """Verify OCR commodity label via full-dictionary Top-1 + Margin classification
    with length-adaptive similarity threshold and Eurostile/homoglyph normalization.
    """
    pool = all_known_labels if all_known_labels else _DEFAULT_COMMODITY_LABELS
    return verify_ui_label_ocr(
        ocr_text,
        ocr_conf,
        expected_label,
        pool,
        min_conf=min_conf,
        min_margin=min_margin,
        exact_min_conf=exact_min_conf,
    )


def inspect_market_modal(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
    *,
    ship_type: str,
    side: str,
    expected_station: str,
    expected_commodity_label: str,
    expected_unit_price: int,
    expected_balance: int,
    expected_cargo_count: int,
    cargo_capacity: int,
    profiles_path: Path | None = None,
    all_commodity_labels: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Universal Commodities Market Buy/Sell modal verifier (any ship, station, commodity, capacity)."""
    out = {"verified": False, "focus": None, "quantity": None, "unit": None, "total": None, "reason": ""}
    if side not in ("buy", "sell"):
        out["reason"] = "invalid_side"
        return out
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        out["reason"] = "invalid_image"
        return out

    _, prof = get_ship_hud_profile(ship_type, profiles_path)
    base_hw = tuple(prof.get("base_hw", BASE_HW))
    ih, iw = img.shape[:2]
    mm = prof["market_modal"]

    act_fill = _orange_mask_ratio(img, scale_rect(mm["action_fill"], (ih, iw), base_hw))
    qty_fill = min(
        _orange_mask_ratio(img, scale_rect(mm["qty_fill_a"], (ih, iw), base_hw)),
        _orange_mask_ratio(img, scale_rect(mm["qty_fill_b"], (ih, iw), base_hw)),
    )
    action_focused = act_fill > 0.70 and qty_fill < 0.22
    qty_focused = qty_fill > 0.70 and act_fill < 0.12
    if action_focused == qty_focused:
        out["reason"] = f"ambiguous_modal_focus(action={act_fill:.2f},qty={qty_fill:.2f})"
        return out
    focus = "action" if action_focused else "quantity"
    out["focus"] = focus

    keys = ("station", "heading", "item", "qty", "total", "unit", "balance", "cargo", "action_text")
    crops = [_crop(img, scale_rect(mm[k], (ih, iw), base_hw)) for k in keys]
    vals = ocr_batch(crops)
    if not vals or len(vals) != len(keys):
        out["reason"] = "ocr_unavailable"
        return out
    v = dict(zip(keys, vals))
    out["evidence"] = {k: asdict(obs) for k, obs in v.items()}

    heading_label, btn_label = RU_MARKET_LABELS[side]
    station_ok = verify_station_name_ocr(v["station"].text, v["station"].confidence, expected_station, min_conf=0.80)
    heading_ok, _, _ = verify_ui_label_ocr(
        v["heading"].text, v["heading"].confidence, heading_label, _UI_MARKET_HEADINGS, min_conf=0.75, min_margin=12.0
    )
    # The modal dims the station header behind it. Never override a confident
    # conflicting name. A second read must match the full station exactly.
    if heading_ok and not station_ok and 0 <= v["station"].confidence < 0.80:
        left, top, right, bottom = scale_rect(mm["station"], (ih, iw), base_hw)
        pad = round(12 * iw / base_hw[1])
        header = _crop(img, (max(0, left - pad), top, right, bottom))
        if header.size:
            bright = cv2.convertScaleAbs(header, alpha=3.0)
            retry = ocr_batch([cv2.resize(bright, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)])
            if retry and len(retry) == 1:
                alt = retry[0]
                out["evidence"]["station_alt"] = asdict(alt)
                station_ok = (
                    verify_station_name_ocr(alt.text, alt.confidence, expected_station, min_conf=0.90)
                    and normalize_ui_text(alt.text) == normalize_ui_text(expected_station)
                )

    item_ok, item_reason, item_debug = verify_commodity_ocr(
        v["item"].text,
        v["item"].confidence,
        expected_commodity_label,
        all_commodity_labels,
        min_conf=0.70,
        min_margin=10.0,
        exact_min_conf=0.55,
    )
    if station_ok and heading_ok and (not item_ok or v["item"].confidence < 0.70):
        item_crop = crops[keys.index("item")]
        if item_crop.size > 0:
            item_2x = cv2.resize(item_crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            item_alts = ocr_batch([item_2x])
            if item_alts and len(item_alts) == 1:
                alt_obs = item_alts[0]
                out["evidence"]["item_alt"] = asdict(alt_obs)
                alt_ok, alt_reason, alt_debug = verify_commodity_ocr(
                    alt_obs.text,
                    alt_obs.confidence,
                    expected_commodity_label,
                    all_commodity_labels,
                    min_conf=0.70,
                    min_margin=10.0,
                    exact_min_conf=0.55,
                )
                if alt_ok and (not item_ok or alt_obs.confidence > v["item"].confidence):
                    v["item"] = alt_obs
                    out["evidence"]["item"] = asdict(alt_obs)
                    item_ok, item_reason, item_debug = alt_ok, alt_reason, alt_debug
    out["evidence"]["item_match"] = item_debug

    if not (station_ok and heading_ok):
        out["reason"] = "modal_identity_mismatch"
        return out
    if not item_ok:
        out["reason"] = item_reason
        return out

    unit = unit_credits(v["unit"].text)
    if unit != expected_unit_price or v["unit"].confidence < 0.85:
        ul, ut, ur, ub = scale_rect(mm["unit"], (ih, iw), base_hw)
        uw, uh = max(1, ur - ul), max(1, ub - ut)
        dx = max(0, int(round(uw * 0.05)))
        dy = max(0, int(round(uh * 0.12)))
        if (ur - dx) - (ul + dx) >= 20 and (ub - dy) - (ut + dy) >= 12:
            tight_u = _crop(img, (ul + dx, ut + dy, ur - dx, ub - dy))
            tight_u2 = cv2.resize(tight_u, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            unit_alts = ocr_batch([tight_u2])
            if unit_alts and len(unit_alts) == 1:
                alt_obs = unit_alts[0]
                out["evidence"]["unit_alt"] = asdict(alt_obs)
                alt_val = unit_credits(alt_obs.text)
                if alt_obs.confidence >= 0.85 and alt_val == expected_unit_price:
                    v["unit"] = alt_obs
                    unit = alt_val

    amount = _parse_fraction(v["qty"].text)
    if (
        amount is None
        or not (0 <= amount[0] <= amount[1] <= cargo_capacity)
        or v["qty"].confidence < 0.85
    ):
        ql, qt, qr, qb = scale_rect(mm["qty"], (ih, iw), base_hw)
        qw, qh = max(1, qr - ql), max(1, qb - qt)
        qty_alt_crops: list[np.ndarray] = []
        for dx_f, dy_f in ((0.06, 0.12), (0.10, 0.12)):
            dx = max(0, int(round(qw * dx_f)))
            dy = max(0, int(round(qh * dy_f)))
            if (qr - dx) - (ql + dx) >= 20 and (qb - dy) - (qt + dy) >= 12:
                tight_q = _crop(img, (ql + dx, qt + dy, qr - dx, qb - dy))
                qty_alt_crops.append(cv2.resize(tight_q, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC))
        if qty_alt_crops:
            qty_alts = ocr_batch(qty_alt_crops)
            if qty_alts:
                out["evidence"]["qty_alts"] = [asdict(a) for a in qty_alts]
                best_obs = None
                best_amt = None
                for alt_obs in qty_alts:
                    alt_amt = _parse_fraction(alt_obs.text)
                    if (
                        alt_obs.confidence >= 0.85
                        and alt_amt is not None
                        and 0 <= alt_amt[0] <= alt_amt[1] <= cargo_capacity
                    ):
                        if best_obs is None or alt_obs.confidence > best_obs.confidence:
                            best_obs = alt_obs
                            best_amt = alt_amt
                if best_obs is not None and best_amt is not None:
                    v["qty"] = best_obs
                    out["evidence"]["qty"] = asdict(best_obs)
                    amount = best_amt

    cargo = _parse_fraction(v["cargo"].text)
    if cargo != (expected_cargo_count, cargo_capacity) or v["cargo"].confidence < 0.85:
        cl, ct, cr, cb = scale_rect(mm["cargo"], (ih, iw), base_hw)
        cw, ch = max(1, cr - cl), max(1, cb - ct)
        dx = max(0, int(round(cw * 0.04)))
        dy = max(0, int(round(ch * 0.10)))
        if (cr - dx) - (cl + dx) >= 20 and (cb - dy) - (ct + dy) >= 12:
            tight_c = _crop(img, (cl + dx, ct + dy, cr - dx, cb - dy))
            tight_c2 = cv2.resize(tight_c, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            cargo_alts = ocr_batch([tight_c2])
            if cargo_alts and len(cargo_alts) == 1:
                alt_obs = cargo_alts[0]
                out["evidence"]["cargo_alt"] = asdict(alt_obs)
                alt_cargo = _parse_fraction(alt_obs.text)
                if alt_obs.confidence >= 0.85 and alt_cargo == (expected_cargo_count, cargo_capacity):
                    v["cargo"] = alt_obs
                    out["evidence"]["cargo"] = asdict(alt_obs)
                    cargo = alt_cargo

    if not all(v[k].confidence >= 0.85 for k in ("qty", "unit", "balance", "cargo")):
        out["reason"] = "modal_numeric_low_confidence"
        return out

    if amount is None:
        recovered = _recover_corroborated_qty_fraction(
            v["qty"].text,
            v["qty"].confidence,
            _parse_total_credits(v["total"].text),
            v["total"].confidence,
            expected_unit_price,
            cargo_capacity,
        )
        if recovered is not None:
            amount = recovered
            out["evidence"]["qty_slash_recovered"] = list(recovered)

    bal = parse_credits(v["balance"].text)
    if (
        amount is None
        or not (0 <= amount[0] <= amount[1] <= cargo_capacity)
        or unit != expected_unit_price
        or bal != expected_balance
        or cargo != (expected_cargo_count, cargo_capacity)
    ):
        out["reason"] = f"modal_numeric_mismatch(amt={amount},unit={unit},bal={bal},cargo={cargo})"
        return out

    qty_val = amount[0]
    if qty_val == 0:
        if side != "buy" or focus != "quantity":
            out["reason"] = "unexpected_zero_quantity"
            return out
        total = 0
    else:
        total = _parse_total_credits(v["total"].text)
        if total != qty_val * unit or v["total"].confidence < 0.75:
            alts = ocr_batch([
                _crop(img, scale_rect(mm["total_alt_a"], (ih, iw), base_hw)),
                _crop(img, scale_rect(mm["total_alt_b"], (ih, iw), base_hw)),
            ])
            if not alts or not any(a.confidence >= 0.75 and _parse_total_credits(a.text) == qty_val * unit for a in alts):
                out["reason"] = f"modal_total_arithmetic_mismatch(got={total},expected={qty_val * unit})"
                return out
            total = qty_val * unit

    if focus == "action":
        btn_ok, _, _ = verify_ui_label_ocr(
            v["action_text"].text, v["action_text"].confidence, btn_label, _UI_MARKET_ACTIONS, min_conf=0.75, min_margin=12.0
        )
        if not btn_ok:
            out["reason"] = "modal_confirm_button_text_mismatch"
            return out

    out.update(verified=True, quantity=qty_val, quantity_max=amount[1], unit=unit, total=total, reason="ok")
    return out


def detect_centered_dashed_jump_target(img):
    """Require a HUD-sized dashed ring close to the nose, independent of YOLO."""
    h, w = img.shape[:2]
    scale = h / 1600
    half = round(195 * scale)
    if half < 60 or min(w, h) < 2 * half:
        return False
    roi = img[h//2-half:h//2+half, w//2-half:w//2+half]
    b, g, r = cv2.split(cv2.resize(roi, (390, 390)))
    mask = ((r > 85) & (g > 48) & (g < r) & (b < 100)).astype(np.uint8)
    ring = cv2.circle(np.zeros((129, 129), np.uint8), (64, 64), 60, 1, 3)
    _, _, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(mask, ring, cv2.TM_CCORR))
    x, y = x + 64, y + 64
    if np.hypot(x - 195, y - 195) > 115:
        return False
    yy, xx = np.nonzero(mask)
    on_ring = np.abs(np.hypot(xx-x, yy-y) - 60) <= 3
    angles = np.arctan2(yy[on_ring]-y, xx[on_ring]-x)
    sectors = np.histogram(angles, bins=180, range=(-np.pi, np.pi))[0] > 0
    gaps = (~sectors) & np.roll(sectors, 1)
    return bool(11 <= gaps.sum() <= 24 and 65 <= sectors.sum() <= 135
                and np.all(sectors.reshape(4, 45).sum(axis=1) >= 5)
                and (sectors.reshape(4, 45).sum(axis=1) >= 20).sum() >= 3)


def detect_info_banner_obscured(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
) -> tuple[bool, str]:
    """Check the tilted top-right cockpit Info panel for 'target obscured' / 'цель затемнена'."""
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return False, ""
    ih, iw = img.shape[:2]
    rect = scale_rect([1640, 140, 2460, 440], (ih, iw), BASE_HW)
    crop = _crop(img, rect)
    ch, cw = crop.shape[:2]
    if ch < 40 or cw < 100:
        return False, ""
    rot = cv2.warpAffine(crop, cv2.getRotationMatrix2D((cw / 2.0, ch / 2.0), -10.5, 1.0), (cw, ch))
    sy = ch / 300.0
    sx = cw / 820.0
    strips = []
    for y0 in (85, 115, 145, 175, 205):
        ry0 = max(0, int(round(y0 * sy)))
        ry1 = min(ch, int(round((y0 + 38) * sy)))
        rx0 = max(0, int(round(10 * sx)))
        rx1 = min(cw, int(round(720 * sx)))
        if ry1 > ry0 and rx1 > rx0:
            strips.append(rot[ry0:ry1, rx0:rx1])
    if not strips:
        return False, ""
    vals = ocr_batch(strips)
    if not vals:
        return False, ""
    for obs in vals:
        txt = normalize_ui_text(obs.text)
        raw_cf = obs.text.casefold()
        if obs.confidence >= 0.60 and ("затемн" in txt or "obscur" in raw_cf):
            return True, obs.text
    return False, ""


def inspect_nav_panel(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
) -> dict:
    """Inspect Left External Panel (tabs + Navigation location list) via deskewed PaddleOCR.

    Verified on real 2560x1600 Elite Dangerous Russian UI captures.
    Returns active_tab (0=Navigation, 1=Transactions, 2=Contacts, 3=Target),
    highlighted row Y/text, and all visible list rows with relative row offsets.
    """
    out = {
        "panel_open": False,
        "active_tab": None,
        "tabs": [],
        "selected_text": "",
        "selected_conf": 0.0,
        "selected_y": None,
        "visible_rows": [],
    }
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return out
    ih, iw = img.shape[:2]

    # 1. Inspect top tab bar (scaled from 2560x1600, deskewed -2.4 deg)
    tab_rect = scale_rect([340, 400, 1740, 520], (ih, iw), BASE_HW)
    tab_crop = _crop(img, tab_rect)
    th, tw = tab_crop.shape[:2]
    if th < 30 or tw < 200:
        return out
    tab_rot = cv2.warpAffine(tab_crop, cv2.getRotationMatrix2D((tw / 2.0, th / 2.0), -2.4, 1.0), (tw, th))
    sx_t = tw / 1400.0
    sy_t = th / 120.0
    tab_x_bounds = ((60, 410), (410, 740), (740, 1050), (1050, 1380))
    tab_crops = []
    tab_orange = []
    hsv_t = cv2.cvtColor(tab_rot, cv2.COLOR_BGR2HSV)
    mask_t = (hsv_t[:, :, 0] >= 8) & (hsv_t[:, :, 0] <= 32) & (hsv_t[:, :, 1] >= 140) & (hsv_t[:, :, 2] >= 165)
    ry0 = max(0, int(round(25 * sy_t)))
    ry1 = min(th, int(round(85 * sy_t)))
    for x0, x1 in tab_x_bounds:
        rx0 = max(0, int(round(x0 * sx_t)))
        rx1 = min(tw, int(round(x1 * sx_t)))
        tab_crops.append(tab_rot[ry0:ry1, rx0:rx1])
        tab_orange.append(float(mask_t[ry0:ry1, rx0:rx1].mean()) if rx1 > rx0 and ry1 > ry0 else 0.0)

    tab_obs = ocr_batch(tab_crops)
    if not tab_obs or len(tab_obs) != 4:
        return out
    out["tabs"] = [{"text": o.text, "confidence": o.confidence, "orange": round(r, 3)} for o, r in zip(tab_obs, tab_orange)]

    expected_tab_tokens = (
        ("навиг", "navig"),
        ("транз", "transact"),
        ("контакт", "contact"),
        ("цель", "target"),
    )
    matched_tabs = 0
    for idx_t, (o, toks) in enumerate(zip(tab_obs, expected_tab_tokens)):
        ok_t, _, _ = verify_ui_label_ocr(o.text, o.confidence, _UI_NAV_TABS[idx_t], _UI_NAV_TABS, min_conf=0.65, min_margin=10.0)
        if ok_t or (o.confidence >= 0.65 and any(tk in normalize_ui_text(o.text) or tk in o.text.casefold() for tk in toks)):
            matched_tabs += 1
    if matched_tabs < 2:
        return out
    out["panel_open"] = True
    best_tab = max(range(4), key=lambda i: tab_orange[i])
    if tab_orange[best_tab] >= 0.25:
        out["active_tab"] = best_tab

    # 2. Inspect Navigation list rows (x=700..1730, y=620..1120 at 2560x1600)
    list_rect = scale_rect([700, 620, 1730, 1120], (ih, iw), BASE_HW)
    list_crop = _crop(img, list_rect)
    ch, cw = list_crop.shape[:2]
    if ch < 80 or cw < 200:
        return out
    list_rot = cv2.warpAffine(list_crop, cv2.getRotationMatrix2D((cw / 2.0, ch / 2.0), -2.4, 1.0), (cw, ch))
    hsv_r = cv2.cvtColor(list_rot, cv2.COLOR_BGR2HSV)
    m_r = (hsv_r[:, :, 0] >= 8) & (hsv_r[:, :, 0] <= 32) & (hsv_r[:, :, 1] >= 140) & (hsv_r[:, :, 2] >= 170)
    row_frac = m_r.mean(axis=1)
    sel_ys = np.where(row_frac > 0.40)[0]
    if len(sel_ys) < 12:
        return out

    # Take the longest contiguous highlighted vertical band (the active list row)
    splits = np.where(np.diff(sel_ys) > 3)[0] + 1
    bands = np.split(sel_ys, splits)
    band = max(bands, key=len)
    y0, y1 = int(band[0]), int(band[-1])
    if (y1 - y0) < 18 or (y1 - y0) > int(round(75 * (ch / 500.0))):
        return out
    out["selected_y"] = (y0 + y1) // 2

    sx_l = cw / 1030.0
    sy_l = ch / 500.0
    step = max(20, int(round(45.0 * sy_l)))
    x_name0 = max(0, int(round(82.0 * sx_l)))
    x_name1 = min(cw, int(round(680.0 * sx_l)))

    offsets: list[int] = []
    strips: list[np.ndarray] = []
    for off in range(-4, 8):
        ry_top = y0 + off * step - 2
        ry_bot = y1 + off * step + 2
        if ry_top < 4 or ry_bot > ch - 4:
            continue
        strip = list_rot[ry_top:ry_bot, x_name0:x_name1]
        if strip.size:
            offsets.append(off)
            strips.append(cv2.resize(strip, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC))
    if not strips:
        return out

    row_obs = ocr_batch(strips)
    if not row_obs or len(row_obs) != len(offsets):
        return out
    rows = []
    for off, obs in zip(offsets, row_obs):
        rows.append({"offset": off, "text": obs.text, "confidence": obs.confidence})
        if off == 0:
            out["selected_text"] = obs.text
            out["selected_conf"] = obs.confidence
    out["visible_rows"] = rows
    return out


def match_nav_station_name(
    ocr_text: str,
    confidence: float,
    expected_station: str,
    *,
    peer_labels: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """Homoglyph-normalized, peer-margin-safe matcher for Nav Panel station names."""
    if not ocr_text or not expected_station or confidence < 0.65:
        return False
    got_norm = normalize_ui_text(ocr_text)
    want_norm = normalize_ui_text(expected_station)
    if not got_norm or not want_norm:
        return False
    if got_norm == want_norm:
        return True
    if not peer_labels and want_norm in got_norm:
        return True
    return verify_station_name_ocr(
        ocr_text, confidence, expected_station, peer_labels=peer_labels, min_conf=0.65
    )


def inspect_contacts_dock_fallback(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
    expected_station: str,
) -> dict:
    """Deskewed Left Panel Contacts verification calibrated on real 2560x1600 Panther/universal captures."""
    out = {"verified": False, "action_focused": False, "reason": "", "evidence": []}
    nav = inspect_nav_panel(img, ocr_batch)
    if not nav["panel_open"] or nav["active_tab"] != 2:
        out["reason"] = f"contacts_tab_not_active(tab={nav['active_tab']})"
        return out
    ih, iw = img.shape[:2]
    # Deskew the full Contacts body (x=340..1760, y=480..1040 at 2560x1600) by -2.4 deg
    body = _crop(img, scale_rect([340, 480, 1760, 1040], (ih, iw), BASE_HW))
    bh, bw = body.shape[:2]
    if bh < 100 or bw < 200:
        out["reason"] = "contacts_body_too_small"
        return out
    rot = cv2.warpAffine(body, cv2.getRotationMatrix2D((bw / 2.0, bh / 2.0), -2.4, 1.0), (bw, bh))
    sy = bh / 560.0
    sx = bw / 1420.0

    # Left contacts list top row (y=13..65, x=15..600) + right action button (y=340..410, x=830..1360)
    left_box = (int(15 * sx), int(13 * sy), int(600 * sx), int(65 * sy))
    btn_box = (int(830 * sx), int(340 * sy), int(1360 * sx), int(410 * sy))
    btn_alt = (int(830 * sx), int(310 * sy), int(1360 * sx), int(380 * sy))

    left_crop = rot[left_box[1]:left_box[3], left_box[0]:left_box[2]]
    btn_crop = rot[btn_box[1]:btn_box[3], btn_box[0]:btn_box[2]]
    btn_alt_crop = rot[btn_alt[1]:btn_alt[3], btn_alt[0]:btn_alt[2]]

    # Check if right action button is highlighted bright orange (focused)
    hsv_btn = cv2.cvtColor(btn_crop, cv2.COLOR_BGR2HSV)
    btn_orange = float(
        ((hsv_btn[:, :, 0] >= 8) & (hsv_btn[:, :, 0] <= 32) & (hsv_btn[:, :, 1] >= 140) & (hsv_btn[:, :, 2] >= 170)).mean()
    )
    out["action_focused"] = btn_orange >= 0.30

    crops = [cv2.resize(c, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC) for c in (left_crop, btn_crop, btn_alt_crop) if c.size]
    vals = ocr_batch(crops)
    if not vals or len(vals) < 2:
        out["reason"] = "ocr_unavailable"
        return out
    out["evidence"] = [asdict(v) for v in vals]
    has_stn = match_nav_station_name(vals[0].text, vals[0].confidence, expected_station)
    has_req = any(
        verify_ui_label_ocr(v.text, v.confidence, RU_REQUEST_DOCKING, _UI_CONTACTS_ACTIONS, min_conf=0.65, min_margin=10.0)[0]
        or (v.confidence >= 0.65 and ("запросить стыковк" in normalize_ui_text(v.text) or "request docking" in v.text.casefold()))
        for v in vals[1:]
    )
    if has_stn and has_req:
        out["verified"] = True
        out["reason"] = "ok"
    else:
        out["reason"] = f"contacts_fallback_unverified(stn={has_stn},req={has_req},btn_orange={btn_orange:.2f})"
    return out


def detect_sc_disengage_banner(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
) -> tuple[bool, str]:
    """Check center-lower cockpit HUD for Russian/English Supercruise safe disengage prompt."""
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return False, ""
    ih, iw = img.shape[:2]
    # Prompt appears above the compass/radar in center-lower HUD
    rects = (
        scale_rect([880, 930, 1680, 1020], (ih, iw), BASE_HW),
        scale_rect([880, 860, 1680, 945], (ih, iw), BASE_HW),
        scale_rect([120, 1030, 620, 1110], (ih, iw), BASE_HW),
    )
    crops = [_crop(img, r) for r in rects]
    vals = ocr_batch(crops)
    if not vals:
        return False, ""
    for obs in vals:
        txt = normalize_ui_text(obs.text)
        raw_cf = obs.text.casefold()
        if obs.confidence >= 0.65 and (
            "безопасн" in txt
            or "выйти из" in txt
            or "disengage" in raw_cf
            or "safe disengage" in raw_cf
        ):
            return True, obs.text
    return False, ""


_SC_OBSCURED_PHRASES = (
    normalize_ui_text("Цель не в прямой видимости, переместитесь"),
    normalize_ui_text("Цель затенена"),
    "target obscured",
    "not in line of sight",
)


def detect_sc_target_obscured_banner(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
) -> tuple[bool, str]:
    """Detect center-HUD Supercruise Assist warning 'Цель не в прямой видимости, переместитесь' / 'Obscured'.

    Scans 5 tight center-windshield horizontal text bands (~30px tall) so the red warning
    triangle directly above the default text line (y=550..573) is excluded from the primary
    crop while still catching banners shifted up or down by other HUD notices.
    """
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return False, ""
    ih, iw = img.shape[:2]
    scale = 3.0 if iw < 2000 else 2.0
    bands = (
        [1020, 574, 1540, 604],  # default SCA banner text (below warning triangle at y=550..573)
        [1020, 542, 1540, 572],  # shifted up
        [1020, 604, 1540, 636],  # shifted down 1 slot
        [1020, 636, 1540, 668],  # shifted down 2 slots
        [1020, 668, 1540, 704],  # shifted down 3 slots
    )
    strips: list[np.ndarray] = []
    for box in bands:
        crop = _crop(img, scale_rect(box, (ih, iw), BASE_HW))
        if crop.size > 0:
            strips.append(cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC))
    if not strips:
        return False, ""
    vals = ocr_batch(strips)
    if not vals:
        return False, ""
    for obs in vals:
        if obs.confidence < 0.55:
            continue
        txt = normalize_ui_text(obs.text)
        raw_cf = obs.text.casefold()
        if (
            "прямой вид" in txt
            or "прямй вид" in txt
            or "прямойвид" in txt
            or "переместит" in txt
            or "перемест" in txt
            or "затемнен" in txt
            or "obscur" in raw_cf
            or "line of sight" in raw_cf
            or ("ель" in txt and ("идмост" in txt or "видимост" in txt or "местит" in txt))
            or (len(txt) >= 12 and max(_commodity_ratio(txt, p) for p in _SC_OBSCURED_PHRASES) >= 68.0)
        ):
            return True, obs.text
    return False, ""


def read_scoop_hud(img, ocr_batch):
    """Return corroborated heat percent and optional displayed kg/s on the active scoop HUD."""
    h, w = img.shape[:2]
    def region(rect):
        return _crop(img, scale_rect(rect, (h, w), BASE_HW))
    crops = [cv2.resize(region(rect), None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
             for rect in ((1418,552,1470,580), (1414,550,1474,580), (1416,588,1500,618))]
    observations = ocr_batch(crops)
    if not observations or len(observations) != 3:
        return None, None
    heats = {int(m[1]) for obs in observations[:2] if 0.9 <= obs.confidence <= 1
             and (m := re.fullmatch(r"(\d{1,3})\s*%", obs.text.strip()))}
    heat = next(iter(heats)) if len(heats) == 1 else None
    # The red bar is about 93 px wide at 100% on the 1280x800 capture.
    b, g, r = cv2.split(region((1102,560,1414,568)).astype(np.int16))
    red = ((r > 110) & (r > g * 1.6) & (r > b * 1.6)).mean(axis=0) >= 0.35
    bar_pct = 100 * red.sum() / (w * 93 / 1280)
    if heat is None or not 1 <= heat <= 150 or abs(heat-bar_pct) > 6:
        return None, None
    obs = observations[2]
    match = re.fullmatch(r"(\d{1,4}(?:[.,]\d{1,2})?)\s*/[сc]", obs.text.strip())
    rate = float(match[1].replace(",", ".")) if match and 0.90 <= obs.confidence <= 1 else None
    return heat, rate


def star_ahead_coverage(img: np.ndarray, *, center_only: bool = False) -> float:
    """Return fraction (0..100%) of the forward windshield filled by any star disk (O/B/A/F/G/K/M/L/T/Y).

    Detects both bright white/yellow main-sequence stars and dim red/magenta Class M/L/T/Y brown dwarfs
    that luminance-only sun_percent misses.
    When center_only=True, checks only the narrow flight-path cone straight ahead of the nose.
    """
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return 0.0
    ih, iw = img.shape[:2]
    box = [960, 440, 1600, 880] if center_only else [560, 160, 2000, 860]
    rect = scale_rect(box, (ih, iw), BASE_HW)
    win = _crop(img, rect)
    if win.size == 0:
        return 0.0
    hsv = cv2.cvtColor(win, cv2.COLOR_BGR2HSV)
    h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    bright = v >= 210
    cool_star = ((h <= 22) | (h >= 140)) & (s >= 85) & (v >= 85)
    return float((bright | cool_star).mean() * 100.0)


def detect_escape_vector_reticle(img: np.ndarray) -> tuple[float, float] | None:
    """Detect the bright cyan 'Курс отхода' / 'Escape Vector' reticle anywhere across the windshield.

    Returns normalized offset (dx, dy) relative to screen center in [-0.5, +0.5]
    (dx > 0 means reticle is to the right -> YawRight; dy < 0 means reticle is above -> PitchUp),
    or None if not visible in the windshield.
    """
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return None
    ih, iw = img.shape[:2]
    l, t, r, b = scale_rect([240, 160, 2320, 1000], (ih, iw), BASE_HW)
    win = img[t:b, l:r]
    if win.size == 0:
        return None
    hsv = cv2.cvtColor(win, cv2.COLOR_BGR2HSV)
    mask = (
        (hsv[:, :, 0] >= 84)
        & (hsv[:, :, 0] <= 104)
        & (hsv[:, :, 1] >= 70)
        & (hsv[:, :, 2] >= 175)
    ).astype(np.uint8)
    k = max(9, int(round(21 * (iw / 2560.0)))) | 1
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    num, _, stats, centroids = cv2.connectedComponentsWithStats(closed)
    sx, sy = iw / 2560.0, ih / 1600.0
    min_area = int(round(300 * sx * sy))
    max_area = int(round(45000 * sx * sy))
    min_dim = max(16, int(round(35 * sx)))
    max_dim = max(80, int(round(260 * sx)))
    best = None
    for i in range(1, num):
        _, _, w, h, area = stats[i]
        if min_area <= area <= max_area and min_dim <= w <= max_dim and min_dim <= h <= max_dim:
            aspect = max(w, h) / max(1, min(w, h))
            if aspect <= 2.2:
                cx, cy = centroids[i]
                if best is None or area > best[0]:
                    best = (int(area), (l + float(cx)) / iw - 0.5, (t + float(cy)) / ih - 0.5)
    if best is None:
        return None
    return best[1], best[2]


def detect_sca_armed_banner(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
) -> tuple[bool, str]:
    """Detect whether Elite Dangerous is displaying the Supercruise Assist status box in the cockpit HUD.

    When SCA is armed (even while waiting for throttle or alignment, before Flags2SupercruiseAssistActive),
    the game shows 'ПОМОЩЬ В ГИПЕРКР. РЕЖИМЕ' / 'SUPERCRUISE ASSIST' in the right-upper / right-mid HUD.
    """
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return False, ""
    ih, iw = img.shape[:2]
    # Check both upper-right tilted Info/SCA box and right-mid blue SCA status box
    crop = _crop(img, scale_rect([1620, 320, 2480, 760], (ih, iw), BASE_HW))
    ch, cw = crop.shape[:2]
    if ch < 60 or cw < 120:
        return False, ""
    rot = cv2.warpAffine(crop, cv2.getRotationMatrix2D((cw / 2.0, ch / 2.0), -8.5, 1.0), (cw, ch))
    sy = ch / 440.0
    strips = [
        rot[max(0, int(y * sy)):min(ch, int((y + 44) * sy)), :]
        for y in (40, 80, 120, 160, 210, 260, 310)
    ]
    strips = [s for s in strips if s.size]
    if not strips:
        return False, ""
    vals = ocr_batch(strips)
    if not vals:
        return False, ""
    for obs in vals:
        txt = normalize_ui_text(obs.text)
        raw_cf = obs.text.casefold()
        if obs.confidence >= 0.65 and (
            "помощь в гипер" in txt
            or "гиперкр" in txt
            or "supercruise assist" in raw_cf
            or "выровняйтесь" in txt
            or "align with target" in raw_cf
        ):
            return True, obs.text
    return False, ""


def inspect_nav_popup_sca_state(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
) -> str:
    """Inspect the Left Nav Panel station action popup when the SCA button is focused.

    Returns:
      - 'already_on' if the highlighted button says Deactivate / Деактивировать / Отключить SCA
      - 'can_enable' if the button says Enable / Включить / Зафиксировать и использовать помощь
      - 'unknown' if OCR was inconclusive
    """
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return "unknown"
    ih, iw = img.shape[:2]
    crop = _crop(img, scale_rect([480, 520, 1680, 1040], (ih, iw), BASE_HW))
    ch, cw = crop.shape[:2]
    if ch < 80 or cw < 200:
        return "unknown"
    rot = cv2.warpAffine(crop, cv2.getRotationMatrix2D((cw / 2.0, ch / 2.0), -2.4, 1.0), (cw, ch))
    sy = ch / 520.0
    strips = [
        cv2.resize(rot[max(0, int(y * sy)):min(ch, int((y + 46) * sy)), :], None, fx=1.5, fy=1.5, interpolation=cv2.INTER_CUBIC)
        for y in (90, 135, 180, 225, 270, 315, 360, 405)
    ]
    vals = ocr_batch(strips)
    if not vals:
        return "unknown"
    joined_ru = " ".join(normalize_ui_text(v.text) for v in vals if v.confidence >= 0.60)
    joined_en = " ".join(v.text.casefold() for v in vals if v.confidence >= 0.60)
    if any(tok in joined_ru for tok in ("деактив", "отключ", "выключ")) or any(tok in joined_en for tok in ("deactiv", "disable")):
        return "already_on"
    if any(tok in joined_ru for tok in ("помощ", "гиперкр", "включ")) or any(tok in joined_en for tok in ("supercruise", "assist")):
        return "can_enable"
    return "unknown"


def detect_hardpoints_warning_banner(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
) -> tuple[bool, str]:
    """Detect 'FSD не включен: выпущены гнезда' / 'Hardpoints deployed' warning in upper-right HUD."""
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return False, ""
    ih, iw = img.shape[:2]
    crop = _crop(img, scale_rect([1620, 220, 2460, 520], (ih, iw), BASE_HW))
    ch, cw = crop.shape[:2]
    if ch < 50 or cw < 120:
        return False, ""
    rot = cv2.warpAffine(crop, cv2.getRotationMatrix2D((cw / 2.0, ch / 2.0), -10.5, 1.0), (cw, ch))
    sy = ch / 300.0
    strips = [
        rot[max(0, int(y * sy)):min(ch, int((y + 58) * sy)), :]
        for y in (45, 95, 145, 195)
    ]
    vals = ocr_batch([s for s in strips if s.size])
    if not vals:
        return False, ""
    for obs in vals:
        txt = normalize_ui_text(obs.text)
        raw_cf = obs.text.casefold()
        if obs.confidence >= 0.60 and (
            "выпущены гнезд" in txt
            or ("выпущен" in txt and "гнезд" in txt)
            or "hardpoints" in raw_cf
        ):
            return True, obs.text
    return False, ""


def detect_inside_station_or_adc_banner(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
) -> tuple[bool, str]:
    """Detect center-lower HUD banners indicating ship is still inside the station/airlock or under ADC control:
    'Покинуть станцию - 4:03', 'Ожидание в очереди', 'Автозапуск', 'Leave station', 'Waiting in queue', 'Auto Launch'.
    """
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return False, ""
    ih, iw = img.shape[:2]
    bands = (
        [1080, 1058, 1480, 1122],
        [1060, 995, 1500, 1062],
    )
    crops = []
    for box in bands:
        c = _crop(img, scale_rect(box, (ih, iw), BASE_HW))
        if c.size > 0:
            crops.append(c)
    if not crops:
        return False, ""
    vals = ocr_batch(crops)
    if not vals:
        return False, ""
    for obs in vals:
        txt = normalize_ui_text(obs.text)
        raw_cf = obs.text.casefold()
        if obs.confidence >= 0.55 and (
            "покину" in txt
            or "станц" in txt
            or "стани" in txt
            or "очеред" in txt
            or "автозапуск" in txt
            or "leave station" in raw_cf
            or "in queue" in raw_cf
            or "auto launch" in raw_cf
        ):
            return True, obs.text
    return False, ""


def detect_planetary_horizon_roll(img: np.ndarray) -> tuple[float, float] | None:
    """Estimate roll tilt of the planetary artificial horizon pitch-ladder in normal space.

    Inspects the orange pitch-ladder bars in the central windshield annulus while masking out
    the top-center heading readout box and the inner center text-banner zone (e.g.
    'Центрироваться на курс отхода' / 'Ускориться для включения FSD').

    Returns (tilt_deg, confidence) where tilt_deg is in (-90.0, +90.0] (modulo 180 deg):
      - tilt_deg < 0: horizon slopes up-right -> ship is banked RIGHT (clockwise) -> RollLeftButton
      - tilt_deg > 0: horizon slopes down-right -> ship is banked LEFT (counter-clockwise) -> RollRightButton
      - |tilt_deg| <= 8: horizon is level (upright 0 deg or inverted 180 deg)
    Returns None when no coherent pitch-ladder bars are visible (fail-soft).
    """
    if not isinstance(img, np.ndarray) or img.ndim != 3 or img.shape[2] != 3 or img.dtype != np.uint8:
        return None
    ih, iw = img.shape[:2]
    if ih < 200 or iw < 320:
        return None

    x0, y0 = int(round(iw * 0.34)), int(round(ih * 0.34))
    x1, y1 = int(round(iw * 0.61)), int(round(ih * 0.64))
    roi = img[y0:y1, x0:x1]
    if roi.size == 0:
        return None

    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array([5, 110, 110], dtype=np.uint8), np.array([32, 255, 255], dtype=np.uint8))

    # Exclude top-center heading readout box ([197] / [237] / [258])
    hx0 = max(0, int(round(iw * 0.470)) - x0)
    hx1 = min(roi.shape[1], int(round(iw * 0.530)) - x0)
    hy1 = max(0, int(round(ih * 0.415)) - y0)
    if hy1 > 0 and hx1 > hx0:
        mask[0:hy1, hx0:hx1] = 0

    # Exclude inner windshield disk where center FSD/SCA warning banners appear;
    # the planetary pitch-ladder bars lie outside this radius at all roll angles.
    cx = int(round(iw * 0.50)) - x0
    cy = int(round(ih * 0.50)) - y0
    rad_px = max(12, int(round(iw * 0.054)))
    cv2.circle(mask, (cx, cy), rad_px, 0, -1)

    scale = min(iw / 1280.0, ih / 800.0)
    min_comp_diag = max(14.0, 18.0 * scale)
    max_thin_px = max(4, int(round(4.5 * scale)))
    max_comp_area = max(500, int(round(4500.0 * scale * scale)))

    num, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    clean = np.zeros_like(mask)
    for i in range(1, num):
        cw = int(stats[i, cv2.CC_STAT_WIDTH])
        ch = int(stats[i, cv2.CC_STAT_HEIGHT])
        area = int(stats[i, cv2.CC_STAT_AREA])
        if math.hypot(cw, ch) < min_comp_diag or area > max_comp_area:
            continue
        fill = area / max(1.0, float(cw * ch))
        if min(cw, ch) <= max_thin_px or fill <= 0.36:
            clean[labels == i] = 255

    min_len = max(13, int(round(16.0 * scale)))
    max_gap = max(2, int(round(3.0 * scale)))
    thresh = max(12, int(round(15.0 * scale)))
    lines = cv2.HoughLinesP(clean, 1, np.pi / 180.0, threshold=thresh, minLineLength=min_len, maxLineGap=max_gap)
    if lines is None:
        return None

    segs: list[tuple[float, float]] = []
    for x_1, y_1, x_2, y_2 in lines[:, 0]:
        dx, dy = float(x_2 - x_1), float(y_2 - y_1)
        ln = math.hypot(dx, dy)
        if ln < min_len:
            continue
        ang = math.degrees(math.atan2(dy, dx))
        if ang <= -90.0:
            ang += 180.0
        elif ang > 90.0:
            ang -= 180.0
        segs.append((ang, ln))

    if len(segs) < 2:
        return None

    best_w = 0.0
    best_center = 0.0
    for a0, _ in segs:
        w = sum(ln for a, ln in segs if abs(((a - a0 + 90.0) % 180.0) - 90.0) <= 7.0)
        if w > best_w:
            best_w = w
            best_center = a0

    total_w = sum(ln for _, ln in segs)
    frac = best_w / max(1e-6, total_w)
    if frac < 0.60 or best_w < (min_len * 2.5):
        return None

    cs = 0.0
    sn = 0.0
    cnt = 0
    for a, ln in segs:
        if abs(((a - best_center + 90.0) % 180.0) - 90.0) <= 7.0:
            rad = math.radians(2.0 * a)
            cs += ln * math.cos(rad)
            sn += ln * math.sin(rad)
            cnt += 1
    if cnt < 2:
        return None

    mean_ang = 0.5 * math.degrees(math.atan2(sn, cs))
    if mean_ang <= -90.0:
        mean_ang += 180.0
    elif mean_ang > 90.0:
        mean_ang -= 180.0
    return round(float(mean_ang), 2), round(float(frac), 3)
