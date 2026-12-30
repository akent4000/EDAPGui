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
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Callable

import cv2
import numpy as np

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
            "item": [760, 495, 1328, 548],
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
        "name_quad": [[158, 1344], [520, 1300], [525, 1354], [163, 1398]],
        "name_dst_wh": [620, 72],
        "distance_rect": [485, 1105, 585, 1148],
        "distance_angle_deg": -6.0,
        "speed_rect": [1485, 1170, 1565, 1218],
        "speed_angle_deg": 14.0,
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

    has_services = _exact_text(row_obs[0], RU_QUICK_SERVICES, min_conf=0.85)
    has_launch = _exact_text(row_obs[1], RU_QUICK_AUTOLAUNCH, min_conf=0.85) or _exact_text(row_obs[1], RU_QUICK_LAUNCH, min_conf=0.85)
    station_ok = True if expected_station is None else _exact_text(title_obs, expected_station, min_conf=0.80)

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
        if pair and len(pair) == 2 and pair[0].confidence >= 0.80 and pair[1].confidence >= 0.80:
            combined = TextObs(
                f"{pair[0].text.strip()} {pair[1].text.strip()}".strip(),
                min(pair[0].confidence, pair[1].confidence),
            )
            if _exact_text(combined, expected_station, min_conf=0.80):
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

    # Check exact 'already full' Russian labels first
    for full_lbl in RU_SERVICE_FULL.get(kind, ()):
        if norm_txt == normalized(full_lbl):
            return {"recognized": True, "needed": False, "already_full": True, "cost": 0}

    # Check '<ServiceLabel> [|] <cost> кр.' (OCR may read '|', spaces, or omit the thin divider altogether)
    expected_lbl = normalized(RU_SERVICE_LABELS[kind][0])
    m = re.fullmatch(
        re.escape(expected_lbl) + r"[\s|]*([0-9]{1,9}|[0-9]{1,3}(?: [0-9]{3}){1,2})\s*[кk][рp]\.?",
        norm_txt,
    )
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

    src_quad = scale_quad(cr["name_quad"], (ih, iw), base_hw)
    dw, dh = cr["name_dst_wh"]
    dst_quad = np.float32([[0, 0], [dw, 0], [dw, dh], [0, dh]])
    name_crop = cv2.warpPerspective(img, cv2.getPerspectiveTransform(src_quad, dst_quad), (dw, dh))

    dist_crop = _crop(img, scale_rect(cr["distance_rect"], (ih, iw), base_hw))
    h, w = dist_crop.shape[:2]
    dist_rot = cv2.warpAffine(dist_crop, cv2.getRotationMatrix2D((w / 2, h / 2), float(cr["distance_angle_deg"]), 1.0), (w, h))
    dist_up = cv2.resize(dist_rot, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)

    spd_crop = _crop(img, scale_rect(cr["speed_rect"], (ih, iw), base_hw))
    spd_angle = float(cr.get("speed_angle_deg", 0.0))
    if abs(spd_angle) > 0.1:
        sh, sw = spd_crop.shape[:2]
        spd_crop = cv2.warpAffine(spd_crop, cv2.getRotationMatrix2D((sw / 2, sh / 2), spd_angle, 1.0), (sw, sh))
    spd_up = cv2.resize(spd_crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)

    vals = ocr_batch([name_crop, dist_up, spd_up])
    if not vals or len(vals) != 3:
        out["reason"] = "ocr_unavailable"
        return out
    n_obs, d_obs, s_obs = vals
    km = _parse_km_relaxed(d_obs, min_conf=0.75)
    spd = _parse_speed_relaxed(s_obs, min_conf=0.75)
    name_ok = _exact_text(n_obs, target_station, min_conf=0.80)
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
    if not (
        _exact_text(tab_o, RU_CONTACTS_TAB, min_conf=0.85)
        and _exact_text(row_o, target_station, min_conf=0.85, prefix=True)
        and _exact_text(hdr_o, target_station, min_conf=0.85)
        and _exact_text(act_o, RU_REQUEST_DOCKING, min_conf=0.85)
        and _exact_text(name_o, target_station, min_conf=0.85)
    ):
        out["reason"] = "contacts_exact_station_or_action_mismatch"
        return out
    km = quantity_km(dist_o)
    if km is None or not (0.0 < km <= 7.5):
        out["reason"] = f"contacts_range_outside_7.5km({km})"
        return out
    out.update(verified=True, range_km=km, reason="ok")
    return out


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
    qty_focused = qty_fill > 0.85 and act_fill < 0.10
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
    if not (
        _exact_text(v["station"], expected_station, min_conf=0.85)
        and _exact_text(v["heading"], heading_label, min_conf=0.85)
        and _exact_text(v["item"], expected_commodity_label, min_conf=0.70)
    ):
        out["reason"] = "modal_identity_mismatch"
        return out

    if not all(v[k].confidence >= 0.85 for k in ("qty", "unit", "balance", "cargo")):
        out["reason"] = "modal_numeric_low_confidence"
        return out

    amount = _parse_fraction(v["qty"].text)
    unit = unit_credits(v["unit"].text)
    bal = parse_credits(v["balance"].text)
    cargo = _parse_fraction(v["cargo"].text)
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

    if focus == "action" and not _exact_text(v["action_text"], btn_label, min_conf=0.85):
        out["reason"] = "modal_confirm_button_text_mismatch"
        return out

    out.update(verified=True, quantity=qty_val, quantity_max=amount[1], unit=unit, total=total, reason="ok")
    return out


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
        txt = obs.text.casefold()
        if obs.confidence >= 0.60 and ("затемн" in txt or "obscur" in txt):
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
    matched_tabs = sum(
        1 for o, toks in zip(tab_obs, expected_tab_tokens)
        if o.confidence >= 0.65 and any(tk in o.text.casefold() for tk in toks)
    )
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


def match_nav_station_name(ocr_text: str, confidence: float, expected_station: str) -> bool:
    """Strict fuzzy-safe matcher for Nav Panel station names (tolerates minor OCR punctuation/1-char drift)."""
    if not ocr_text or not expected_station or confidence < 0.65:
        return False
    got = normalized(ocr_text)
    want = normalized(expected_station)
    if not got or not want:
        return False
    if got == want or want in got:
        return True
    # Character-level similarity for minor Latin OCR hiccups (e.g. 'Port Sant Maur')
    from difflib import SequenceMatcher
    return SequenceMatcher(None, got, want).ratio() >= 0.86 and len(got) >= max(4, len(want) - 3)


def inspect_contacts_dock_fallback(
    img: np.ndarray,
    ocr_batch: Callable[[list[np.ndarray]], list[TextObs] | None],
    expected_station: str,
) -> dict:
    """Deskewed Left Panel Contacts verification for Panther & universal ships."""
    out = {"verified": False, "reason": "", "evidence": []}
    nav = inspect_nav_panel(img, ocr_batch)
    if not nav["panel_open"] or nav["active_tab"] != 2:
        out["reason"] = f"contacts_tab_not_active(tab={nav['active_tab']})"
        return out
    ih, iw = img.shape[:2]
    # Deskew the full Contacts body (x=360..1740, y=540..1120 at 2560x1600)
    body = _crop(img, scale_rect([360, 540, 1740, 1120], (ih, iw), BASE_HW))
    bh, bw = body.shape[:2]
    rot = cv2.warpAffine(body, cv2.getRotationMatrix2D((bw / 2.0, bh / 2.0), -2.4, 1.0), (bw, bh))
    sy = bh / 580.0
    sx = bw / 1380.0
    # Left contacts list top row + right detail header + right action button
    crops = [
        rot[int(35 * sy):int(110 * sy), int(40 * sx):int(680 * sx)],
        rot[int(35 * sy):int(120 * sy), int(700 * sx):int(1340 * sx)],
        rot[int(150 * sy):int(245 * sy), int(700 * sx):int(1340 * sx)],
        rot[int(235 * sy):int(330 * sy), int(700 * sx):int(1340 * sx)],
    ]
    crops = [cv2.resize(c, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC) for c in crops if c.size]
    vals = ocr_batch(crops)
    if not vals:
        out["reason"] = "ocr_unavailable"
        return out
    out["evidence"] = [asdict(v) for v in vals]
    has_stn = any(match_nav_station_name(v.text, v.confidence, expected_station) for v in vals[:2])
    has_req = any(
        v.confidence >= 0.65 and ("запросить стыковк" in v.text.casefold() or "request docking" in v.text.casefold())
        for v in vals[2:]
    )
    if has_stn and has_req:
        out["verified"] = True
        out["reason"] = "ok"
    else:
        out["reason"] = f"contacts_fallback_unverified(stn={has_stn},req={has_req})"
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
        txt = obs.text.casefold()
        if obs.confidence >= 0.65 and (
            "безопасн" in txt
            or "выйти из" in txt
            or "disengage" in txt
            or "safe disengage" in txt
        ):
            return True, obs.text
    return False, ""
