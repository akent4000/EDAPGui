"""Adapters for TradeLoopEngine: offline simulator, read-only preflight, and live runtime.

Three clean TradeLoopPorts implementations:
1. VirtualTradeLoopPorts   - Deterministic offline multi-cycle simulator & fault injector
                             (zero game/OS access; validates any route JSON).
2. ReadOnlyPreflightPorts  - Reads live local Elite Dangerous journal/Status/Cargo/Loadout
                             and HUD profile status with ZERO keyboard/mouse input.
3. LiveTradeLoopPorts      - Production Windows/EDAPGui adapter binding EDAutopilot,
                             OCR, StationApproachGuard, RangeGate, and Emergency Stop.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Callable

from EDAP_data import (
    Flags2GlideMode,
    Flags2InMulticrew,
    Flags2InTaxi,
    Flags2OnFoot,
    Flags2SupercruiseAssistActive,
    FlagsBeingInterdicted,
    FlagsCargoScoopDeployed,
    FlagsDocked,
    FlagsFlightAssistOff,
    FlagsFsdCharging,
    FlagsFsdCooldown,
    FlagsFsdJump,
    FlagsFsdMassLocked,
    FlagsHasLatLong,
    FlagsHardpointsDeployed,
    FlagsInMainShip,
    FlagsIsInDanger,
    FlagsLanded,
    FlagsLandingGearDown,
    FlagsOverHeating,
    FlagsScoopingFuel,
    FlagsSupercruise,
)
from night_docking_guard import DockingStop, RangeGate, RangeSample, wait_request_receipt
from docking_validation_lab import Station, normalized
from sc_approach_guard import ApproachStop, StationApproachGuard, exact_station_exit, identity, read_status
import ship_hud_runtime as shr
from trade_loop_config import CommodityOrder, StationEndpoint, TradeLoopRoute
from trade_loop_engine import (
    DockReceipt,
    JumpReceipt,
    LiveSnapshot,
    LoopHalt,
    MAX_PLANETARY_ESCAPE_ALTITUDE_DROP_M,
    MIN_SAFE_PLANETARY_ESCAPE_ALTITUDE_M,
    MIN_SAFE_PLANETARY_SC_ALTITUDE_M,
    MarketQuote,
    NormalRangeReading,
    RoutePlotReceipt,
    ServiceQuote,
    ServiceReceipt,
    StationExitReceipt,
    TARGET_PLANETARY_ESCAPE_SC_ALTITUDE_M,
    TARGET_PLANETARY_SURFACE_CLEAR_ALTITUDE_M,
    TradeReceipt,
    UndockReceipt,
)
from trade_loop_store import CheckpointStore
from trade_snapshot_adapter import Cursor, Rejected, initial_cursor, read_events, read_json, timestamp


DEFAULT_JOURNAL_DIR = Path.home() / "Saved Games" / "Frontier Developments" / "Elite Dangerous"
DEFAULT_GRAPHICS_DIR = Path.home() / "AppData" / "Local" / "Frontier Developments" / "Elite Dangerous" / "Options" / "Graphics"

SCOOPABLE_STAR_CLASSES: frozenset[str] = frozenset({"O", "B", "A", "F", "G", "K", "M"})

# Official Elite Dangerous Fuel Scoop max intake rates (kg/s) by (size 1..8, class 1=E..5=A)
_FUEL_SCOOP_RATES_KG_S: dict[tuple[int, int], float] = {
    (1, 1): 18.0, (1, 2): 24.0, (1, 3): 30.0, (1, 4): 36.0, (1, 5): 42.0,
    (2, 1): 32.0, (2, 2): 43.0, (2, 3): 54.0, (2, 4): 64.0, (2, 5): 75.0,
    (3, 1): 75.0, (3, 2): 101.0, (3, 3): 126.0, (3, 4): 151.0, (3, 5): 176.0,
    (4, 1): 147.0, (4, 2): 196.0, (4, 3): 245.0, (4, 4): 294.0, (4, 5): 343.0,
    (5, 1): 247.0, (5, 2): 330.0, (5, 3): 412.0, (5, 4): 494.0, (5, 5): 577.0,
    (6, 1): 376.0, (6, 2): 502.0, (6, 3): 627.0, (6, 4): 752.0, (6, 5): 878.0,
    (7, 1): 534.0, (7, 2): 712.0, (7, 3): 889.0, (7, 4): 1067.0, (7, 5): 1245.0,
    (8, 1): 720.0, (8, 2): 960.0, (8, 3): 1200.0, (8, 4): 1440.0, (8, 5): 1680.0,
}


def _fuel_scoop_limit_kg_s(module_items: list[str] | tuple[str, ...] | set[str]) -> float | None:
    """Resolve max Fuel Scoop intake rate (kg/s) for any Elite Dangerous scoop module (1E..8A)."""
    best: float | None = None
    for item in module_items:
        m = re.search(r"int_fuelscoop_size([1-8])_class([1-5])", str(item).casefold())
        if m:
            rate = _FUEL_SCOOP_RATES_KG_S.get((int(m.group(1)), int(m.group(2))))
            if rate is not None and (best is None or rate > best):
                best = rate
    return best


def is_scoopable_star_class(star_class: str) -> bool:
    """Return True if Elite journal StarClass is a KGBFOAM scoopable main-sequence/giant star."""
    s = str(star_class or "").strip().upper()
    if not s:
        return False
    return s in SCOOPABLE_STAR_CLASSES or s.split("_", 1)[0] in SCOOPABLE_STAR_CLASSES


def space_alignment_axes(pit, yaw, pitch_rate, yaw_rate, roll_rate, can_roll, *, behind=False, cap=1.3):
    """Concurrent flight controls for free space only, with bounded bank near the rim."""
    from smooth_alignment_candidate import compute_situational_roll
    if not (math.isfinite(pit) and math.isfinite(yaw)):
        raise LoopHalt("invalid_space_alignment_angles")
    axes = {}
    if abs(pit) > 2 or behind:
        axes["PitchUpButton" if pit >= 0 else "PitchDownButton"] = min(
            cap, max(0.35 if behind else 0.07, abs(pit)*0.72/pitch_rate))
    if abs(yaw) > 2:
        axes["YawRightButton" if yaw > 0 else "YawLeftButton"] = min(cap, max(0.07, abs(yaw)*0.72/yaw_rate))
    bank = compute_situational_roll(pit, yaw, behind) if can_roll else 0
    if bank:
        axes["RollRightButton" if bank > 0 else "RollLeftButton"] = min(cap, 0.85, max(0.15, abs(yaw)*0.55/roll_rate))
    return axes


def scoop_control(samples, limit_kg_s=None):
    """Samples are (monotonic seconds, heat %, fuel tonnes, displayed kg/s).
    Estimate heat slope and acceleration over two adjacent time windows.
    """
    t, heat, fuel, rate = samples[-1]
    if heat >= 82:
        return "clear", heat
    if heat >= 75:
        return "retreat", heat
    if len(samples) < 5:
        return "hold", heat
    a, b = samples[-5], samples[-3]
    dt1, dt2 = b[0]-a[0], t-b[0]
    if not (1.5 <= dt1 <= 4 and 1.5 <= dt2 <= 4):
        return "hold", heat
    v0, v1 = (b[1]-a[1])/dt1, (heat-b[1])/dt2
    accel = 2*(v1-v0)/(dt1+dt2)
    forecast = heat + 5*max(v1, 0) + 12.5*max(accel, 0)
    if forecast >= 78:
        return "retreat", forecast
    observed = (fuel-a[2])*1000/(t-a[0])
    if (forecast > 68 or rate is None or rate <= 0 or observed <= 0
            or abs(observed-rate) > max(8, rate*0.25)
            or (limit_kg_s and rate >= limit_kg_s * 0.985)):
        return "hold", forecast
    return "advance", forecast


def _arrival_star_class(records, system, address):
    """FSDTarget can already refer to the NEXT star on arrival."""
    arrival = None
    for rec in reversed(records):
        ev = rec.data
        kind = ev.get("event")
        if kind in ("Location", "Shutdown", "LoadGame"):
            return ""
        if kind == "FSDJump":
            if arrival is not None or not address or ev.get("SystemAddress") != address or ev.get("StarSystem") != system:
                return ""
            arrival = ev
            if ev.get("StarClass"):
                return str(ev["StarClass"])
        elif kind == "StartJump" and arrival is not None:
            if (ev.get("JumpType") == "Hyperspace" and ev.get("SystemAddress") == address
                    and ev.get("StarSystem") == system):
                return str(ev.get("StarClass") or "")
            return ""
    return ""


def _cursor_dict(c: Cursor) -> dict:
    return {"file": c.file, "offset": c.offset, "sequence": c.sequence, "anchor": c.anchor}


def _find_game_window() -> tuple[int, bool]:
    try:
        import win32gui
        hwnd = win32gui.FindWindow(None, "Elite - Dangerous (CLIENT)")
        fg = win32gui.GetForegroundWindow()
        return int(hwnd or 0), bool(hwnd and fg == hwnd)
    except Exception:
        return 0, False


def _read_stable_json(path: Path, retries: int = 4) -> dict:
    last_err = None
    for _ in range(retries):
        try:
            a = path.stat()
            raw = path.read_bytes()
            b = path.stat()
            if (a.st_size, a.st_mtime_ns) == (b.st_size, b.st_mtime_ns) and len(raw) == a.st_size:
                return json.loads(raw.decode("utf-8"))
        except Exception as exc:
            last_err = exc
        time.sleep(0.03)
    raise LoopHalt(f"failed_stable_json_read({path.name}): {last_err}")


def cancel_fsd_charge(journal_dir=DEFAULT_JOURNAL_DIR, *, keys=None, stop_owner=None, timeout=3.0):
    """Cancel only an observed, still active FSD charge. Never retry a toggle."""
    from EDAP_data import Flags2FsdHyperdriveCharging

    def sample():
        st = _read_stable_json(Path(journal_dir) / "Status.json")
        flags = st.get("Flags")
        if type(flags) is not int or not flags & FlagsInMainShip or flags & (FlagsDocked | FlagsFsdJump):
            raise LoopHalt("cannot_cancel_outside_ship_or_during_countdown")
        if st.get("GuiFocus") != 0 or not _find_game_window()[1]:
            raise LoopHalt("cancel_requires_foreground_cockpit")
        if not flags & FlagsFsdCharging:
            return None
        hyper = bool(st.get("Flags2", 0) & Flags2FsdHyperdriveCharging)
        if not hyper and (flags & FlagsSupercruise or "Flags2" not in st):
            raise LoopHalt("ambiguous_fsd_charge")
        return ("HyperSuperCombination" if hyper else "Supercruise", st.get("Destination"), bool(flags & FlagsSupercruise))

    before = sample()
    if before is None:
        return {"ok": True, "cancelled": False, "reason": "not_charging"}
    if stop_owner and stop_owner().get("active"):
        raise LoopHalt("autopilot_still_active")
    if keys is None:
        from EDKeys import EDKeys
        keys = EDKeys(lambda *args: None)
        keys.activate_window = False
    if not keys.keys.get(before[0]) or not keys.keys.get("SetSpeedZero"):
        raise LoopHalt("missing_cancel_keybinding")
    if sample() != before:
        raise LoopHalt("charge_changed_before_stop")
    keys.send("SetSpeedZero", hold=0.1)
    if sample() != before:
        raise LoopHalt("charge_changed_before_cancel")
    keys.send(before[0], hold=0.1)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.1)
        st = _read_stable_json(Path(journal_dir) / "Status.json")
        flags = st.get("Flags")
        if (type(flags) is not int or flags & FlagsFsdJump
                or bool(flags & FlagsSupercruise) != before[2]):
            raise LoopHalt("jump_started_during_cancel")
        if not flags & FlagsFsdCharging and not st.get("Flags2", 0) & Flags2FsdHyperdriveCharging:
            return {"ok": True, "cancelled": True, "binding": before[0]}
    raise LoopHalt("fsd_cancel_unconfirmed")


def _parse_planetary_altitude(status: dict) -> tuple[bool, float | None, bool]:
    """Extract planetary proximity flag and validated altitude (meters) from Status.json.

    Returns (has_planetary_context, altitude_m, altitude_invalid).
    """
    raw_flags = status.get("Flags", 0)
    has_lat_long = isinstance(raw_flags, int) and not isinstance(raw_flags, bool) and bool(raw_flags & FlagsHasLatLong)
    has_alt_key = "Altitude" in status
    if not has_lat_long and not has_alt_key:
        return False, None, False
    raw_alt = status.get("Altitude")
    if isinstance(raw_alt, bool) or not isinstance(raw_alt, (int, float)):
        return True, None, True
    alt_f = float(raw_alt)
    if not math.isfinite(alt_f) or alt_f < 0.0:
        return True, None, True
    return True, alt_f, False


def check_supercruise_safety(
    status: dict | None,
    *,
    context: str,
    min_planetary_altitude_m: float = MIN_SAFE_PLANETARY_SC_ALTITUDE_M,
) -> tuple[bool, str]:
    """Pure fail-closed Supercruise & planetary-altitude guard.

    Strictly distinguishes normal space from Supercruise and refuses:
    - unreadable/malformed Status.json flags;
    - docked/landed/glide or non-main-ship states;
    - any normal-space state (FlagsSupercruise == 0);
    - planetary proximity (FlagsHasLatLong or Altitude present) with undefined,
      non-finite, negative, or dangerously low altitude (< min_planetary_altitude_m).
    """
    if not isinstance(status, dict):
        return False, f"invalid_status_snapshot:{context}"
    raw_flags = status.get("Flags")
    if isinstance(raw_flags, bool) or not isinstance(raw_flags, int):
        return False, f"invalid_status_flags:{context}"
    raw_flags2 = status.get("Flags2", 0)
    if isinstance(raw_flags2, bool) or not isinstance(raw_flags2, int):
        return False, f"invalid_status_flags2:{context}"

    flags = int(raw_flags)
    flags2 = int(raw_flags2)
    if not (flags & FlagsInMainShip):
        return False, f"not_in_main_ship:{context}"
    if flags & (FlagsDocked | FlagsLanded):
        return False, f"ship_docked_or_landed:{context}"
    if flags2 & Flags2GlideMode:
        return False, f"planetary_glide_mode:{context}"

    planetary_ctx, alt_m, alt_invalid = _parse_planetary_altitude(status)
    if not (flags & FlagsSupercruise):
        if planetary_ctx:
            alt_desc = "undefined" if (alt_invalid or alt_m is None) else f"{alt_m:.0f}m"
            return False, f"normal_space_near_planet:{context}(alt={alt_desc})"
        return False, f"not_in_supercruise:{context}"

    if planetary_ctx:
        if alt_invalid or alt_m is None:
            return False, f"sc_planetary_altitude_undefined:{context}"
        if alt_m < float(min_planetary_altitude_m):
            return False, (
                f"sc_altitude_too_low_near_planet:{context}"
                f"(alt={alt_m:.0f}m<{float(min_planetary_altitude_m):.0f}m)"
            )
    return True, ""


def check_planetary_escape_eligibility(
    status: dict | None,
    *,
    context: str,
    min_altitude_m: float = MIN_SAFE_PLANETARY_ESCAPE_ALTITUDE_M,
) -> tuple[bool, str, float | None]:
    """Pure fail-closed precondition check for automated normal-space planetary escape.

    Requires normal space above a planet (FlagsHasLatLong, not FlagsSupercruise),
    main ship, not docked/landed/gliding/mass-locked, gear & cargo scoop retracted,
    no overheating/interdiction, and valid finite altitude >= min_altitude_m.
    """
    if not isinstance(status, dict):
        return False, f"planetary_escape_invalid_status:{context}", None
    raw_flags = status.get("Flags")
    raw_flags2 = status.get("Flags2", 0)
    if isinstance(raw_flags, bool) or not isinstance(raw_flags, int):
        return False, f"planetary_escape_invalid_flags:{context}", None
    if isinstance(raw_flags2, bool) or not isinstance(raw_flags2, int):
        return False, f"planetary_escape_invalid_flags2:{context}", None

    flags = int(raw_flags)
    flags2 = int(raw_flags2)
    is_landed = bool(flags & FlagsLanded)
    if not (flags & FlagsInMainShip):
        return False, f"planetary_escape_not_in_main_ship:{context}", None
    if flags & FlagsDocked:
        return False, f"planetary_escape_docked_at_station:{context}", None
    if flags2 & Flags2GlideMode:
        return False, f"planetary_escape_glide_mode:{context}", None
    if flags & FlagsSupercruise:
        return False, f"planetary_escape_already_in_supercruise:{context}", None
    if (flags & FlagsLandingGearDown) and not is_landed:
        return False, f"planetary_escape_landing_gear_deployed:{context}", None
    if flags & FlagsCargoScoopDeployed:
        return False, f"planetary_escape_cargo_scoop_deployed:{context}", None
    if flags & (FlagsOverHeating | FlagsBeingInterdicted):
        return False, f"planetary_escape_hazard_flags:{context}", None

    planetary_ctx, alt_m, alt_invalid = _parse_planetary_altitude(status)
    if not planetary_ctx or alt_invalid or alt_m is None:
        return False, f"planetary_escape_altitude_undefined:{context}", None
    if not is_landed and alt_m < float(min_altitude_m):
        return (
            False,
            f"planetary_escape_altitude_too_low:{context}(alt={alt_m:.0f}m<{float(min_altitude_m):.0f}m)",
            None,
        )
    return True, "", alt_m


def read_live_game_snapshot(
    journal_dir: Path = DEFAULT_JOURNAL_DIR,
    *,
    profiles_path: Path | None = None,
    require_fresh_status: bool = True,
    max_status_age_s: float = 5.0,
) -> LiveSnapshot:
    """Read-only snapshot of live Elite Dangerous session (ZERO input)."""
    journal_dir = Path(journal_dir)
    if not journal_dir.is_dir():
        raise LoopHalt(f"journal_directory_not_found: {journal_dir}")

    status_path = journal_dir / "Status.json"
    cargo_path = journal_dir / "Cargo.json"
    status = _read_stable_json(status_path)
    cargo = _read_stable_json(cargo_path) if cargo_path.is_file() else {"Count": 0, "Inventory": []}

    flags = int(status.get("Flags", 0))
    flags2 = int(status.get("Flags2", 0))
    docked = bool(flags & FlagsDocked)
    hwnd, fg_ok = _find_game_window()

    now = time.time()
    status_ts = timestamp(status.get("timestamp"))
    age_s = now - status_ts
    if require_fresh_status:
        # Elite Dangerous only rewrites Status.json when a flag/resource/UI
        # field actually changes; during quiet auto-launch, docking queue,
        # normal space drift, or docked idle it can stay unchanged for 10-300s.
        # When the live game window is present (hwnd > 0) and no Shutdown event
        # occurred in the journal, treat the stable snapshot as current.
        if hwnd > 0:
            if age_s < -5.0:
                raise LoopHalt(f"future_status_json(age={age_s:.1f}s)")
        elif not (-5.0 <= age_s <= max_status_age_s):
            raise LoopHalt(f"stale_status_json(age={age_s:.1f}s)")

    batch = read_events(journal_dir, initial_cursor(journal_dir), max_records=50_000)
    if batch.capped or batch.pending_line:
        raise LoopHalt("journal_unsettled_or_too_large")

    records = batch.records
    if records and records[-1].data.get("event") == "Shutdown":
        raise LoopHalt("game_session_shutdown_in_journal")
    load_game = next((r.data for r in reversed(records) if r.data.get("event") == "LoadGame"), None)
    loadout = next((r.data for r in reversed(records) if r.data.get("event") == "Loadout"), None)
    if not load_game or not loadout:
        raise LoopHalt("missing_loadgame_or_loadout_in_journal")

    loc_events = [r.data for r in records if r.data.get("event") in ("Location", "FSDJump", "Docked", "Undocked")]
    if not loc_events:
        raise LoopHalt("missing_location_event_in_journal")
    last_loc = loc_events[-1]
    system = str(last_loc.get("StarSystem") or "")
    system_addr = int(last_loc.get("SystemAddress") or 0)
    if not system or not system_addr:
        # Walk back for last event carrying StarSystem/SystemAddress
        for ev in reversed(loc_events):
            if ev.get("StarSystem") and ev.get("SystemAddress"):
                system = str(ev["StarSystem"])
                system_addr = int(ev["SystemAddress"])
                break

    station = None
    market_id = None
    normal_space_station = None
    last_undocked_market_id: int | None = None
    if docked:
        last_dock = next((r.data for r in reversed(records) if r.data.get("event") in ("Docked", "Location")), None)
        if last_dock and last_dock.get("StationName"):
            station = str(last_dock["StationName"])
            market_id = int(last_dock.get("MarketID") or 0) or None
    else:
        last_undock_ev = next(
            (r.data for r in reversed(records) if r.data.get("event") in ("Undocked", "Docked")),
            None,
        )
        if last_undock_ev and last_undock_ev.get("event") == "Undocked":
            mid_u = int(last_undock_ev.get("MarketID") or 0)
            if mid_u > 0:
                last_undocked_market_id = mid_u
        if not bool(flags & FlagsSupercruise):
            last_space_ev = next(
                (
                    r.data for r in reversed(records)
                    if r.data.get("event") in ("SupercruiseExit", "SupercruiseEntry", "FSDJump", "Location", "Undocked", "Docked")
                ),
                None,
            )
            if (
                last_space_ev
                and last_space_ev.get("event") == "SupercruiseExit"
                and last_space_ev.get("BodyType") == "Station"
                and int(last_space_ev.get("SystemAddress") or 0) == system_addr
                and last_space_ev.get("Body")
            ):
                normal_space_station = str(last_space_ev["Body"])

    modules = loadout.get("Modules") or []
    module_items = [str(m.get("Item", "")).casefold() for m in modules if isinstance(m, dict)]
    has_adc = any("dockingcomputer_advanced" in item for item in module_items)
    has_sca = any("supercruiseassist" in item for item in module_items)
    has_fuel_scoop = any("fuelscoop" in item for item in module_items)
    fsd_mod = next((m for m in modules if isinstance(m, dict) and m.get("Slot") == "FrameShiftDrive"), {})
    max_fuel_per_jump = float(fsd_mod.get("MaxFuelPerJump") or 8.0)
    max_jump_range_ly = float(loadout.get("MaxJumpRange") or 0.0)
    last_star_class = _arrival_star_class(records, system, system_addr)

    ship_type = str(loadout.get("Ship") or load_game.get("Ship") or "").casefold()
    ship_id = int(loadout.get("ShipID", load_game.get("ShipID", -1)))
    ship_ident = str(loadout.get("ShipIdent") or load_game.get("ShipIdent") or "")
    cargo_capacity = int(loadout.get("CargoCapacity") or 0)
    fuel_cap = float((loadout.get("FuelCapacity") or {}).get("Main") or 32.0)
    fuel_main = float((status.get("Fuel") or {}).get("FuelMain") or 0.0)
    hull_pct = float(loadout.get("HullHealth", 1.0)) * 100.0
    # Track post-Loadout RepairAll / HullDamage events since RepairAll does not emit a new Loadout
    loadout_idx = max(i for i, r in enumerate(records) if r.data.get("event") == "Loadout")
    for r in records[loadout_idx + 1:]:
        ev_name = r.data.get("event")
        if ev_name == "RepairAll":
            hull_pct = 100.0
        elif ev_name == "HullDamage" and isinstance(r.data.get("Health"), (int, float)):
            hull_pct = float(r.data["Health"]) * 100.0
    balance = int(status.get("Balance", load_game.get("Credits", 0)))

    inv_map: dict[str, int] = {}
    has_bad_cargo = False
    for entry in cargo.get("Inventory") or []:
        if not isinstance(entry, dict):
            continue
        cnt = int(entry.get("Count") or 0)
        if cnt <= 0:
            continue
        if entry.get("MissionID") is not None or int(entry.get("Stolen") or 0) > 0:
            has_bad_cargo = True
        name = str(entry.get("Name") or "").casefold()
        inv_map[name] = inv_map.get(name, 0) + cnt
    cargo_count = int(cargo.get("Count", sum(inv_map.values())))

    prof_name, prof_dict = shr.get_ship_hud_profile(ship_type, profiles_path)
    unsafe2 = Flags2OnFoot | Flags2InTaxi | Flags2InMulticrew
    planetary_ctx, alt_m, alt_invalid = _parse_planetary_altitude(status)

    dest_obj = status.get("Destination") or {}
    dest_sys_addr = int(dest_obj.get("System") or 0) or None
    departure = None
    if (last_undocked_market_id and not cargo_count and not inv_map and dest_sys_addr
            and dest_obj.get("Body") == 0 and last_loc.get("event") == "Undocked"
            and not flags & (FlagsFsdCharging | FlagsFsdJump | FlagsFsdCooldown |
                             FlagsHardpointsDeployed | FlagsCargoScoopDeployed | FlagsSupercruise)):
        source = next((e for e in reversed(loc_events[:-1]) if e.get("event") in
                       ("Docked", "Location", "FSDJump")), {})
        lock = next((r.data for r in reversed(records) if r.data.get("event") in
                     ("FSDTarget", "StartJump", "SupercruiseEntry", "FSDJump", "Docked",
                      "UnderAttack", "HullDamage", "Interdicted", "Died", "ShieldState")), {})
        nav_path = journal_dir / "NavRoute.json"
        if (source.get("event") == "Docked" and source.get("MarketID") == last_undocked_market_id
                and source.get("SystemAddress") == system_addr and source.get("StationName")
                and source["StationName"] == last_loc.get("StationName")
                and lock.get("event") == "FSDTarget" and lock.get("SystemAddress") == dest_sys_addr
                and lock.get("Name") == dest_obj.get("Name") and nav_path.is_file()):
            nodes = _read_stable_json(nav_path).get("Route") or []
            if (len(nodes) >= 2 and nodes[0].get("SystemAddress") == system_addr
                    and nodes[0].get("StarSystem") == system and nodes[1].get("SystemAddress") == dest_sys_addr
                    and nodes[1].get("StarSystem") == lock["Name"]):
                departure = StationEndpoint(system, system_addr, source["StationName"], last_undocked_market_id)

    star_exit = False
    if not docked and last_loc.get("event") == "FSDJump" and not flags & FlagsSupercruise:
        exit_ev = next((r.data for r in reversed(records) if r.data.get("event") in (
            "SupercruiseExit", "SupercruiseEntry", "FSDJump", "StartJump", "HullDamage",
            "HeatDamage", "UnderAttack", "Interdicted", "Died", "ShieldState")), {})
        star_exit = (exit_ev.get("event") == "SupercruiseExit" and exit_ev.get("BodyType") == "Star"
                     and exit_ev.get("BodyID") == 0 and exit_ev.get("SystemAddress") == system_addr
                     and exit_ev.get("StarSystem") == system and exit_ev.get("Body") == system)
    if (last_undocked_market_id and not cargo_count and not inv_map and dest_sys_addr
            and dest_obj.get("Body") == 0 and last_loc.get("event") == "FSDJump"
            and (flags & FlagsSupercruise or star_exit) and last_star_class
            and not flags & (FlagsFsdCharging | FlagsFsdJump | FlagsFsdCooldown | FlagsCargoScoopDeployed)):
        # A previous jump is already committed. Match the flown route prefix
        # against journal arrivals since undocking, then verify the next lock.
        undock_idx = max(i for i, ev in enumerate(loc_events) if ev.get("event") == "Undocked")
        flown = loc_events[undock_idx+1:]
        origin = loc_events[undock_idx-1] if undock_idx else {}
        # A replot in an intermediate system starts a new NavRoute prefix.
        # Require the journal replot between that arrival and the next jump.
        flight = [origin, *flown]
        jumps_since_plot = 0
        for rec in reversed(records):
            if rec.data is last_undock_ev:
                break
            if rec.data.get("event") == "NavRoute":
                flight = flight[-(jumps_since_plot+1):]
                break
            if rec.data.get("event") == "FSDJump":
                jumps_since_plot += 1
        nav_path = journal_dir / "NavRoute.json"
        nodes = (_read_stable_json(nav_path).get("Route") or []) if nav_path.is_file() else []
        lock = next((r.data for r in reversed(records) if r.data.get("event") in
                     ("FSDTarget", "UnderAttack", "HullDamage", "HeatDamage", "Interdicted", "Died", "ShieldState")
                     or (r.data.get("event") == "StartJump" and r.data.get("JumpType") != "Supercruise")), {})
        if (origin.get("event") == "Docked" and origin.get("MarketID") == last_undocked_market_id
                and origin.get("StationName") == last_undock_ev.get("StationName")
                and len(nodes) > len(flight) >= 2 and all(e.get("event") == "FSDJump" for e in flown)
                and all(n.get("SystemAddress") == e.get("SystemAddress") and n.get("StarSystem") == e.get("StarSystem")
                        for n, e in zip(nodes, flight))
                and lock.get("event") == "FSDTarget"
                and lock.get("SystemAddress") == dest_sys_addr == nodes[len(flight)].get("SystemAddress")
                and lock.get("Name") == dest_obj.get("Name") == nodes[len(flight)].get("StarSystem")
                and nodes[len(flight)-1].get("StarClass") == last_star_class):
            departure = StationEndpoint(system, system_addr, origin["StationName"], last_undocked_market_id)

    return LiveSnapshot(
        captured_wall=now,
        foreground=fg_ok,
        in_main_ship=bool(flags & FlagsInMainShip) and not bool(flags2 & unsafe2),
        docked=docked,
        supercruise=bool(flags & FlagsSupercruise),
        mass_locked=bool(flags & FlagsFsdMassLocked),
        interdicted=bool(flags & FlagsBeingInterdicted),
        in_danger=bool(flags & FlagsIsInDanger),
        overheating=bool(flags & FlagsOverHeating),
        gui_focus=int(status.get("GuiFocus", 0)),
        ship_type=ship_type,
        ship_id=ship_id,
        ship_ident=ship_ident,
        cargo_capacity=cargo_capacity,
        fuel_capacity=fuel_cap,
        fuel_main=fuel_main,
        max_fuel_per_jump=max_fuel_per_jump,
        hull_pct=hull_pct,
        balance=balance,
        cargo_count=cargo_count,
        cargo_items=inv_map,
        has_mission_or_stolen_cargo=has_bad_cargo,
        has_adc=has_adc,
        has_sca=has_sca,
        hud_profile_verified=bool(prof_dict.get("verified", False)),
        hud_profile_name=prof_name,
        system=system,
        system_address=system_addr,
        station=station,
        market_id=market_id,
        cursor=_cursor_dict(batch.cursor),
        has_lat_long=planetary_ctx,
        altitude_m=alt_m,
        altitude_invalid=alt_invalid,
        normal_space_station=normal_space_station,
        landed=bool(flags & FlagsLanded),
        landing_gear_down=bool(flags & FlagsLandingGearDown),
        last_undocked_market_id=last_undocked_market_id,
        destination_system_address=dest_sys_addr,
        has_fuel_scoop=has_fuel_scoop,
        max_jump_range_ly=max_jump_range_ly,
        unladen_mass=float(loadout.get("UnladenMass") or 0.0),
        verified_departure=departure,
        dropped_at_primary=star_exit,
        scoop_limit_kg_s=_fuel_scoop_limit_kg_s(module_items),
        last_star_class=last_star_class,
    )


def reconcile_checkpoint_with_journal(store: CheckpointStore, journal_dir: Path = DEFAULT_JOURNAL_DIR) -> dict:
    """Read-only reconciliation when a checkpoint stopped in UNCERTAIN_NEEDS_REVIEW."""
    st = store.state
    if st is None:
        return {"ok": False, "reason": "no_checkpoint_state"}
    if not st.pending_action:
        return {"ok": True, "status": st.status, "pending_action": None, "summary": "No pending action to reconcile."}

    pending = st.pending_action
    base = pending.get("baseline_cursor") or {}
    if not base.get("file"):
        return {"ok": False, "reason": "missing_baseline_cursor", "pending_action": pending}

    cursor = Cursor(
        file=base["file"],
        offset=int(base.get("offset", 0)),
        sequence=int(base.get("sequence", 0)),
        anchor=base.get("anchor"),
    )
    batch = read_events(Path(journal_dir), cursor, max_records=2000)
    kind = pending.get("kind", "")
    interesting = {
        "market_buy": ("MarketBuy",),
        "market_sell": ("MarketSell",),
        "undock": ("Undocked",),
        "dock_request": ("DockingRequested", "DockingGranted", "DockingDenied", "Docked"),
        "hyperspace_jump": ("StartJump", "FSDJump"),
        "service_refuel": ("RefuelAll",),
        "service_repair": ("RepairAll",),
        "service_restock": ("BuyAmmo",),
    }.get(kind, ())
    matched = [
        {"identity": r.identity, "event": r.data.get("event"), "data": r.data}
        for r in batch.records
        if r.data.get("event") in interesting
    ]
    return {
        "ok": True,
        "status": st.status,
        "pending_action": pending,
        "journal_events_after_baseline": matched,
        "landed_in_journal": len(matched) > 0,
        "latest_cursor": _cursor_dict(batch.cursor),
    }


# ---------------------------------------------------------------------------
# 1. Deterministic Offline Virtual Simulator Ports (works on ANY route JSON!)
# ---------------------------------------------------------------------------


class VirtualTradeLoopPorts:
    """Offline deterministic two-system simulator with optional fault injection."""

    def __init__(
        self,
        route: TradeLoopRoute,
        *,
        ship_type: str | None = None,
        cargo_capacity: int | None = None,
        starting_balance: int = 200_000_000,
        fuel_capacity: float = 64.0,
        initial_distance_km: float = 8.9,
        hops_per_leg: int = 2,
        crew_wage_pct: float = 0.0,
        fault: str | None = None,
        fault_on_cycle: int = 1,
        fault_on_leg: int = 0,
        log_cb: Callable[[str], None] | None = None,
        station_markets: dict[int, dict[str, MarketQuote]] | None = None,
        cached_markets: dict[int, dict[str, MarketQuote]] | None = None,
        has_fuel_scoop: bool = False,
        max_jump_range_ly: float = 24.0,
        autonomous_stations: list | None = None,
    ):
        self.route = route
        self._log_cb = log_cb
        self.logs: list[str] = []
        self.seq = 1
        self.ship_type = (ship_type or (route.ship.ship_type if route.ship.ship_type != "auto" else "panthermkii")).casefold()
        self.cargo_capacity = cargo_capacity or route.ship.cargo_capacity or 1200
        self.balance = starting_balance
        self.fuel_capacity = fuel_capacity
        self.fuel_main = fuel_capacity
        self.has_fuel_scoop = bool(has_fuel_scoop)
        self.max_jump_range_ly = float(max_jump_range_ly)
        self.autonomous_stations = list(autonomous_stations or [])
        self.blacklisted_pairs: set[tuple[int, int]] = set()
        self.scoop_count = 0
        self.hull_pct = 100.0
        self.cargo_items: dict[str, int] = {}
        self.system = route.outbound.origin.system
        self.system_address = route.outbound.origin.system_address
        self.station: str | None = route.outbound.origin.station
        self.market_id: int | None = route.outbound.origin.market_id
        self.docked = True
        self.supercruise = False
        self.mass_locked = False
        self.distance_km = initial_distance_km
        self.speed_mps = 0.0
        self.hops_per_leg = max(1, min(2, hops_per_leg))
        self.crew_wage_pct = crew_wage_pct
        self.fault = fault
        self.fault_on_cycle = fault_on_cycle
        self.fault_on_leg = fault_on_leg
        self.current_cycle = 1
        self.current_leg = 0
        self.halted = False
        self.halt_reason = ""
        self._stop_flag = False
        self._stop_reason = ""
        self.station_markets: dict[int, dict[str, MarketQuote]] = {
            int(mid): dict(items) for mid, items in (station_markets or {}).items()
        }
        self.cached_markets: dict[int, dict[str, MarketQuote]] = {
            int(mid): dict(items) for mid, items in (cached_markets or {}).items()
        }
        now_w = time.time()
        self.cached_market_times: dict[int, float] = {int(mid): now_w for mid in self.cached_markets}
        self.market_open: bool = False
        self.market_open_count: int = 0
        self.market_close_count: int = 0

    def _next_event_id(self, name: str) -> str:
        self.seq += 1
        return f"sim.journal:{self.seq}:{name}"

    def restore_station_menu(self, baseline: LiveSnapshot, guard: Callable) -> LiveSnapshot:
        current = self.snapshot()
        guard(current)
        if current.gui_focus != 0:
            raise LoopHalt("virtual_station_menu_not_ready")
        return current

    def _cursor(self) -> dict:
        return {"file": "sim.journal", "offset": self.seq * 128, "sequence": self.seq, "anchor": f"a{self.seq}"}

    def request_stop(self, reason: str = "user_stop") -> None:
        self._stop_flag = True
        self._stop_reason = reason

    def log(self, message: str) -> None:
        self.logs.append(message)
        if self._log_cb:
            self._log_cb(message)

    def should_stop(self) -> tuple[bool, str]:
        return self._stop_flag, self._stop_reason

    def emergency_halt(self, reason: str) -> None:
        self.halted = True
        self.halt_reason = reason
        self.speed_mps = 0.0

    def snapshot(self) -> LiveSnapshot:
        return LiveSnapshot(
            captured_wall=time.time(),
            foreground=True,
            in_main_ship=True,
            docked=self.docked,
            supercruise=self.supercruise,
            mass_locked=self.mass_locked,
            interdicted=(self.fault == "interdiction"),
            in_danger=False,
            overheating=(self.fault == "overheating"),
            gui_focus=0,
            ship_type=self.ship_type,
            ship_id=self.route.ship.ship_id if self.route.ship.ship_id is not None else 7,
            ship_ident=self.route.ship.ship_ident or "SIM-01",
            cargo_capacity=self.cargo_capacity,
            fuel_capacity=self.fuel_capacity,
            fuel_main=self.fuel_main,
            max_fuel_per_jump=6.5,
            hull_pct=self.hull_pct,
            balance=self.balance,
            cargo_count=sum(self.cargo_items.values()),
            cargo_items=dict(self.cargo_items),
            has_mission_or_stolen_cargo=False,
            has_adc=True,
            has_sca=True,
            hud_profile_verified=True,
            hud_profile_name=self.ship_type,
            system=self.system,
            system_address=self.system_address,
            station=self.station,
            market_id=self.market_id,
            cursor=self._cursor(),
            has_fuel_scoop=self.has_fuel_scoop,
            max_jump_range_ly=self.max_jump_range_ly,
            last_star_class="K",
        )

    def inspect_services(self, snap: LiveSnapshot) -> dict[str, ServiceQuote]:
        missing_fuel = max(0.0, self.fuel_capacity - self.fuel_main)
        refuel_cost = int(round(missing_fuel * 50)) if missing_fuel >= 0.2 else 0
        return {
            "refuel": ServiceQuote(needed=refuel_cost > 0, cost=refuel_cost, already_full=refuel_cost == 0),
            "repair": ServiceQuote(needed=False, cost=0, already_full=True),
            "restock": ServiceQuote(needed=False, cost=0, already_full=True),
        }

    def perform_service(self, kind: str, max_cost: int, snap: LiveSnapshot) -> ServiceReceipt:
        self.balance -= max_cost
        if kind == "refuel":
            self.fuel_main = self.fuel_capacity
        return ServiceReceipt(
            kind=kind,
            event_id=self._next_event_id(f"Service_{kind}"),
            cost=max_cost,
            balance_after=self.balance,
            fuel_after=self.fuel_main,
            hull_after=self.hull_pct,
            cursor=self._cursor(),
        )

    def close_market(self) -> None:
        if self.market_open:
            self.market_open = False
            self.market_close_count += 1

    def read_station_market(self, endpoint: StationEndpoint) -> dict[str, MarketQuote]:
        if not self.market_open:
            self.market_open = True
            self.market_open_count += 1
        if endpoint.market_id in self.station_markets:
            cur = self._cursor()
            mkt = {
                comm: MarketQuote(
                    market_id=endpoint.market_id,
                    station=endpoint.station,
                    commodity=q.commodity,
                    buy_price=q.buy_price,
                    sell_price=q.sell_price,
                    stock=q.stock,
                    demand=q.demand,
                    cursor=cur,
                    display_name=q.display_name or q.commodity,
                    illegal_elsewhere=q.illegal_elsewhere,
                    rare=q.rare,
                )
                for comm, q in self.station_markets[endpoint.market_id].items()
            }
            self.cached_markets[endpoint.market_id] = dict(mkt)
            self.cached_market_times[endpoint.market_id] = time.time()
            return mkt
        out: dict[str, MarketQuote] = {}
        for comm in (self.route.outbound.order.commodity, self.route.return_leg.order.commodity):
            q = self.open_and_read_market(endpoint, comm)
            out[q.commodity] = q
        self.cached_markets[endpoint.market_id] = dict(out)
        self.cached_market_times[endpoint.market_id] = time.time()
        return out

    def seed_cached_station_market(self, market_id: int, station: str, quotes: dict[str, MarketQuote]) -> None:
        """Seed station market cache (e.g. from Spansh forecast) when not yet visited live."""
        if quotes:
            self._save_station_market_cache(int(market_id), station, quotes)

    def blacklist_route(self, market_id_a: int, market_id_b: int, reason: str, cooldown_s: int = 7200) -> None:
        from autonomous_route_discovery import blacklist_route_pair

        blacklist_route_pair(
            self.blacklist_path,
            market_id_a,
            market_id_b,
            reason=reason,
            cooldown_s=cooldown_s,
        )

    def discover_better_route(
        self,
        *,
        snap: LiveSnapshot,
        current_route: TradeLoopRoute,
        current_cycle_profit: int,
        current_cycle_seconds: float,
    ):
        from autonomous_route_discovery import (
            evaluate_route_switch,
            fetch_spansh_stations,
            load_route_blacklist,
        )

        auto = current_route.autonomous
        dyn = current_route.dynamic_trade
        blacklist = load_route_blacklist(self.blacklist_path)
        self.log(
            f"[AUTO] Querying Spansh around {snap.system} "
            f"(radius={auto.search_radius_ly:.0f} ly, arrival<={auto.max_arrival_ls} ls, "
            f"max_age={auto.max_market_age_hours:.0f}h)..."
        )
        stations = fetch_spansh_stations(
            snap.system,
            search_radius_ly=auto.search_radius_ly,
            max_arrival_ls=auto.max_arrival_ls,
            require_large_pad=True,
            allow_planetary=auto.allow_planetary,
            allow_carriers=auto.allow_carriers,
            max_market_age_hours=auto.max_market_age_hours,
            require_refuel_service=True,
            max_stations=180,
        )
        self.log(f"[AUTO] Retrieved {len(stations)} fresh eligible stations from Spansh")
        spendable = max(0, snap.balance - current_route.limits.credit_reserve)
        cur_pair = (
            current_route.outbound.origin.market_id,
            current_route.outbound.destination.market_id,
        )
        return evaluate_route_switch(
            stations,
            current_market_id=snap.market_id,
            current_pair_market_ids=cur_pair,
            cargo_capacity=snap.cargo_capacity,
            spendable_credits=spendable,
            laden_jump_range_ly=snap.laden_jump_range_ly,
            unladen_jump_range_ly=snap.max_jump_range_ly or None,
            fuel_capacity=snap.fuel_capacity,
            max_fuel_per_jump=snap.max_fuel_per_jump,
            min_fuel_tons=current_route.ship.min_fuel_tons,
            has_fuel_scoop=snap.has_fuel_scoop,
            current_cycle_profit=current_cycle_profit,
            current_cycle_seconds=current_cycle_seconds,
            min_cycle_profit=dyn.min_cycle_profit,
            min_leg_profit_per_ton=dyn.min_leg_profit_per_ton,
            max_commodities_per_leg=dyn.max_commodities_per_leg,
            max_loop_leg_ly=auto.max_loop_leg_ly,
            max_relocation_hops=auto.max_relocation_hops,
            horizon_cycles=auto.horizon_cycles,
            min_switch_net_gain=auto.min_switch_net_gain,
            min_switch_ratio=auto.min_switch_ratio,
            blacklist=blacklist,
        )

    def get_cached_station_market(
        self, endpoint: StationEndpoint, *, max_age_s: float | None = None
    ) -> dict[str, MarketQuote] | None:
        cached = self.cached_markets.get(endpoint.market_id)
        if not cached:
            return None
        ttl = (
            float(max_age_s)
            if max_age_s is not None
            else float(self.route.dynamic_trade.market_cache_max_age_s)
        )
        ts = self.cached_market_times.get(endpoint.market_id)
        if ts is None or (time.time() - ts) > ttl or (time.time() - ts) < -60.0:
            return None
        return dict(cached)

    def open_and_read_market(self, endpoint: StationEndpoint, commodity: str) -> MarketQuote:
        if endpoint.market_id in self.station_markets and commodity in self.station_markets[endpoint.market_id]:
            q = self.station_markets[endpoint.market_id][commodity]
            res = MarketQuote(
                market_id=endpoint.market_id,
                station=endpoint.station,
                commodity=q.commodity,
                buy_price=q.buy_price,
                sell_price=q.sell_price,
                stock=q.stock,
                demand=q.demand,
                cursor=self._cursor(),
                display_name=q.display_name or q.commodity,
                illegal_elsewhere=q.illegal_elsewhere,
                rare=q.rare,
            )
            self.cached_markets.setdefault(endpoint.market_id, {})[commodity] = res
            return res
        # Pick order prices cleanly from outbound or return leg
        order = self.route.outbound.order if commodity == self.route.outbound.order.commodity else self.route.return_leg.order
        buy_p = order.max_buy_price - min(200, max(0, (order.min_sell_price - order.max_buy_price) // 4))
        sell_p = order.min_sell_price + 150
        if self.fault == "overpriced_buy" and endpoint.same_station(self.route.outbound.origin):
            buy_p = order.max_buy_price + 500
        if self.fault == "low_sell_price" and endpoint.same_station(self.route.outbound.destination):
            sell_p = max(1, order.min_sell_price - 500)
        return MarketQuote(
            market_id=endpoint.market_id,
            station=endpoint.station,
            commodity=commodity,
            buy_price=buy_p,
            sell_price=sell_p,
            stock=50_000,
            demand=50_000,
            cursor=self._cursor(),
            display_name=order.display_name,
        )

    def execute_market_trade(
        self,
        *,
        endpoint: StationEndpoint,
        side: str,
        order: CommodityOrder,
        quantity: int,
        expected_unit_price: int,
        expected_balance: int,
        expected_cargo: int,
        cargo_capacity: int,
        wait_timeout_s: float,
        keep_market_open: bool = False,
    ) -> TradeReceipt:
        if not self.market_open:
            self.market_open = True
            self.market_open_count += 1
        if self.fault == "crash_mid_buy" and side == "buy":
            raise RuntimeError("simulated_crash_after_buy_issued")
        total = quantity * expected_unit_price
        wage = 0
        if side == "buy":
            self.balance -= total
            self.cargo_items[order.commodity] = self.cargo_items.get(order.commodity, 0) + quantity
            if endpoint.market_id in self.station_markets and order.commodity in self.station_markets[endpoint.market_id]:
                old_q = self.station_markets[endpoint.market_id][order.commodity]
                self.station_markets[endpoint.market_id][order.commodity] = MarketQuote(
                    market_id=old_q.market_id,
                    station=old_q.station,
                    commodity=old_q.commodity,
                    buy_price=old_q.buy_price,
                    sell_price=old_q.sell_price,
                    stock=max(0, old_q.stock - quantity),
                    demand=old_q.demand,
                    cursor=old_q.cursor,
                    display_name=old_q.display_name,
                    illegal_elsewhere=old_q.illegal_elsewhere,
                    rare=old_q.rare,
                )
            ev = "MarketBuy"
        else:
            wage = int(round(total * self.crew_wage_pct))
            self.balance += total - wage
            self.cargo_items.pop(order.commodity, None)
            ev = "MarketSell"
        bad_market = endpoint.market_id + 99 if (self.fault == "wrong_market_receipt" and side == "buy") else endpoint.market_id
        if not keep_market_open:
            self.close_market()
        return TradeReceipt(
            side=side,
            event_id=self._next_event_id(ev),
            market_id=bad_market,
            commodity=order.commodity,
            quantity=quantity,
            unit_price=expected_unit_price,
            total=total,
            crew_wage=wage,
            balance_after=self.balance,
            cargo_after=sum(self.cargo_items.values()),
            cursor=self._cursor(),
        )

    def plot_system_route(self, destination: StationEndpoint, max_hops: int) -> RoutePlotReceipt:
        hops = min(self.hops_per_leg, max_hops)
        if hops <= 1:
            systems = (self.system, destination.system)
        else:
            mids = tuple(f"Midway Sector {self.seq}-{i}" for i in range(1, hops))
            systems = (self.system,) + mids + (destination.system,)
        return RoutePlotReceipt(
            route_systems=systems,
            hops=hops,
            nav_route_event_id=self._next_event_id("NavRoute"),
            fsd_target_event_id=self._next_event_id("FSDTarget"),
            cursor=self._cursor(),
        )

    def discover_better_route(
        self,
        *,
        snap: LiveSnapshot,
        current_route: TradeLoopRoute,
        current_cycle_profit: int,
        current_cycle_seconds: float,
    ):
        from autonomous_route_discovery import evaluate_route_switch

        auto = current_route.autonomous
        dyn = current_route.dynamic_trade
        spendable = max(0, snap.balance - current_route.limits.credit_reserve)
        cur_pair = (
            current_route.outbound.origin.market_id,
            current_route.outbound.destination.market_id,
        )
        return evaluate_route_switch(
            self.autonomous_stations,
            current_market_id=snap.market_id,
            current_pair_market_ids=cur_pair,
            cargo_capacity=snap.cargo_capacity,
            spendable_credits=spendable,
            laden_jump_range_ly=snap.laden_jump_range_ly,
            unladen_jump_range_ly=snap.max_jump_range_ly or None,
            fuel_capacity=snap.fuel_capacity,
            max_fuel_per_jump=snap.max_fuel_per_jump,
            min_fuel_tons=current_route.ship.min_fuel_tons,
            has_fuel_scoop=snap.has_fuel_scoop,
            current_cycle_profit=current_cycle_profit,
            current_cycle_seconds=current_cycle_seconds,
            min_cycle_profit=dyn.min_cycle_profit,
            min_leg_profit_per_ton=dyn.min_leg_profit_per_ton,
            max_commodities_per_leg=dyn.max_commodities_per_leg,
            max_loop_leg_ly=auto.max_loop_leg_ly,
            max_relocation_hops=auto.max_relocation_hops,
            horizon_cycles=auto.horizon_cycles,
            min_switch_net_gain=auto.min_switch_net_gain,
            min_switch_ratio=auto.min_switch_ratio,
            blacklist=self.blacklisted_pairs,
        )

    def blacklist_route(self, market_id_a: int, market_id_b: int, reason: str, cooldown_s: int = 7200) -> None:
        a, b = int(market_id_a), int(market_id_b)
        self.blacklisted_pairs.add((min(a, b), max(a, b)))

    def _clear_mass_lock(self, ap, *, timeout_s: float = 45.0, extra_clear_s: float = 6.0) -> LiveSnapshot:
        """Actively clear station mass-lock (SetSpeed75 until !mass_locked + extra separation margin -> SetSpeedZero)."""
        from EDAP_data import FlagsLandingGearDown
        started = time.monotonic()
        last_cmd = 0.0
        sent_any = False
        cleared_since: float | None = None
        start_hull = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False).hull_pct
        try:
            while time.monotonic() - started < timeout_s:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_clearing_masslock: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt("game_foreground_lost_clearing_masslock", status="STOPPED")
                cur = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                # Ignore benign station-zone proximity/speeding FlagsIsInDanger; halt on real hazards only.
                if cur.interdicted or cur.overheating or cur.hull_pct < start_hull - 0.5:
                    raise LoopHalt("real_hazard_clearing_masslock", status="BLOCKED")
                now = time.monotonic()
                if not cur.docked and not cur.mass_locked:
                    if extra_clear_s <= 0.0:
                        if sent_any:
                            ap.keys.send("SetSpeedZero", repeat=2)
                            ap.speed_demand = None
                        return cur
                    if cleared_since is None:
                        cleared_since = now
                        self.log(
                            f"Station mass-lock cleared — flying {extra_clear_s:.0f}s extra margin away from station..."
                        )
                    if (now - cleared_since) >= extra_clear_s:
                        if sent_any:
                            ap.keys.send("SetSpeedZero", repeat=2)
                            ap.speed_demand = None
                        return cur
                else:
                    cleared_since = None
                st_raw = _read_stable_json(self.journal_dir / "Status.json")
                if bool(int(st_raw.get("Flags", 0)) & FlagsLandingGearDown):
                    raise LoopHalt("landing_gear_still_down_in_masslock")
                if now - last_cmd >= 3.0:
                    if not sent_any:
                        self.log("Clearing station mass-lock: SetSpeed75 until mass-lock clears...")
                    ap.keys.send("SetSpeed75", hold=0.15)
                    sent_any = True
                    last_cmd = now
                time.sleep(0.25)
            raise LoopHalt("masslock_clear_boost_timeout", status="UNCERTAIN_NEEDS_REVIEW")
        finally:
            if sent_any:
                try:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    ap.speed_demand = None
                except Exception:
                    pass

    def request_undock_and_clear(self, origin: StationEndpoint, queue_timeout_s: int) -> UndockReceipt:
        self.docked = False
        self.station = None
        self.market_id = None
        self.mass_locked = False
        return UndockReceipt(
            event_id=self._next_event_id("Undocked"),
            station=origin.station,
            market_id=origin.market_id,
            cursor=self._cursor(),
        )

    def align_and_jump(self, next_system: str, jump_timeout_s: int) -> JumpReceipt:
        used = 3.2
        self.fuel_main = max(0.0, self.fuel_main - used)
        self.system = next_system
        if next_system.casefold() == self.route.outbound.destination.system.casefold():
            self.system_address = self.route.outbound.destination.system_address
        elif next_system.casefold() == self.route.outbound.origin.system.casefold():
            self.system_address = self.route.outbound.origin.system_address
        else:
            auto_match = next(
                (st.system_address for st in self.autonomous_stations if st.system.casefold() == next_system.casefold()),
                None,
            )
            self.system_address = auto_match if auto_match is not None else (999_000_000 + self.seq)
        self.supercruise = True
        return JumpReceipt(
            event_id=self._next_event_id("FSDJump"),
            target_system=next_system,
            target_address=self.system_address,
            fuel_used=used,
            fuel_after=self.fuel_main,
            cursor=self._cursor(),
        )

    def seed_cached_station_market(self, market_id: int, station: str, quotes: dict[str, MarketQuote]) -> None:
        self.cached_markets[int(market_id)] = dict(quotes)
        self.cached_market_times[int(market_id)] = time.time()

    def clear_star_after_jump(self, *, star_class: str = "") -> None:
        fs = self.route.fuel_scoop
        if (
            fs.enabled
            and getattr(self, "has_fuel_scoop", False)
            and is_scoopable_star_class(star_class or "K")
            and self.fuel_capacity > 0
            and (self.fuel_main / self.fuel_capacity) * 100.0 < fs.scoop_below_pct
        ):
            target_t = self.fuel_capacity * (fs.scoop_target_pct / 100.0)
            self.fuel_main = min(self.fuel_capacity, max(self.fuel_main, target_t))
            self.scoop_count += 1
            self.log(f"[SIM] Fuel Scoop refilled tank to {self.fuel_main:.2f}/{self.fuel_capacity:.2f}t")
            return
        self.fuel_main = max(0.0, self.fuel_main - 0.05)

    def _try_collect_station_exit_receipt(
        self,
        ap,
        base_cursor: Cursor,
        destination: StationEndpoint,
        *,
        wait_s: float = 3.5,
    ) -> StationExitReceipt | None:
        """If Supercruise ended because native SCA cleanly dropped at destination station, return its receipt."""
        deadline = time.monotonic() + max(0.2, float(wait_s))
        cur = base_cursor
        drop_rec = None
        exit_rec = None
        target_cf = destination.station.casefold()
        while time.monotonic() < deadline:
            batch = read_events(self.journal_dir, cur, max_records=300)
            if not batch.capped and not batch.pending_line and batch.cursor.file == cur.file:
                for rec in batch.records:
                    ev = rec.data.get("event")
                    if ev == "SupercruiseDestinationDrop":
                        drop_rec = rec
                    elif ev == "SupercruiseExit":
                        exit_rec = rec
                cur = batch.cursor
            if exit_rec is not None:
                break
            time.sleep(0.2)
        if exit_rec is None:
            return None
        if (
            exit_rec.data.get("BodyType") != "Station"
            or int(exit_rec.data.get("SystemAddress", 0)) != destination.system_address
            or str(exit_rec.data.get("Body", "")).casefold() != target_cf
        ):
            return None
        market_id = int(drop_rec.data.get("MarketID", 0)) if drop_rec is not None else destination.market_id
        if market_id != destination.market_id:
            return None
        ap.keys.send("SetSpeedZero", repeat=2)
        ap.speed_demand = None
        self.log(f"Native Supercruise Assist completed station drop at {destination.station} during alignment!")
        return StationExitReceipt(
            drop_event_id=drop_rec.identity if drop_rec is not None else exit_rec.identity,
            exit_event_id=exit_rec.identity,
            system=str(exit_rec.data.get("StarSystem", "")),
            system_address=int(exit_rec.data.get("SystemAddress", 0)),
            station=str(exit_rec.data.get("Body", "")),
            market_id=market_id,
            body_id=int(exit_rec.data.get("BodyID", 0)),
            cursor=_cursor_dict(cur),
        )

    def select_and_approach_station(
        self,
        destination: StationEndpoint,
        *,
        use_sca: bool,
        timeout_s: int,
        allow_occlusion_bypass: bool,
    ) -> StationExitReceipt:
        if self.fault == "planet_occlusion":
            raise LoopHalt("sc_approach_stopped: dashed/occluded station marker")
        self.supercruise = False
        self.distance_km = 8.9  # realistic >7.5 km SC exit!
        self.speed_mps = 0.0
        return StationExitReceipt(
            drop_event_id=self._next_event_id("SupercruiseDestinationDrop"),
            exit_event_id=self._next_event_id("SupercruiseExit"),
            system=destination.system,
            system_address=destination.system_address,
            station=destination.station,
            market_id=destination.market_id,
            body_id=destination.body_id or 21,
            cursor=self._cursor(),
        )

    def read_normal_range(self, destination: StationEndpoint, *, require_settled_pair: bool) -> NormalRangeReading:
        return NormalRangeReading(
            distance_km=self.distance_km,
            speed_mps=self.speed_mps,
            verified=True,
            settled_pair=require_settled_pair and self.speed_mps <= 1.0,
        )

    def bounded_approach_step(self, destination: StationEndpoint, current_distance_km: float, target_km: float) -> NormalRangeReading:
        if self.fault == "approach_stalled":
            return NormalRangeReading(distance_km=current_distance_km, speed_mps=0.0, verified=True, settled_pair=False)
        self.distance_km = max(target_km, round(current_distance_km - 1.2, 2))
        self.speed_mps = 0.0
        return NormalRangeReading(distance_km=self.distance_km, speed_mps=0.0, verified=True, settled_pair=False)

    def request_docking_and_wait(self, destination: StationEndpoint, queue_timeout_s: int) -> DockReceipt:
        if self.fault == "dock_denied":
            raise LoopHalt("DockingDenied: Distance or NoSpace")
        self.docked = True
        self.station = destination.station
        self.market_id = destination.market_id
        return DockReceipt(
            request_event_id=self._next_event_id("DockingRequested"),
            grant_event_id=self._next_event_id("DockingGranted"),
            docked_event_id=self._next_event_id("Docked"),
            landing_pad=12,
            station=destination.station,
            market_id=destination.market_id,
            cursor=self._cursor(),
        )


# ---------------------------------------------------------------------------
# 2. Live Windows / EDAPGui Runtime Ports
# ---------------------------------------------------------------------------


class LiveTradeLoopPorts:
    """Production Windows/EDAPGui port adapter for TradeLoopEngine.

    Integrates:
    - Universal ship HUD/RPY profile (ship_hud_runtime)
    - Bounded stable Status/Journal reads (trade_snapshot_adapter)
    - Guarded SC approach & native SCA (sc_approach_guard)
    - Bounded controlled >7.5 km -> <=7.5 km approach + Contacts OCR + ADC (night_docking_guard)
    - Exact market OCR verification + journal reconciliation
    - Instant emergency stop hotkey & operator stop event
    """

    def __init__(
        self,
        route: TradeLoopRoute,
        *,
        journal_dir: Path = DEFAULT_JOURNAL_DIR,
        profiles_path: Path | None = None,
        stop_event: threading.Event | None = None,
        log_cb: Callable[[str], None] | None = None,
        run_dir: Path | None = None,
        market_cache_path: Path | None = None,
        key_event_cb: Callable | None = None,
    ):
        self.route = route
        self.journal_dir = Path(journal_dir)
        self.profiles_path = profiles_path
        self.stop_event = stop_event or threading.Event()
        self._stop_reason = ""
        self._log_cb = log_cb
        self._key_event_cb = key_event_cb
        self.run_dir = Path(run_dir) if run_dir is not None else None
        self.market_cache_path = (
            Path(market_cache_path)
            if market_cache_path is not None
            else Path(__file__).resolve().parent / "configs" / "market_snapshots.json"
        )
        self.blacklist_path = self.market_cache_path.parent / "autonomous_route_blacklist.json"
        self._ap = None
        self._ocr_model = None
        self._rt_models = None
        self._suppress_hotkey_until = 0.0
        self._hotkey_registered = False
        self._market_session_id: int | None = None
        self._market_active_tab: str | None = None
        self._market_cursor_row: int | None = None
        self._market_depleted_buys: set[str] = set()
        self._market_sold_non_consumer: set[str] = set()
        self._setup_emergency_hotkey()

    def _setup_emergency_hotkey(self) -> None:
        key = (self.route.safety.emergency_stop_hotkey or "end").strip()
        def _on_hotkey() -> None:
            # Ignore self-injected Key_End when EDAP sends CycleNextPanel
            if time.monotonic() < self._suppress_hotkey_until:
                return
            self.trigger_stop(f"hotkey:{key}")
        try:
            import keyboard
            keyboard.add_hotkey(key, _on_hotkey)
            self._hotkey_registered = True
        except Exception:
            self._hotkey_registered = False

    def close(self) -> None:
        if self._hotkey_registered:
            try:
                import keyboard
                keyboard.remove_hotkey(self.route.safety.emergency_stop_hotkey or "end")
            except Exception:
                pass
            self._hotkey_registered = False
        if self._ap is not None:
            try:
                self._ap.keys.release_all_keys()
            except Exception:
                pass
            try:
                self._ap.quit()
            except Exception:
                pass
            self._ap = None

    def trigger_stop(self, reason: str = "gui_stop") -> None:
        self._stop_reason = reason
        self.stop_event.set()

    def log(self, message: str) -> None:
        if self._log_cb:
            self._log_cb(message)

    def should_stop(self) -> tuple[bool, str]:
        if self.stop_event.is_set():
            return True, self._stop_reason or "stop_requested"
        return False, ""

    def wait_departure_scan(self, baseline: LiveSnapshot, guard: Callable) -> LiveSnapshot:
        """No input: require fresh cargo scan evidence and cleared danger before preflight."""
        cursor = Cursor(**baseline.cursor)
        deadline = time.monotonic() + 15
        self.log("[AUTO] Waiting for cargo scan evidence before empty relocation")
        while time.monotonic() < deadline:
            current = self.snapshot()
            guard(current)
            if (not current.verified_departure or current.verified_departure != baseline.verified_departure
                    or current.hull_pct < baseline.hull_pct or current.gui_focus
                    or current.overheating or current.interdicted):
                raise LoopHalt("unsafe_departure_during_scan")
            batch = read_events(self.journal_dir, cursor, max_records=200)
            if batch.capped or batch.pending_line or batch.cursor.file != cursor.file:
                raise LoopHalt("unsettled_journal_during_scan")
            if any(r.data.get("event") in ("UnderAttack", "ShieldState", "HullDamage", "Interdicted", "Died")
                   for r in batch.records):
                raise LoopHalt("hazard_during_departure_scan")
            if not current.in_danger and any(r.data.get("event") == "Scanned" and
                    r.data.get("ScanType") == "Cargo" for r in batch.records):
                return current
            time.sleep(0.35)
        raise LoopHalt("departure_scan_unconfirmed")

    def _ensure_ap(self):
        if self._ap is None:
            from ED_AP import EDAutopilot
            # do_thread=False: trade_loop_engine owns execution sequentially; never let
            # EDAutopilot's background engine_loop race on fsd_assist_enabled/sc_assist_enabled.
            self._ap = EDAutopilot(
                cb=lambda kind, msg=None: self.log(f"[EDAP] {msg}") if msg else None,
                do_thread=False,
            )
            # Never steal focus automatically; require foreground Elite Dangerous.
            self._ap.keys.activate_window = False
            if self._key_event_cb is not None:
                self._ap.keys.on_key_event = self._key_event_cb
            # Enable smooth bounded realtime alignment for live jumps/approaches.
            self._ap.config["RealtimeAlignment"] = True
            self._ap.config["RealtimeSmooth"] = True
            self._ap.config["RealtimeAlignmentTestOnly"] = False
            self._ap.config["AutoTuneRPYRates"] = False
        return self._ap

    def _ensure_ocr(self):
        if self._ocr_model is None:
            from paddleocr import TextRecognition
            model_dir = Path.home() / ".paddlex/official_models/cyrillic_PP-OCRv5_mobile_rec"
            if not model_dir.is_dir():
                raise LoopHalt(f"local_ocr_model_missing: {model_dir}")
            self._ocr_model = TextRecognition(
                model_name="cyrillic_PP-OCRv5_mobile_rec",
                model_dir=str(model_dir),
                enable_mkldnn=True,
            )
        return self._ocr_model

    def _ocr_batch(self, crops):
        model = self._ensure_ocr()
        try:
            preds = list(model.predict(crops))
            return [shr.TextObs(str(p["rec_text"]), float(p["rec_score"])) for p in preds]
        except Exception:
            return None

    def _capture_bgr(self):
        import cv2
        from game_hud_diagnostic import live_frame, validate_window, windows_reader
        w = windows_reader()
        validate_window(w)
        img, captured_at, w2 = live_frame()
        if w != w2:
            raise LoopHalt("game_window_changed_during_capture", status="STOPPED")
        bgr = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR) if img.shape[2] == 4 else img
        return bgr, captured_at

    def emergency_halt(self, reason: str) -> None:
        self.log(f"[EMERGENCY HALT] {reason}")
        if self.run_dir is not None:
            try:
                import cv2
                bgr, _ = self._capture_bgr()
                out_png = self.run_dir / "halt_frame.png"
                cv2.imwrite(str(out_png), bgr)
                self.log(f"[DIAG] Saved halt screenshot: {out_png}")
            except Exception:
                pass
        if self._ap is not None:
            try:
                self._ap.keys.release_all_keys()
            except Exception:
                pass
            _, fg = _find_game_window()
            if fg:
                try:
                    snap = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                    if not snap.docked and snap.in_main_ship:
                        self._ap.keys.send("SetSpeedZero", repeat=2)
                except Exception:
                    pass

    def snapshot(self) -> LiveSnapshot:
        return read_live_game_snapshot(
            self.journal_dir,
            profiles_path=self.profiles_path,
            require_fresh_status=True,
            max_status_age_s=self.route.limits.max_status_age_s,
        )

    def _wait_journal_event(self, baseline_cursor: dict, event_names: tuple[str, ...], timeout_s: float):
        cursor = Cursor(
            file=baseline_cursor["file"],
            offset=int(baseline_cursor["offset"]),
            sequence=int(baseline_cursor["sequence"]),
            anchor=baseline_cursor.get("anchor"),
        )
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_while_waiting_journal: {why}", status="STOPPED")
            batch = read_events(self.journal_dir, cursor, max_records=500)
            if not batch.capped and not batch.pending_line and batch.cursor.file == cursor.file:
                for rec in batch.records:
                    if rec.data.get("event") in event_names:
                        return rec, batch.cursor
                cursor = batch.cursor
            time.sleep(0.2)
        raise LoopHalt(f"journal_timeout_waiting_for_{event_names}", status="UNCERTAIN_NEEDS_REVIEW")

    def _focus_service_tile(self, ap, snap: LiveSnapshot, tile_idx: int, kind: str) -> dict | None:
        """Deterministically navigate docked quick menu to quick-service tile (0=refuel, 1=repair, 2=restock).

        Handles both orange active tiles and bright white/blue-gray disabled (already-full) tiles.
        """
        for attempt in range(6):
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_during_service_check: {why}", status="STOPPED")
            bgr, _ = self._capture_bgr()
            qm = shr.inspect_quick_menu(
                bgr, self._ocr_batch, snap.ship_type, expected_station=snap.station, profiles_path=self.profiles_path
            )
            if not qm["verified"]:
                ap.keys.send("UI_Back")
                time.sleep(0.25)
                continue

            tip = qm.get("tooltip") or {}
            parsed = shr.parse_service_tooltip(kind, str(tip.get("text", "")), float(tip.get("confidence", 0.0)))
            if qm["selected_tile"] == tile_idx or (qm["selected_row"] is None and parsed["recognized"]):
                return qm

            if qm["selected_row"] is not None:
                # Currently on rows (Службы космопорта / Автозапуск / Высадиться): move up onto tiles row,
                # anchor left to tile 0, then step right to tile_idx.
                if qm["selected_row"] > 0:
                    ap.keys.send("UI_Up", repeat=qm["selected_row"])
                    time.sleep(0.2)
                ap.keys.send("UI_Up")
                time.sleep(0.22)
                ap.keys.send("UI_Left", repeat=3)
                time.sleep(0.22)
                if tile_idx > 0:
                    ap.keys.send("UI_Right", repeat=tile_idx)
                    time.sleep(0.22)
            elif qm["selected_tile"] is not None:
                delta = tile_idx - qm["selected_tile"]
                if delta > 0:
                    ap.keys.send("UI_Right", repeat=delta)
                elif delta < 0:
                    ap.keys.send("UI_Left", repeat=-delta)
                time.sleep(0.22)
            else:
                # Unknown focus on tiles row: re-anchor cleanly at tile 0 then step right to tile_idx
                ap.keys.send("UI_Left", repeat=3)
                time.sleep(0.22)
                if tile_idx > 0:
                    ap.keys.send("UI_Right", repeat=tile_idx)
                    time.sleep(0.22)
        return None

    def inspect_services(self, snap: LiveSnapshot) -> dict[str, ServiceQuote]:
        """Inspect all three quick-service tiles (refuel, repair, restock) via live tooltip OCR."""
        ap = self._ensure_ap()
        quotes: dict[str, ServiceQuote] = {}
        need_fuel_tel = snap.fuel_main < (snap.fuel_capacity - 0.15)
        need_repair_tel = snap.hull_pct < 99.9

        for kind, tile_idx in (("refuel", 0), ("repair", 1), ("restock", 2)):
            qm = self._focus_service_tile(ap, snap, tile_idx, kind)
            if qm is not None:
                tip = qm.get("tooltip") or {}
                parsed = shr.parse_service_tooltip(kind, str(tip.get("text", "")), float(tip.get("confidence", 0.0)))
                if parsed["recognized"]:
                    quotes[kind] = ServiceQuote(
                        needed=bool(parsed["needed"]),
                        cost=int(parsed["cost"] or 0),
                        already_full=bool(parsed["already_full"]),
                    )
                    continue
            # Fallback to telemetry when tooltip OCR wasn't decisive (never blind-click restock)
            if kind == "refuel" and need_fuel_tel:
                est = max(50, int(math.ceil((snap.fuel_capacity - snap.fuel_main) * 60)))
                quotes[kind] = ServiceQuote(needed=True, cost=est, already_full=False)
            elif kind == "repair" and need_repair_tel:
                quotes[kind] = ServiceQuote(
                    needed=True,
                    cost=min(50_000, self.route.limits.service_budget_per_dock),
                    already_full=False,
                )
            else:
                quotes[kind] = ServiceQuote(needed=False, cost=0, already_full=True)

        # Return cursor cleanly down to row 0 ('Службы космопорта')
        ap.keys.send("UI_Down")
        time.sleep(0.2)
        return quotes

    def perform_service(self, kind: str, max_cost: int, snap: LiveSnapshot) -> ServiceReceipt:
        ap = self._ensure_ap()
        tile_idx = {"refuel": 0, "repair": 1, "restock": 2}[kind]
        event_name = {"refuel": "RefuelAll", "repair": "RepairAll", "restock": "BuyAmmo"}[kind]

        qm = self._focus_service_tile(ap, snap, tile_idx, kind)
        if qm is None:
            raise LoopHalt(f"failed_to_focus_service_tile_{kind}")
        tip = qm.get("tooltip") or {}
        parsed = shr.parse_service_tooltip(kind, str(tip.get("text", "")), float(tip.get("confidence", 0.0)))
        if not parsed["recognized"] or not parsed["needed"]:
            raise LoopHalt(f"service_tile_{kind}_not_confirmed_needed(tip={tip})")
        if int(parsed["cost"]) > max_cost + 1:
            raise LoopHalt(f"service_tile_{kind}_cost_changed({parsed['cost']} > {max_cost})")

        # Single confirmed click
        ap.keys.send("UI_Select")
        rec, new_cursor = self._wait_journal_event(snap.cursor, (event_name,), timeout_s=12.0)
        cost = int(rec.data.get("Cost", 0))
        expected_bal = snap.balance - cost
        # Elite Dangerous updates Status.json Balance 1-2s after RefuelAll/RepairAll/BuyAmmo
        deadline = time.monotonic() + 4.5
        after = self.snapshot()
        while time.monotonic() < deadline:
            after = self.snapshot()
            if abs(after.balance - expected_bal) <= 1:
                break
            time.sleep(0.25)
        return ServiceReceipt(
            kind=kind,
            event_id=rec.identity,
            cost=cost,
            balance_after=after.balance,
            fuel_after=after.fuel_main,
            hull_after=after.hull_pct,
            cursor=_cursor_dict(new_cursor),
        )

    def _save_station_market_cache(self, market_id: int, station: str, quotes: dict[str, MarketQuote]) -> None:
        try:
            cache: dict = {}
            if self.market_cache_path.is_file():
                try:
                    raw = json.loads(self.market_cache_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        cache = raw
                except Exception:
                    cache = {}
            now_w = time.time()
            cache[str(int(market_id))] = {
                "market_id": int(market_id),
                "station": str(station),
                "updated_wall": now_w,
                "updated_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_w)),
                "items": {
                    comm: {
                        "commodity": q.commodity,
                        "display_name": q.display_name,
                        "buy_price": int(q.buy_price),
                        "sell_price": int(q.sell_price),
                        "stock": int(q.stock),
                        "demand": int(q.demand),
                        "illegal_elsewhere": bool(q.illegal_elsewhere),
                        "rare": bool(q.rare),
                    }
                    for comm, q in quotes.items()
                },
            }
            self.market_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.market_cache_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.market_cache_path)
        except Exception as exc:
            self.log(f"[WARN] Failed to save market cache ({self.market_cache_path}): {exc}")

    def seed_cached_station_market(self, market_id: int, station: str, quotes: dict[str, MarketQuote]) -> None:
        """Seed station market cache (e.g. from Spansh forecast) when not yet visited live."""
        if quotes:
            self._save_station_market_cache(int(market_id), station, quotes)

    def blacklist_route(self, market_id_a: int, market_id_b: int, reason: str, cooldown_s: int = 7200) -> None:
        from autonomous_route_discovery import blacklist_route_pair

        blacklist_route_pair(
            self.blacklist_path,
            market_id_a,
            market_id_b,
            reason=reason,
            cooldown_s=cooldown_s,
        )

    def discover_better_route(
        self,
        *,
        snap: LiveSnapshot,
        current_route: TradeLoopRoute,
        current_cycle_profit: int,
        current_cycle_seconds: float,
    ):
        from autonomous_route_discovery import (
            evaluate_route_switch,
            fetch_spansh_stations,
            load_route_blacklist,
        )

        auto = current_route.autonomous
        dyn = current_route.dynamic_trade
        blacklist = load_route_blacklist(self.blacklist_path)
        self.log(
            f"[AUTO] Querying Spansh around {snap.system} "
            f"(radius={auto.search_radius_ly:.0f} ly, arrival<={auto.max_arrival_ls} ls, "
            f"max_age={auto.max_market_age_hours:.0f}h)..."
        )
        stations = fetch_spansh_stations(
            snap.system,
            search_radius_ly=auto.search_radius_ly,
            max_arrival_ls=auto.max_arrival_ls,
            require_large_pad=True,
            allow_planetary=auto.allow_planetary,
            allow_carriers=auto.allow_carriers,
            max_market_age_hours=auto.max_market_age_hours,
            require_refuel_service=True,
            max_stations=180,
        )
        self.log(f"[AUTO] Retrieved {len(stations)} fresh eligible stations from Spansh")
        spendable = max(0, snap.balance - current_route.limits.credit_reserve)
        cur_pair = (
            current_route.outbound.origin.market_id,
            current_route.outbound.destination.market_id,
        )
        return evaluate_route_switch(
            stations,
            current_market_id=snap.market_id,
            current_pair_market_ids=cur_pair,
            cargo_capacity=snap.cargo_capacity,
            spendable_credits=spendable,
            laden_jump_range_ly=snap.laden_jump_range_ly,
            unladen_jump_range_ly=snap.max_jump_range_ly or None,
            fuel_capacity=snap.fuel_capacity,
            max_fuel_per_jump=snap.max_fuel_per_jump,
            min_fuel_tons=current_route.ship.min_fuel_tons,
            has_fuel_scoop=snap.has_fuel_scoop,
            current_cycle_profit=current_cycle_profit,
            current_cycle_seconds=current_cycle_seconds,
            min_cycle_profit=dyn.min_cycle_profit,
            min_leg_profit_per_ton=dyn.min_leg_profit_per_ton,
            max_commodities_per_leg=dyn.max_commodities_per_leg,
            max_loop_leg_ly=auto.max_loop_leg_ly,
            max_relocation_hops=auto.max_relocation_hops,
            horizon_cycles=auto.horizon_cycles,
            min_switch_net_gain=auto.min_switch_net_gain,
            min_switch_ratio=auto.min_switch_ratio,
            blacklist=blacklist,
        )

    def get_cached_station_market(
        self, endpoint: StationEndpoint, *, max_age_s: float | None = None
    ) -> dict[str, MarketQuote] | None:
        if not self.market_cache_path.is_file():
            return None
        try:
            raw = json.loads(self.market_cache_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        entry = raw.get(str(int(endpoint.market_id))) if isinstance(raw, dict) else None
        if not isinstance(entry, dict) or not isinstance(entry.get("items"), dict):
            return None
        ttl = (
            float(max_age_s)
            if max_age_s is not None
            else float(self.route.dynamic_trade.market_cache_max_age_s)
        )
        updated_wall = entry.get("updated_wall")
        if not isinstance(updated_wall, (int, float)) or isinstance(updated_wall, bool) or not math.isfinite(updated_wall):
            self.log(f"Cached market for {endpoint.station} missing timestamp — ignoring stale entry")
            return None
        age_s = time.time() - float(updated_wall)
        if age_s < -60.0 or age_s > ttl:
            self.log(
                f"Cached market for {endpoint.station} is stale (age={age_s:.0f}s > ttl={ttl:.0f}s) — "
                f"will refresh live on next visit"
            )
            return None
        out: dict[str, MarketQuote] = {}
        stn = str(entry.get("station", endpoint.station))
        for comm, it in entry["items"].items():
            if not isinstance(it, dict):
                continue
            c = str(it.get("commodity") or comm).casefold()
            if not c:
                continue
            out[c] = MarketQuote(
                market_id=int(endpoint.market_id),
                station=stn,
                commodity=c,
                buy_price=int(it.get("buy_price", 0)),
                sell_price=int(it.get("sell_price", 0)),
                stock=int(it.get("stock", 0)),
                demand=int(it.get("demand", 0)),
                cursor={},
                display_name=str(it.get("display_name") or c),
                illegal_elsewhere=bool(it.get("illegal_elsewhere", False)),
                rare=bool(it.get("rare", False)),
            )
        return out or None

    def restore_station_menu(self, baseline: LiveSnapshot, guard: Callable) -> LiveSnapshot:
        """Cancel an open station dialog on restart without selecting any action."""
        ap = self._ensure_ap()
        for attempt in range(5):
            current = self.snapshot()
            guard(current)
            if (not current.docked or not baseline.market_id or current.in_danger
                    or current.market_id != baseline.market_id or current.ship_id != baseline.ship_id
                    or current.hull_pct < baseline.hull_pct or current.balance != baseline.balance
                    or current.cargo_count != baseline.cargo_count or current.cargo_items != baseline.cargo_items):
                raise LoopHalt("station_menu_recovery_state_changed")
            if current.gui_focus == 0:
                self._reset_market_ui_state()
                self.log("Station quick menu restored on restart")
                return current
            if current.gui_focus != 5 or attempt == 4:
                raise LoopHalt(f"station_menu_recovery_failed(gui_focus={current.gui_focus})")
            ap.keys.send("UI_Back")
            time.sleep(0.55)

    def _reset_market_ui_state(self) -> None:
        self._market_session_id = None
        self._market_active_tab = None
        self._market_cursor_row = None
        self._market_depleted_buys.clear()
        self._market_sold_non_consumer.clear()

    def close_market(self) -> None:
        """Close Commodities Market / Station Services cleanly back to cockpit quick menu (GuiFocus == 0)."""
        self._reset_market_ui_state()
        if self._ap is None:
            return
        st = _read_stable_json(self.journal_dir / "Status.json")
        if int(st.get("GuiFocus", 0)) == 0:
            return
        self._ap.keys.send("UI_Back", repeat=3, repeat_delay=0.25)
        back_deadline = time.monotonic() + 3.5
        while time.monotonic() < back_deadline:
            st_b = _read_stable_json(self.journal_dir / "Status.json")
            if int(st_b.get("GuiFocus", 0)) == 0:
                break
            time.sleep(0.15)

    def read_station_market(self, endpoint: StationEndpoint) -> dict[str, MarketQuote]:
        ap = self._ensure_ap()
        snap = self.snapshot()
        market_path = self.journal_dir / "Market.json"
        need_open = snap.gui_focus != 5
        if not need_open:
            cur_m = _read_stable_json(market_path)
            if int(cur_m.get("MarketID", 0)) != endpoint.market_id:
                need_open = True
        if need_open:
            self._reset_market_ui_state()
            if not ap.stn_svcs_in_ship.goto_commodities_market():
                raise LoopHalt(f"failed_to_open_commodities_market_at_{endpoint.station}")
            time.sleep(0.85)
            self._market_session_id = endpoint.market_id
        market = _read_stable_json(market_path)
        if int(market.get("MarketID", 0)) != endpoint.market_id:
            raise LoopHalt(f"market_json_id_mismatch({market.get('MarketID')} != {endpoint.market_id})")
        snap2 = self.snapshot()
        stn_name = str(market.get("StationName", endpoint.station))
        quotes: dict[str, MarketQuote] = {}
        for it in market.get("Items") or []:
            if not isinstance(it, dict):
                continue
            raw_name = str(it.get("Name", "")).strip()
            canon = raw_name.strip("$").replace("_name;", "").casefold()
            if not canon:
                continue
            stock_val = 0 if (self._market_session_id == endpoint.market_id and canon in self._market_depleted_buys) else int(it.get("Stock", 0))
            quotes[canon] = MarketQuote(
                market_id=int(market["MarketID"]),
                station=stn_name,
                commodity=canon,
                buy_price=int(it.get("BuyPrice", 0)),
                sell_price=int(it.get("SellPrice", 0)),
                stock=stock_val,
                demand=int(it.get("Demand", 0)),
                cursor=snap2.cursor,
                display_name=str(it.get("Name_Localised") or canon),
                illegal_elsewhere=bool(it.get("IllegalElsewhere", False)),
                rare=bool(it.get("Rare", False)),
            )
        if quotes:
            self._save_station_market_cache(int(market["MarketID"]), stn_name, quotes)
        return quotes

    def open_and_read_market(self, endpoint: StationEndpoint, commodity: str) -> MarketQuote:
        quotes = self.read_station_market(endpoint)
        match = quotes.get(commodity.casefold())
        if match is None:
            raise LoopHalt(f"commodity_not_listed_in_market: {commodity}")
        return match

    def execute_market_trade(
        self,
        *,
        endpoint: StationEndpoint,
        side: str,
        order: CommodityOrder,
        quantity: int,
        expected_unit_price: int,
        expected_balance: int,
        expected_cargo: int,
        cargo_capacity: int,
        wait_timeout_s: float,
        keep_market_open: bool = False,
    ) -> TradeReceipt:
        ap = self._ensure_ap()
        snap = self.snapshot()
        if snap.gui_focus != 5 or (self._market_session_id is not None and self._market_session_id != endpoint.market_id):
            self._reset_market_ui_state()
            if not ap.stn_svcs_in_ship.goto_commodities_market():
                raise LoopHalt(f"failed_to_open_commodities_market_at_{endpoint.station}")
            time.sleep(0.85)
            self._market_session_id = endpoint.market_id
            snap = self.snapshot()
        elif self._market_session_id is None:
            self._market_session_id = endpoint.market_id

        mkt = ap.stn_svcs_in_ship.commodities_market

        def _canon_of(item: dict) -> str:
            return str(item.get("Name", "")).strip("$").replace("_name;", "").casefold()

        # Build the exact currently visible commodity table order (accounting for depleted buys / non-consumer sells
        # in the same open market session because Elite Dangerous removes them on-screen without rewriting Market.json).
        mkt_data = mkt.market_parser.get_market_data() or {}
        if side == "buy":
            raw_items = mkt.market_parser.get_buyable_items() or []
            items = [it for it in raw_items if _canon_of(it) not in self._market_depleted_buys]
        else:
            from CargoParser import CargoParser
            raw_items = mkt.market_parser.get_sellable_items(CargoParser()) or []
            items = [
                it for it in raw_items
                if not (_canon_of(it) in self._market_sold_non_consumer and not bool(it.get("Consumer", False)))
            ]

        all_market_labels = tuple(
            str(it.get("Name_Localised", "")).strip()
            for it in (mkt_data.get("Items") or raw_items)
            if isinstance(it, dict) and str(it.get("Name_Localised", "")).strip()
        )

        row_idx = -1
        matched_label = order.display_name
        matched_item: dict | None = None
        for i, item in enumerate(items):
            canon = _canon_of(item)
            loc = str(item.get("Name_Localised", "")).strip()
            if canon == order.commodity.casefold() or loc.casefold() == order.display_name.casefold():
                row_idx = i
                matched_item = item
                if loc:
                    matched_label = loc
                break
        if row_idx < 0 or matched_item is None:
            raise LoopHalt(f"commodity_row_not_found_in_market_list({order.commodity}/{order.display_name})")

        def _open_row_modal(*, use_relative: bool) -> None:
            if use_relative and self._market_active_tab == side and self._market_cursor_row is not None:
                delta = row_idx - self._market_cursor_row
                self.log(
                    f"Fast-selecting market row {row_idx} ({matched_label}, delta={delta:+d}) on open {side} tab..."
                )
                if delta > 0:
                    ap.keys.send("UI_Down", hold=0.04, repeat=delta, repeat_delay=0.04)
                    time.sleep(0.20)
                elif delta < 0:
                    ap.keys.send("UI_Up", hold=0.04, repeat=-delta, repeat_delay=0.04)
                    time.sleep(0.20)
                ap.keys.send("UI_Select")
                time.sleep(0.35)
                return

            if side == "buy":
                mkt.select_buy(ap.keys)
            else:
                mkt.select_sell(ap.keys)
            self.log(f"Selecting market row {row_idx} ({matched_label}) on {side} tab...")
            ap.keys.send("UI_Up", hold=2.8)
            time.sleep(0.25)
            if row_idx > 0:
                ap.keys.send("UI_Down", hold=0.04, repeat=row_idx, repeat_delay=0.045)
                time.sleep(0.25)
            ap.keys.send("UI_Select")
            time.sleep(0.35)

        used_relative = bool(self._market_active_tab == side and self._market_cursor_row is not None)
        _open_row_modal(use_relative=used_relative)

        # Adjust quantity up to target_quantity with OCR verification on every step.
        # - If a consecutive buy modal opened with Elite's remembered focus on the disabled grey
        #   'Купить' button (action=0.00, qty=0.00), press UI_Up (up to 2x) to move focus to the qty bar.
        # - If the wrong commodity row opened (scroll/cursor drift), use the OCR-identified actual item
        #   to step by the exact signed delta (closed-loop correction), or fall back to full top resync!
        resync_attempts = 0
        focus_nudge_tries = 0
        for _ in range(22):
            bgr, _ = self._capture_bgr()
            obs = shr.inspect_market_modal(
                bgr,
                self._ocr_batch,
                ship_type=snap.ship_type,
                side=side,
                expected_station=endpoint.station,
                expected_commodity_label=matched_label,
                expected_unit_price=expected_unit_price,
                expected_balance=expected_balance,
                expected_cargo_count=expected_cargo,
                cargo_capacity=cargo_capacity,
                profiles_path=self.profiles_path,
                all_commodity_labels=all_market_labels,
            )
            if not obs["verified"]:
                if (
                    side == "buy"
                    and str(obs.get("reason", "")).startswith("ambiguous_modal_focus(action=0.00,qty=0.00)")
                    and focus_nudge_tries < 2
                ):
                    focus_nudge_tries += 1
                    self.log(
                        f"Buy modal opened with focus on inactive Buy button — pressing UI_Up to focus quantity "
                        f"({focus_nudge_tries}/2)..."
                    )
                    ap.keys.send("UI_Up")
                    time.sleep(0.25)
                    continue
                if resync_attempts < 2 and obs["reason"] in (
                    "modal_identity_mismatch",
                    "fuzzy_score_too_low",
                    "fuzzy_ambiguous_margin",
                ):
                    resync_attempts += 1
                    im = (obs.get("evidence") or {}).get("item_match") or {}
                    actual_top1 = str(im.get("top1") or "").strip()
                    actual_score = float(im.get("top1_score") or 0.0)
                    actual_idx = -1
                    if actual_top1 and actual_score >= 82.0:
                        actual_norm = shr.normalize_ui_text(actual_top1)
                        for idx_cand, cand_it in enumerate(items):
                            if shr.normalize_ui_text(str(cand_it.get("Name_Localised", ""))) == actual_norm:
                                actual_idx = idx_cand
                                break
                    ap.keys.send("UI_Back")
                    time.sleep(0.35)
                    focus_nudge_tries = 0
                    if actual_idx >= 0 and actual_idx != row_idx:
                        corr_delta = row_idx - actual_idx
                        self.log(
                            f"Opened '{actual_top1}' (row {actual_idx}) instead of '{matched_label}' (row {row_idx}) — "
                            f"correcting by {corr_delta:+d} rows ({resync_attempts}/2)..."
                        )
                        self._market_active_tab = side
                        self._market_cursor_row = actual_idx
                        used_relative = True
                        _open_row_modal(use_relative=True)
                        continue
                    self.log(
                        f"Market row mismatch ({obs['reason']}) — re-syncing from top of list ({resync_attempts}/2)..."
                    )
                    self._market_active_tab = None
                    self._market_cursor_row = None
                    used_relative = False
                    _open_row_modal(use_relative=False)
                    continue
                ev_raw = obs.get("evidence") or {}
                ev_txt = {
                    k: (v["text"], round(v["confidence"], 2))
                    for k, v in ev_raw.items()
                    if isinstance(v, dict) and "text" in v and "confidence" in v
                }
                im = ev_raw.get("item_match")
                raise LoopHalt(
                    f"market_modal_verification_failed: {obs['reason']} | ocr={ev_txt}"
                    + (f" | item_match={im}" if im else "")
                )
            if obs["quantity"] == quantity:
                if obs["focus"] == "quantity":
                    ap.keys.send("UI_Down")
                    time.sleep(0.22)
                    continue
                break
            if side == "buy" and obs["quantity"] < quantity and obs["focus"] == "quantity":
                remaining = quantity - obs["quantity"]
                if obs.get("quantity_max") == quantity:
                    # Filling to hard game cap (stock or free cargo): continuous hold ramps straight to max without overshooting.
                    hold_s = 4.5 if remaining > 100 else (2.2 if remaining > 20 else 0.8)
                else:
                    hold_s = 1.5 if remaining > 50 else (0.5 if remaining > 10 else 0.12)
                ap.keys.send("UI_Right", hold=hold_s)
                time.sleep(0.22)
            elif side == "buy" and obs["quantity"] > quantity and obs["focus"] == "quantity":
                excess = obs["quantity"] - quantity
                hold_s = 0.8 if excess > 50 else (0.25 if excess > 10 else 0.08)
                ap.keys.send("UI_Left", hold=hold_s)
                time.sleep(0.22)
            else:
                raise LoopHalt(f"unexpected_modal_quantity({obs['quantity']} vs {quantity})")
        else:
            raise LoopHalt("market_modal_quantity_steps_exceeded")

        # Final pre-submit verification immediately before single UI_Select
        bgr, _ = self._capture_bgr()
        final_obs = shr.inspect_market_modal(
            bgr,
            self._ocr_batch,
            ship_type=snap.ship_type,
            side=side,
            expected_station=endpoint.station,
            expected_commodity_label=matched_label,
            expected_unit_price=expected_unit_price,
            expected_balance=expected_balance,
            expected_cargo_count=expected_cargo,
            cargo_capacity=cargo_capacity,
            profiles_path=self.profiles_path,
            all_commodity_labels=all_market_labels,
        )
        if not (final_obs["verified"] and final_obs["focus"] == "action" and final_obs["quantity"] == quantity):
            raise LoopHalt(f"final_modal_check_failed: {final_obs['reason']}")

        # Authoritative submit with fail-closed single retry ONLY if Frontier silently
        # dropped the click (modal still open & verified, cargo/balance unchanged, no journal receipt).
        ap.keys.send("UI_Select")
        ev_name = "MarketBuy" if side == "buy" else "MarketSell"
        first_wait = min(7.0, max(2.0, float(wait_timeout_s) * 0.40))
        remaining_wait = max(1.0, float(wait_timeout_s) - first_wait)
        try:
            rec, new_cursor = self._wait_journal_event(snap.cursor, (ev_name,), timeout_s=first_wait)
        except LoopHalt as exc:
            if not exc.reason.startswith("journal_timeout_waiting_for_"):
                raise
            # Prove the first submit did NOT execute before considering a single retry
            chk_snap = self.snapshot()
            still_unchanged = (
                chk_snap.cargo_count == expected_cargo
                and chk_snap.balance == expected_balance
                and chk_snap.gui_focus == 5
            )
            retry_modal_open = False
            if still_unchanged:
                bgr_r, _ = self._capture_bgr()
                retry_obs = shr.inspect_market_modal(
                    bgr_r,
                    self._ocr_batch,
                    ship_type=snap.ship_type,
                    side=side,
                    expected_station=endpoint.station,
                    expected_commodity_label=matched_label,
                    expected_unit_price=expected_unit_price,
                    expected_balance=expected_balance,
                    expected_cargo_count=expected_cargo,
                    cargo_capacity=cargo_capacity,
                    profiles_path=self.profiles_path,
                    all_commodity_labels=all_market_labels,
                )
                retry_modal_open = bool(
                    retry_obs["verified"]
                    and retry_obs["focus"] == "action"
                    and retry_obs["quantity"] == quantity
                )
            # Final race check right before pressing UI_Select again
            rec = None
            new_cursor = None
            if retry_modal_open:
                cur_chk = Cursor(
                    file=snap.cursor["file"],
                    offset=int(snap.cursor["offset"]),
                    sequence=int(snap.cursor["sequence"]),
                    anchor=snap.cursor.get("anchor"),
                )
                batch_chk = read_events(self.journal_dir, cur_chk, max_records=500)
                if not batch_chk.capped and not batch_chk.pending_line and batch_chk.cursor.file == cur_chk.file:
                    for r_chk in batch_chk.records:
                        if r_chk.data.get("event") == ev_name:
                            rec, new_cursor = r_chk, batch_chk.cursor
                            break
                if rec is None:
                    self.log(
                        f"Market {side} modal for {matched_label} still open & unchanged after "
                        f"{first_wait:.1f}s (transient UI/server drop) — retrying UI_Select once..."
                    )
                    ap.keys.send("UI_Select")
            if rec is None:
                rec, new_cursor = self._wait_journal_event(snap.cursor, (ev_name,), timeout_s=remaining_wait)
        d = rec.data
        unit_p = int(d.get("BuyPrice" if side == "buy" else "SellPrice", 0))
        cnt = int(d.get("Count", 0))
        total = int(d.get("TotalCost" if side == "buy" else "TotalSale", cnt * unit_p))
        # Wait for BOTH Cargo.json and Status.json Balance to reflect post-trade state
        deadline = time.monotonic() + 5.5
        after = self.snapshot()
        expected_after_cargo = expected_cargo + cnt if side == "buy" else expected_cargo - cnt
        while time.monotonic() < deadline:
            after = self.snapshot()
            cargo_ready = after.cargo_count == expected_after_cargo
            if total == 0:
                bal_ready = True
            elif side == "buy":
                bal_ready = after.balance == (expected_balance - total)
            else:
                bal_ready = after.balance > expected_balance
            if cargo_ready and bal_ready:
                break
            time.sleep(0.20)

        crew_wage = max(0, (expected_balance + total) - after.balance) if side == "sell" else 0

        # Update open-market cursor tracker so the next buy/sell stays inside the same market screen
        if side == "buy":
            if cnt >= int(matched_item.get("Stock", 0)):
                self._market_depleted_buys.add(order.commodity.casefold())
                self._market_cursor_row = min(row_idx, max(0, len(items) - 2))
            else:
                self._market_cursor_row = row_idx
        else:
            if not bool(matched_item.get("Consumer", False)):
                self._market_sold_non_consumer.add(order.commodity.casefold())
                self._market_cursor_row = min(row_idx, max(0, len(items) - 2))
            else:
                self._market_cursor_row = row_idx
        self._market_active_tab = side

        if keep_market_open:
            time.sleep(0.35)
        else:
            self.close_market()
        return TradeReceipt(
            side=side,
            event_id=rec.identity,
            market_id=int(d.get("MarketID", 0)),
            commodity=str(d.get("Type", "")).casefold(),
            quantity=cnt,
            unit_price=unit_p,
            total=total,
            crew_wage=crew_wage,
            balance_after=after.balance,
            cargo_after=after.cargo_count,
            cursor=_cursor_dict(new_cursor),
        )

    def _type_latin_in_game_window(self, ap, text: str) -> None:
        """Type ASCII/Latin system name via hardware scan codes after switching game HKL to EN-US.

        Always restores the game window's previous keyboard layout (e.g. Russian) in finally.
        """
        import ctypes
        from map_text_route_adapter import BACKSPACE, EN_US, SCANS

        clean = text.strip().casefold()
        if not clean or any(ch not in SCANS for ch in clean):
            raise LoopHalt(f"unsupported_system_name_characters: {text!r}")

        hwnd, fg = _find_game_window()
        if not hwnd or not fg:
            raise LoopHalt("game_foreground_lost_before_galaxy_search", status="STOPPED")

        user32 = ctypes.windll.user32
        user32.GetKeyboardLayout.restype = ctypes.c_void_p
        user32.LoadKeyboardLayoutW.restype = ctypes.c_void_p
        pid = ctypes.c_ulong(0)
        tid = int(user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid)))
        orig_hkl = int(user32.GetKeyboardLayout(tid) or 0)
        switched = False
        WM_INPUTLANGCHANGEREQUEST = 0x0050

        try:
            if (orig_hkl & 0xFFFF) != 0x0409:
                en_hkl = int(user32.LoadKeyboardLayoutW("00000409", 0) or EN_US)
                user32.PostMessageW(ctypes.c_void_p(hwnd), WM_INPUTLANGCHANGEREQUEST, 0, ctypes.c_void_p(en_hkl))
                switched = True
                until = time.monotonic() + 1.5
                while time.monotonic() < until:
                    cur = int(user32.GetKeyboardLayout(tid) or 0)
                    if (cur & 0xFFFF) == 0x0409:
                        break
                    time.sleep(0.05)
                else:
                    raise LoopHalt("failed_to_switch_game_layout_to_EN_US")

            # Clear any leftover text in the Galaxy Map search field
            ap.keys.send_key("Down", BACKSPACE)
            time.sleep(1.2)
            ap.keys.send_key("Up", BACKSPACE)
            time.sleep(0.1)

            for ch in clean:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_while_typing_system: {why}", status="STOPPED")
                scan = SCANS[ch]
                ap.keys.send_key("Down", scan)
                time.sleep(0.055)
                ap.keys.send_key("Up", scan)
                time.sleep(0.045)
        finally:
            if switched and orig_hkl:
                try:
                    cur = int(user32.GetKeyboardLayout(tid) or 0)
                    if (cur & 0xFFFF) == 0x0409:
                        user32.PostMessageW(ctypes.c_void_p(hwnd), WM_INPUTLANGCHANGEREQUEST, 0, ctypes.c_void_p(orig_hkl))
                except Exception:
                    pass

    def plot_system_route(self, destination: StationEndpoint, max_hops: int) -> RoutePlotReceipt:
        ap = self._ensure_ap()
        snap = self.snapshot()
        nav_route_path = self.journal_dir / "NavRoute.json"

        def _read_nav_systems() -> tuple[str, ...]:
            if not nav_route_path.is_file():
                return ()
            nr = _read_stable_json(nav_route_path)
            return tuple(str(r.get("StarSystem", "")) for r in nr.get("Route", []) if isinstance(r, dict))

        existing = _read_nav_systems()
        if snap.supercruise and snap.verified_departure and existing.count(snap.system) == 1:
            existing = existing[existing.index(snap.system):]
        if (
            len(existing) >= 2
            and existing[0].casefold() == snap.system.casefold()
            and existing[-1].casefold() == destination.system.casefold()
            and len(existing) - 1 <= max_hops
        ):
            return RoutePlotReceipt(
                route_systems=existing,
                hops=len(existing) - 1,
                nav_route_event_id="existing_navroute",
                fsd_target_event_id="existing_target",
                cursor=snap.cursor,
            )

        if not ap.galaxy_map.goto_galaxy_map():
            raise LoopHalt(f"failed_to_open_galaxy_map_for_{destination.system}")

        # Focus search box and enter Latin destination name safely regardless of Russian Windows layout
        ap.keys.send("UI_Up")
        time.sleep(0.1)
        ap.keys.send("UI_Select")
        time.sleep(0.15)
        self._type_latin_in_game_window(ap, destination.system)
        time.sleep(0.1)

        # Exit search box -> select search match button (>|) -> focus map -> plot route
        ap.keys.send_key("Down", 28)  # Enter
        time.sleep(0.05)
        ap.keys.send_key("Up", 28)
        time.sleep(0.1)
        ap.keys.send("UI_Down")
        time.sleep(0.08)
        ap.keys.send("UI_Up")
        time.sleep(0.08)
        ap.keys.send("UI_Right")  # to >| search button
        time.sleep(0.1)

        plot_ok = False
        target_cf = destination.system.casefold()
        for attempt in range(3):
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_during_galaxy_plot: {why}", status="STOPPED")
            ap.keys.send("UI_Select")  # jump to matched system
            time.sleep(0.75)
            ap.keys.send("CamZoomIn")  # move focus onto map
            time.sleep(0.5)
            ap.keys.send("UI_Select", hold=0.9)  # hold to plot route
            # Bounded wait (10s per attempt) instead of EDGalaxyMap's infinite while loop
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_waiting_navroute: {why}", status="STOPPED")
                systems = _read_nav_systems()
                if systems and systems[-1].casefold() == target_cf:
                    plot_ok = True
                    break
                time.sleep(0.25)
            if plot_ok:
                break
            ap.keys.send("UI_Up")
            time.sleep(0.2)

        # Close Galaxy Map cleanly
        ap.keys.send("GalaxyMapOpen")
        time.sleep(0.8)
        if not plot_ok:
            raise LoopHalt(f"galaxy_map_route_plot_timeout_for_{destination.system}")

        systems = _read_nav_systems()
        try:
            rec, new_cursor = self._wait_journal_event(snap.cursor, ("NavRoute",), timeout_s=5.0)
            ev_id = rec.identity
            cur_out = _cursor_dict(new_cursor)
        except LoopHalt:
            ev_id = "navroute_file_verified"
            cur_out = self.snapshot().cursor

        if not systems or systems[-1].casefold() != target_cf:
            raise LoopHalt(f"plotted_navroute_mismatch: {systems}")
        return RoutePlotReceipt(
            route_systems=systems,
            hops=len(systems) - 1,
            nav_route_event_id=ev_id,
            fsd_target_event_id=ev_id,
            cursor=cur_out,
        )

    def _clear_mass_lock(self, ap, *, timeout_s: float = 45.0, extra_clear_s: float = 6.0) -> LiveSnapshot:
        """Actively clear station mass-lock (SetSpeed75 until !mass_locked + extra separation margin -> SetSpeedZero)."""
        from EDAP_data import FlagsLandingGearDown
        started = time.monotonic()
        last_cmd = 0.0
        sent_any = False
        cleared_since: float | None = None
        start_hull = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False).hull_pct
        try:
            while time.monotonic() - started < timeout_s:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_clearing_masslock: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt("game_foreground_lost_clearing_masslock", status="STOPPED")
                cur = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                # Ignore benign station-zone proximity/speeding FlagsIsInDanger; halt on real hazards only.
                if cur.interdicted or cur.overheating or cur.hull_pct < start_hull - 0.5:
                    raise LoopHalt("real_hazard_clearing_masslock", status="BLOCKED")
                now = time.monotonic()
                if not cur.docked and not cur.mass_locked:
                    if extra_clear_s <= 0.0:
                        if sent_any:
                            ap.keys.send("SetSpeedZero", repeat=2)
                            ap.speed_demand = None
                        return cur
                    if cleared_since is None:
                        cleared_since = now
                        self.log(
                            f"Station mass-lock cleared — flying {extra_clear_s:.0f}s extra margin away from station..."
                        )
                    if (now - cleared_since) >= extra_clear_s:
                        if sent_any:
                            ap.keys.send("SetSpeedZero", repeat=2)
                            ap.speed_demand = None
                        return cur
                else:
                    cleared_since = None
                st_raw = _read_stable_json(self.journal_dir / "Status.json")
                if bool(int(st_raw.get("Flags", 0)) & FlagsLandingGearDown):
                    raise LoopHalt("landing_gear_still_down_in_masslock")
                if now - last_cmd >= 3.0:
                    if not sent_any:
                        self.log("Clearing station mass-lock: SetSpeed75 until mass-lock clears...")
                    ap.keys.send("SetSpeed75", hold=0.15)
                    sent_any = True
                    last_cmd = now
                time.sleep(0.25)
            raise LoopHalt("masslock_clear_boost_timeout", status="UNCERTAIN_NEEDS_REVIEW")
        finally:
            if sent_any:
                try:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    ap.speed_demand = None
                except Exception:
                    pass

    def request_undock_and_clear(self, origin: StationEndpoint, queue_timeout_s: int) -> UndockReceipt:
        ap = self._ensure_ap()
        snap = self.snapshot()
        # Focus row 1 ('Автозапуск') in docked quick menu with OCR verification
        last_reason = ""
        for _ in range(6):
            bgr, _ = self._capture_bgr()
            qm = shr.inspect_quick_menu(bgr, self._ocr_batch, snap.ship_type, expected_station=origin.station, profiles_path=self.profiles_path)
            if not qm["verified"]:
                last_reason = f"{qm['reason']} (station={qm.get('station_text')!r})"
                ap.keys.send("UI_Back")
                time.sleep(0.3)
                continue
            if qm["selected_row"] == 1:
                break
            ap.keys.send("UI_Down" if (qm["selected_row"] or 0) < 1 else "UI_Up")
            time.sleep(0.25)
        else:
            raise LoopHalt(f"failed_to_focus_autolaunch_row: {last_reason}")

        ap.keys.send("UI_Select")
        rec, new_cursor = self._wait_journal_event(snap.cursor, ("Undocked",), timeout_s=float(queue_timeout_s))
        # Wait for native ADC auto-launch to exit the station completely, then actively clear
        # any residual station mass-lock (e.g. Coriolis releases at ~3-4.8 km < 5.0 km).
        # CRITICAL: Never engage SetSpeed75 while still inside the station/airlock!
        # In traffic queues Music may briefly switch DockingComputer -> Starport while still
        # inside the slot; only treat ADC as finished once Music switches away from BOTH
        # DockingComputer and Starport (e.g. NoTrack/Exploration) for >= 3.0s AND no
        # 'Покинуть станцию' / 'Ожидание в очереди' banner is shown on HUD.
        from EDAP_data import FlagsLandingGearDown
        deadline = time.monotonic() + float(queue_timeout_s)
        adc_done_since: float | None = None
        last_inside_log = 0.0
        cur_cursor = new_cursor
        while time.monotonic() < deadline:
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_during_undock: {why}", status="STOPPED")

            tail = read_events(self.journal_dir, cur_cursor, max_records=200)
            if not tail.capped and not tail.pending_line and tail.cursor.file == cur_cursor.file:
                for ev in tail.records:
                    if ev.data.get("event") == "Music":
                        track = str(ev.data.get("MusicTrack") or "")
                        if track in ("DockingComputer", "Starport"):
                            # Still under ADC control or inside station / airlock traffic queue — do NOT treat as exited!
                            adc_done_since = None
                        elif track:
                            # Music switched away from BOTH DockingComputer and Starport (e.g. NoTrack/Exploration)
                            # even if DockingComputer arrived in the exact same journal batch as Undocked!
                            if adc_done_since is None:
                                adc_done_since = time.monotonic()
                cur_cursor = tail.cursor

            cur = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
            if not cur.docked and not cur.mass_locked:
                ap.set_throttle_0()
                return UndockReceipt(
                    event_id=rec.identity,
                    station=str(rec.data.get("StationName", origin.station)),
                    market_id=int(rec.data.get("MarketID", origin.market_id)),
                    cursor=cur.cursor,
                )

            if not cur.docked and cur.mass_locked:
                st_raw = _read_stable_json(self.journal_dir / "Status.json")
                gear_down = bool(int(st_raw.get("Flags", 0)) & FlagsLandingGearDown)
                if not gear_down and adc_done_since is not None and (time.monotonic() - adc_done_since) >= 3.0:
                    bgr_u, _ = self._capture_bgr()
                    inside_banner, inside_txt = shr.detect_inside_station_or_adc_banner(bgr_u, self._ocr_batch)
                    if inside_banner:
                        now_l = time.monotonic()
                        if now_l - last_inside_log >= 5.0:
                            self.log(
                                f"Still inside station/airlock ({inside_txt!r}) — waiting for ADC to exit before clearing mass-lock..."
                            )
                            last_inside_log = now_l
                        # Keep adc_done_since alive (re-check in ~1.5s) in case no further Music event fires!
                        adc_done_since = now_l - 1.5
                    else:
                        cleared = self._clear_mass_lock(ap, timeout_s=45.0)
                        return UndockReceipt(
                            event_id=rec.identity,
                            station=str(rec.data.get("StationName", origin.station)),
                            market_id=int(rec.data.get("MarketID", origin.market_id)),
                            cursor=cleared.cursor,
                        )
            time.sleep(0.5)
        raise LoopHalt("undock_masslock_clear_timeout", status="UNCERTAIN_NEEDS_REVIEW")

    def _assert_safe_supercruise(self, context: str) -> dict:
        """Fail closed immediately if Supercruise is lost or planetary altitude is unsafe/undefined."""
        st = _read_stable_json(self.journal_dir / "Status.json")
        ok, reason = check_supercruise_safety(st, context=context)
        if not ok:
            raise LoopHalt(reason, status="BLOCKED")
        return st

    def _hold_axes_guarded(
        self,
        ap,
        key_durations: dict[str, float],
        *,
        require_supercruise: bool = False,
        guard_context: str = "flight_multi_axis",
    ) -> None:
        """Hold 1..3 flight control axes (Pitch/Yaw/Roll) simultaneously with per-axis release times.

        Checks emergency stop, foreground window, and optional Supercruise safety on every tick
        and guarantees every pressed key is released in finally.
        """
        plan = {k: max(0.05, float(d)) for k, d in key_durations.items() if float(d) > 0.0}
        if not plan:
            return
        if len(plan) == 1:
            k, d = next(iter(plan.items()))
            self._hold_key_guarded(
                ap, k, d, require_supercruise=require_supercruise, guard_context=guard_context
            )
            return
        if require_supercruise:
            self._assert_safe_supercruise(f"{guard_context}_pre")
        now0 = time.monotonic()
        deadlines: dict[str, float] = {}
        try:
            for key_name, dur in plan.items():
                ap.keys.send(key_name, state=1)
                deadlines[key_name] = now0 + dur
            while deadlines:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_{guard_context}: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt(f"game_foreground_lost_during_{guard_context}", status="STOPPED")
                if require_supercruise:
                    self._assert_safe_supercruise(guard_context)
                now = time.monotonic()
                for key_name in sorted(list(deadlines), key=deadlines.get):
                    if now >= deadlines[key_name]:
                        ap.keys.send(key_name, state=0)
                        deadlines.pop(key_name, None)
                if deadlines:
                    next_due = min(deadlines.values()) - time.monotonic()
                    time.sleep(min(0.05, max(0.01, next_due)))
        finally:
            for key_name in list(deadlines):
                try:
                    ap.keys.send(key_name, state=0)
                except Exception:
                    pass

    def _hold_key_guarded(
        self,
        ap,
        key_name: str,
        duration_s: float,
        *,
        require_supercruise: bool = False,
        guard_context: str = "flight_hold",
    ) -> None:
        """Hold a flight control key for bounded duration, checking stop, foreground & optional SC safety."""
        if require_supercruise:
            self._assert_safe_supercruise(f"{guard_context}_pre")
        end = time.monotonic() + max(0.1, float(duration_s))
        ap.keys.send(key_name, state=1)
        try:
            while time.monotonic() < end:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_{key_name}: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt(f"game_foreground_lost_during_{key_name}", status="STOPPED")
                if require_supercruise:
                    self._assert_safe_supercruise(guard_context)
                time.sleep(0.08)
        finally:
            ap.keys.send(key_name, state=0)

    def _ensure_hardpoints_retracted(self, ap, *, timeout_s: float = 6.5) -> bool:
        """If hardpoints are deployed in normal space, retract them once via DeployHardpointToggle and confirm."""
        from EDAP_data import FlagsHardpointsDeployed, FlagsSupercruise

        st_raw = _read_stable_json(self.journal_dir / "Status.json")
        fl = int(st_raw.get("Flags", 0))
        if (fl & FlagsSupercruise) or not (fl & FlagsHardpointsDeployed):
            return True

        if not ap.keys.keys.get("DeployHardpointToggle"):
            raise LoopHalt("hardpoints_deployed_and_toggle_key_unbound")

        self.log("Hardpoints deployed in normal space — retracting via DeployHardpointToggle (U)...")
        ap.keys.send("DeployHardpointToggle", hold=0.10)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_retracting_hardpoints: {why}", status="STOPPED")
            st_c = _read_stable_json(self.journal_dir / "Status.json")
            cfl = int(st_c.get("Flags", 0))
            if (cfl & FlagsSupercruise) or not (cfl & FlagsHardpointsDeployed):
                self.log("Hardpoints retracted cleanly")
                time.sleep(0.4)
                return True
            time.sleep(0.25)
        raise LoopHalt("failed_to_retract_hardpoints_in_normal_space")

    def _bypass_obscured_jump_target(
        self,
        ap,
        snap: LiveSnapshot,
        *,
        attempt: int,
        leg_seconds: float,
    ) -> LiveSnapshot:
        """Safely bypass a planet/body obscuring the hyperspace target via Supercruise."""
        from EDAP_data import FlagsFsdCharging, FlagsHasLatLong, FlagsSupercruise

        st_raw = _read_stable_json(self.journal_dir / "Status.json")
        in_sc = bool(int(st_raw.get("Flags", 0)) & FlagsSupercruise)
        rpy = shr.resolve_rpy_profile(snap.ship_type)
        pitch_rate = rpy.pitch_50

        ap.keys.send("SetSpeedZero", repeat=2)
        ap.speed_demand = None
        time.sleep(0.4)

        # Pitch UP ~75 deg away from the obscuring planet before accelerating / entering Supercruise.
        pitch_s = min(4.5, max(1.6, 75.0 / max(10.0, float(pitch_rate))))
        self.log(
            f"Occlusion bypass {attempt + 1}/4: pitching up {pitch_s:.1f}s away from planet"
            + (" (already in Supercruise)" if in_sc else " before entering Supercruise")
        )
        self._hold_key_guarded(ap, "PitchUpButton", pitch_s)
        time.sleep(0.35)

        if not in_sc:
            if not ap.keys.keys.get("Supercruise"):
                raise LoopHalt("supercruise_keybinding_missing_for_occlusion_bypass")
            self._ensure_hardpoints_retracted(ap)
            cur = self.snapshot()
            if cur.mass_locked:
                cur = self._clear_mass_lock(ap, timeout_s=45.0)
            if cur.overheating or cur.interdicted or cur.docked:
                raise LoopHalt("unsafe_state_before_supercruise_bypass", status="BLOCKED")

            self.log("Engaging Supercruise to clear planet shadow...")
            ap.keys.send("Supercruise", hold=0.10)
            sc_charge_deadline = time.monotonic() + 5.0
            charging = False
            while time.monotonic() < sc_charge_deadline:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_entering_supercruise: {why}", status="STOPPED")
                st_c = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(st_c.get("Flags", 0))
                if cfl & FlagsSupercruise:
                    charging = True
                    break
                if cfl & FlagsFsdCharging:
                    charging = True
                    ap.keys.send("SetSpeed100", hold=0.10)
                    break
                time.sleep(0.2)
            if not charging:
                raise LoopHalt("supercruise_charge_not_confirmed_for_occlusion_bypass", status="UNCERTAIN_NEEDS_REVIEW")

            sc_enter_deadline = time.monotonic() + 28.0
            reasserted = False
            t0 = time.monotonic()
            while time.monotonic() < sc_enter_deadline:
                stopped, why = self.should_stop()
                if stopped:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    raise LoopHalt(f"stopped_waiting_supercruise_entry: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    raise LoopHalt("game_foreground_lost_entering_supercruise", status="STOPPED")
                st_c = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(st_c.get("Flags", 0))
                if cfl & FlagsSupercruise:
                    break
                if (cfl & FlagsFsdCharging) and not reasserted and (time.monotonic() - t0) >= 6.0:
                    ap.keys.send("SetSpeed100", hold=0.10)
                    reasserted = True
                time.sleep(0.25)
            else:
                ap.keys.send("SetSpeedZero", repeat=2)
                raise LoopHalt("supercruise_entry_timeout_for_occlusion_bypass", status="UNCERTAIN_NEEDS_REVIEW")

        # A star behind the target must not be treated as an ordinary planet.
        before = self._assert_safe_supercruise("before_occlusion_acceleration")
        if int(before.get("Flags", 0)) & FlagsScoopingFuel:
            raise LoopHalt("still_scooping_before_bypass")
        # Bounded Supercruise escape leg away from planet limb
        self.log(f"Flying Supercruise bypass leg for {leg_seconds:.0f}s to clear planet occlusion...")
        ap.keys.send("SetSpeed100", hold=0.10)
        leg_end = time.monotonic() + leg_seconds
        pitched_extra = False
        try:
            while time.monotonic() < leg_end:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_sc_bypass: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt("game_foreground_lost_during_sc_bypass", status="STOPPED")
                cur = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                if cur.overheating or cur.interdicted or cur.docked:
                    raise LoopHalt("hazard_during_sc_occlusion_bypass", status="BLOCKED")
                st_c = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(st_c.get("Flags", 0))
                if not (cfl & FlagsSupercruise):
                    raise LoopHalt("dropped_from_supercruise_during_occlusion_bypass", status="BLOCKED")
                if cfl & FlagsScoopingFuel:
                    raise LoopHalt("entered_corona_during_occlusion_bypass")
                if (cfl & FlagsHasLatLong):
                    alt = st_c.get("Altitude")
                    if isinstance(alt, (int, float)) and alt < 150_000:
                        raise LoopHalt(f"planet_altitude_too_low_during_bypass({alt:.0f}m)", status="BLOCKED")
                    if not pitched_extra:
                        self.log("Entered orbital cruise zone during bypass — pitching up 45 deg away from planet")
                        self._hold_key_guarded(ap, "PitchUpButton", min(3.0, max(1.2, 45.0 / max(10.0, float(rpy.pitch_50)))))
                        pitched_extra = True
                time.sleep(0.25)
        finally:
            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None

        time.sleep(2.5)
        return self.snapshot()

    def align_and_jump(self, next_system: str, jump_timeout_s: int) -> JumpReceipt:
        from EDAP_data import (
            FlagsCargoScoopDeployed,
            FlagsFsdCharging,
            FlagsFsdCooldown,
            FlagsFsdJump,
            FlagsHardpointsDeployed,
            FlagsIsInDanger,
            FlagsLandingGearDown,
            FlagsSupercruise,
        )

        ap = self._ensure_ap()
        bypass_legs = (18.0, 25.0, 35.0, 40.0)
        max_attempts = len(bypass_legs) + 1
        target_cf = next_system.casefold()

        for attempt in range(max_attempts):
            st_pre_jmp = _read_stable_json(self.journal_dir / "Status.json")
            fl_pre_jmp = int(st_pre_jmp.get("Flags", 0))
            p_ctx_jmp, _, _ = _parse_planetary_altitude(st_pre_jmp)
            if not (fl_pre_jmp & FlagsSupercruise) and p_ctx_jmp:
                if self.route.safety.allow_planetary_escape:
                    self._escape_planet_normal_space_to_supercruise(ap)
                else:
                    _, why_ns = check_supercruise_safety(st_pre_jmp, context="align_and_jump_entry")
                    raise LoopHalt(why_ns, status="BLOCKED")

            snap = self.snapshot()
            if not snap.docked and snap.mass_locked:
                snap = self._clear_mass_lock(ap, timeout_s=45.0)

            # Automatically retract hardpoints if deployed in normal space
            self._ensure_hardpoints_retracted(ap)

            # Helper: wait safely at 0% throttle for transient FSD cooldown or benign station-zone
            # police cargo scan (FlagsIsInDanger), halting IMMEDIATELY on any real attack/hazard.
            start_hull_pct = snap.hull_pct

            def _wait_transient_clear(base_cur: dict, *, timeout_s: float = 28.0, label: str = "before_jump") -> None:
                cur_c = Cursor(
                    file=base_cur["file"],
                    offset=int(base_cur["offset"]),
                    sequence=int(base_cur["sequence"]),
                    anchor=base_cur.get("anchor"),
                )
                dl = time.monotonic() + timeout_s
                logged = False
                while time.monotonic() < dl:
                    stopped_w, why_w = self.should_stop()
                    if stopped_w:
                        raise LoopHalt(f"stopped_waiting_transient_{label}: {why_w}", status="STOPPED")
                    _, fg_w = _find_game_window()
                    if not fg_w:
                        raise LoopHalt(f"game_foreground_lost_waiting_{label}", status="STOPPED")
                    st_w = _read_stable_json(self.journal_dir / "Status.json")
                    fl_w = int(st_w.get("Flags", 0))
                    if fl_w & (FlagsBeingInterdicted | FlagsOverHeating | FlagsDocked):
                        raise LoopHalt(f"real_hazard_flag_during_{label}", status="BLOCKED")
                    tail_w = read_events(self.journal_dir, cur_c, max_records=200)
                    if not tail_w.capped and not tail_w.pending_line and tail_w.cursor.file == cur_c.file:
                        for ev_w in tail_w.records:
                            en = ev_w.data.get("event")
                            if en == "UnderAttack":
                                raise LoopHalt(f"under_attack_during_{label}", status="BLOCKED")
                            if en == "ShieldState" and ev_w.data.get("ShieldsUp") is False:
                                raise LoopHalt(f"shields_down_during_{label}", status="BLOCKED")
                            if en == "HullDamage":
                                h_val = ev_w.data.get("Health")
                                if isinstance(h_val, (int, float)) and float(h_val) * 100.0 < start_hull_pct - 0.5:
                                    raise LoopHalt(f"hull_damage_during_{label}", status="BLOCKED")
                        cur_c = tail_w.cursor
                    in_sc_w = bool(fl_w & FlagsSupercruise)
                    hp_w = bool(fl_w & FlagsHardpointsDeployed) and not in_sc_w
                    if not hp_w and not (fl_w & (FlagsFsdCooldown | FlagsIsInDanger)):
                        return
                    if not logged:
                        self.log(
                            f"Waiting up to {int(timeout_s)}s at 0% throttle for transient FSD cooldown / "
                            f"police cargo scan (FlagsIsInDanger) to clear ({label})..."
                        )
                        logged = True
                    time.sleep(0.30)

            _wait_transient_clear(snap.cursor, timeout_s=28.0, label="before_jump")

            st_raw = _read_stable_json(self.journal_dir / "Status.json")
            fl = int(st_raw.get("Flags", 0))
            in_sc_now = bool(fl & FlagsSupercruise)
            if fl & FlagsLandingGearDown:
                raise LoopHalt("landing_gear_down_before_jump")
            if fl & FlagsCargoScoopDeployed:
                raise LoopHalt("cargo_scoop_deployed_before_jump")
            if (fl & FlagsHardpointsDeployed) and not in_sc_now:
                raise LoopHalt("hardpoints_deployed_before_jump")
            if fl & FlagsFsdCooldown:
                raise LoopHalt("fsd_cooldown_active_before_jump")
            if fl & FlagsIsInDanger:
                raise LoopHalt("in_danger_flag_active_before_jump", status="BLOCKED")

            # Ensure exact star-system destination is locked (Body == 0, Name == next_system).
            dest = st_raw.get("Destination") or {}
            if str(dest.get("Name", "")).casefold() != target_cf or int(dest.get("Body", -1)) != 0:
                ap.keys.send("TargetNextRouteSystem")
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    time.sleep(0.25)
                    st_raw = _read_stable_json(self.journal_dir / "Status.json")
                    dest = st_raw.get("Destination") or {}
                    if str(dest.get("Name", "")).casefold() == target_cf and int(dest.get("Body", -1)) == 0:
                        break
                else:
                    raise LoopHalt(f"failed_to_target_next_route_system({next_system}; got={dest})")

            # Apply safe universal RPY defaults for current ship before alignment
            rpy = shr.resolve_rpy_profile(snap.ship_type)
            ap.rollrate, ap.pitchrate, ap.yawrate = rpy.roll_50, rpy.pitch_50, rpy.yaw_50
            ap.sunpitchuptime = rpy.sun_pitch_up_time

            self.log(f"Aligning ship to hyperspace target: {next_system} (attempt {attempt + 1}/{max_attempts})...")
            aligned_ok = False
            compass_only_unconfirmed = False
            bypass_dashed = False
            normal_retries = 0
            transient_waits = 0
            while True:
                ap.fsd_assist_enabled = True
                try:
                    aligned_ok = bool(ap.realtime_align(ap.scrReg))
                finally:
                    ap.fsd_assist_enabled = False
                if aligned_ok:
                    break
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_hyperspace_align: {why}", status="STOPPED")
                _, fg_al = _find_game_window()
                if not fg_al:
                    raise LoopHalt("game_foreground_lost_during_hyperspace_align", status="STOPPED")
                ap.keys.send("SetSpeedZero", repeat=2)
                ap.speed_demand = None
                st_retry = _read_stable_json(self.journal_dir / "Status.json")
                fl_retry = int(st_retry.get("Flags", 0))
                if fl_retry & (FlagsIsInDanger | FlagsFsdCooldown):
                    if transient_waits >= 3:
                        raise LoopHalt("in_danger_flag_persisted_during_align", status="BLOCKED")
                    transient_waits += 1
                    _wait_transient_clear(self.snapshot().cursor, timeout_s=28.0, label=f"align_retry_{transient_waits}")
                    st_after = _read_stable_json(self.journal_dir / "Status.json")
                    if int(st_after.get("Flags", 0)) & FlagsIsInDanger:
                        raise LoopHalt("in_danger_flag_persisted_during_align", status="BLOCKED")
                    self.log(f"Transient scan/cooldown cleared — resuming hyperspace alignment for {next_system}...")
                    continue
                abort_info = getattr(ap, "_rt_last_abort", None)
                if (
                    abort_info is not None
                    and (time.monotonic() - abort_info[0]) <= 3.0
                    and abort_info[1] in ("unconfirmed_forward_target", "compass_target_disagreement")
                    and abort_info[2] is not None
                    and not abort_info[2].behind
                    and float(abort_info[2].confidence) >= 0.70
                    and abs(float(abort_info[2].pitch)) <= 2.5
                    and abs(float(abort_info[2].yaw)) <= 2.5
                ):
                    if abort_info[1] == "compass_target_disagreement":
                        # A conflicting detector never authorizes a jump. Require
                        # two independent captures of the dashed target to bypass.
                        if all(shr.detect_centered_dashed_jump_target(self._capture_bgr()[0]) for _ in range(2)):
                            bypass_dashed = True
                            break
                        if normal_retries >= 2:
                            break
                        normal_retries += 1
                        continue
                    self.log(
                        f"Compass centered on {next_system} "
                        f"(pit={abort_info[2].pitch:+.1f}, yaw={abort_info[2].yaw:+.1f}, conf={abort_info[2].confidence:.2f}) "
                        f"with unconfirmed forward target reticle (likely planet-occluded dashed circle) — "
                        f"probing FSD to jump or trigger Supercruise planet bypass..."
                    )
                    aligned_ok = True
                    compass_only_unconfirmed = True
                    break
                if normal_retries >= 2:
                    break
                normal_retries += 1
                self.log(
                    f"Hyperspace alignment interrupted on compass rim — retrying ({normal_retries}/2) for {next_system}..."
                )
                time.sleep(0.45)

            if bypass_dashed:
                fresh = self.snapshot()
                state = _read_stable_json(self.journal_dir / "Status.json")
                target = state.get("Destination") or {}
                if (attempt >= len(bypass_legs) or self.should_stop()[0] or not fresh.foreground
                        or fresh.docked or fresh.gui_focus or not fresh.in_main_ship or fresh.in_danger
                        or fresh.interdicted or fresh.overheating or fresh.hull_pct < snap.hull_pct
                        or int(state.get("Flags", 0)) & (FlagsFsdCharging | FlagsFsdJump | FlagsFsdCooldown)
                        or target.get("Body") != 0 or str(target.get("Name", "")).casefold() != target_cf):
                    raise LoopHalt("unsafe_dashed_target_bypass")
                self.log(f"Confirmed dashed ring for {next_system} despite detector disagreement; bypassing")
                self._bypass_obscured_jump_target(ap, fresh, attempt=attempt, leg_seconds=bypass_legs[attempt])
                continue
            if not aligned_ok:
                raise LoopHalt(f"hyperspace_alignment_failed_for_{next_system}")

            if not compass_only_unconfirmed:
                proof = getattr(ap, "_rt_last_alignment", None)
                if not proof or (time.monotonic() - proof[0]) > 2.0 or not proof[2] or not proof[3]:
                    raise LoopHalt("hyperspace_alignment_proof_missing_or_expired")
                if proof[2].behind:
                    raise LoopHalt(f"hyperspace_target_behind_after_align_{next_system}")

                # Direct visual occlusion detection (dashed circle) -> bypass without wasting an FSD press
                if proof[3].occluded:
                    if attempt >= len(bypass_legs):
                        raise LoopHalt(f"hyperspace_target_still_obscured_after_bypass_{next_system}")
                    self.log(f"Target {next_system} detected occluded (dashed reticle) — initiating Supercruise bypass")
                    self._bypass_obscured_jump_target(ap, snap, attempt=attempt, leg_seconds=bypass_legs[attempt])
                    continue

            # Re-verify foreground + safe state + exact destination right before engaging FSD
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_before_fsd_engage: {why}", status="STOPPED")
            _, fg = _find_game_window()
            if not fg:
                raise LoopHalt("game_foreground_lost_before_fsd_engage", status="STOPPED")
            pre = self.snapshot()
            if pre.docked or pre.mass_locked or pre.overheating or pre.interdicted or pre.gui_focus != 0:
                raise LoopHalt("unsafe_state_before_fsd_engage", status="BLOCKED")
            st_pre = _read_stable_json(self.journal_dir / "Status.json")
            dest_pre = st_pre.get("Destination") or {}
            if str(dest_pre.get("Name", "")).casefold() != target_cf or int(dest_pre.get("Body", -1)) != 0:
                raise LoopHalt(f"destination_changed_before_fsd_engage: {dest_pre}")

            # Press HyperSuperCombination FIRST at 0% throttle; only accelerate to 100% once
            # FlagsFsdCharging confirms the target is NOT obscured by a planet!
            in_sc_pre = bool(int(st_pre.get("Flags", 0)) & FlagsSupercruise)
            self.log(f"Alignment verified — engaging FSD jump to {next_system}")
            fsd_pressed_t0 = time.monotonic()
            ap.keys.send("HyperSuperCombination", hold=0.10)

            probe_deadline = time.monotonic() + 3.5
            saw_charging = False
            while time.monotonic() < probe_deadline:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_fsd_probe: {why}", status="STOPPED")
                cur_st = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(cur_st.get("Flags", 0))
                if cfl & (FlagsFsdCharging | FlagsFsdJump):
                    saw_charging = True
                    break
                tail = read_events(
                    self.journal_dir,
                    Cursor(
                        file=pre.cursor["file"],
                        offset=int(pre.cursor["offset"]),
                        sequence=int(pre.cursor["sequence"]),
                        anchor=pre.cursor.get("anchor"),
                    ),
                    max_records=100,
                )
                if any(r.data.get("event") in ("StartJump", "FSDJump") for r in tail.records):
                    saw_charging = True
                    break
                time.sleep(0.2)

            if not saw_charging:
                # Check top-right Info banner for '>FSD не включен: назначенная цель затемнена' / 'Target Obscured'
                bgr, _ = self._capture_bgr()
                obscured_banner, banner_txt = shr.detect_info_banner_obscured(bgr, self._ocr_batch)
                cur_st = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(cur_st.get("Flags", 0))
                hp_block = bool(cfl & FlagsHardpointsDeployed) and not bool(cfl & FlagsSupercruise)
                all_clear = (not hp_block) and not (cfl & (FlagsLandingGearDown | FlagsCargoScoopDeployed | FlagsFsdCooldown))
                if obscured_banner or (all_clear and not (cfl & (FlagsFsdCharging | FlagsFsdJump))):
                    if attempt >= len(bypass_legs):
                        raise LoopHalt(f"hyperspace_target_still_obscured_after_bypass_{next_system}")
                    self.log(
                        f"Jump target {next_system} obscured by planet"
                        + (f" ({banner_txt!r})" if banner_txt else " (FSD refused with clear flags)")
                        + " — executing Supercruise bypass"
                    )
                    self._bypass_obscured_jump_target(ap, pre, attempt=attempt, leg_seconds=bypass_legs[attempt])
                    continue
                ap.keys.send("SetSpeedZero", repeat=2)
                raise LoopHalt(f"fsd_charge_not_confirmed_for_{next_system}", status="UNCERTAIN_NEEDS_REVIEW")

            # FSD charging confirmed!
            # In normal space near a station, hold 0% throttle for the first 11.5s of the 15s
            # hyperspace FSD charge so we NEVER fly back into the station's 5 km mass-lock zone
            # when the jump target lies behind the station we just undocked from!
            throttle_engaged = False
            reasserted_throttle = False
            throttle_engaged_at = 0.0
            if in_sc_pre:
                ap.keys.send("SetSpeed100", hold=0.10)
                throttle_engaged = True
                throttle_engaged_at = time.monotonic()
            else:
                self.log(
                    "FSD charging in normal space — holding 0% throttle for 11.5s before accelerating "
                    "(prevents flying back into station mass-lock)"
                )

            charge_deadline = time.monotonic() + 28.0
            jump_started = False
            retry_after_masslock = False
            uncharged_hits = 0
            while time.monotonic() < charge_deadline:
                stopped, why = self.should_stop()
                if stopped:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    raise LoopHalt(f"stopped_during_fsd_charge: {why}", status="STOPPED")
                cur_st = _read_stable_json(self.journal_dir / "Status.json")
                cfl = int(cur_st.get("Flags", 0))
                if cfl & FlagsFsdJump:
                    jump_started = True
                    break
                tail = read_events(
                    self.journal_dir,
                    Cursor(
                        file=pre.cursor["file"],
                        offset=int(pre.cursor["offset"]),
                        sequence=int(pre.cursor["sequence"]),
                        anchor=pre.cursor.get("anchor"),
                    ),
                    max_records=100,
                )
                if any(r.data.get("event") in ("StartJump", "FSDJump") for r in tail.records):
                    jump_started = True
                    break

                # Detect re-entering station mass-lock mid-charge (cancels FSD!)
                if cfl & FlagsFsdMassLocked:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    ap.speed_demand = None
                    self.log(
                        "Re-entered station mass-lock during FSD charge — stopping, pitching away from station, "
                        "and clearing mass-lock with extra margin..."
                    )
                    pitch_dur = min(4.2, max(1.8, 75.0 / max(10.0, float(rpy.pitch_50))))
                    self._hold_key_guarded(ap, "PitchUpButton", pitch_dur)
                    time.sleep(0.25)
                    self._clear_mass_lock(ap, timeout_s=45.0, extra_clear_s=8.0)
                    retry_after_masslock = True
                    break

                if not (cfl & FlagsFsdCharging):
                    uncharged_hits += 1
                    if uncharged_hits >= 4:
                        ap.keys.send("SetSpeedZero", repeat=2)
                        ap.speed_demand = None
                        self.log("FSD charge cancelled before jump countdown — recovering and retrying...")
                        retry_after_masslock = True
                        break
                else:
                    uncharged_hits = 0
                    now_chg = time.monotonic()
                    if not throttle_engaged and (now_chg - fsd_pressed_t0) >= 11.5:
                        _, fg_now = _find_game_window()
                        if fg_now:
                            self.log("FSD charge nearly complete — engaging 100% throttle to trigger jump")
                            ap.keys.send("SetSpeed100", hold=0.10)
                            throttle_engaged = True
                            throttle_engaged_at = now_chg
                    elif throttle_engaged and not reasserted_throttle and (now_chg - throttle_engaged_at) >= 4.5:
                        _, fg_now = _find_game_window()
                        if fg_now:
                            ap.keys.send("SetSpeed100", hold=0.10)
                        reasserted_throttle = True
                time.sleep(0.25)

            if retry_after_masslock:
                if attempt + 1 >= max_attempts:
                    raise LoopHalt(f"fsd_charge_repeatedly_interrupted_for_{next_system}", status="BLOCKED")
                continue

            if not jump_started:
                ap.keys.send("SetSpeedZero", repeat=2)
                ap.speed_demand = None
                raise LoopHalt(f"fsd_charge_timeout_without_jump_for_{next_system}", status="UNCERTAIN_NEEDS_REVIEW")

            rec, new_cursor = self._wait_journal_event(pre.cursor, ("FSDJump",), timeout_s=float(jump_timeout_s))
            # Immediately zero throttle on arrival!
            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None
            d = rec.data
            return JumpReceipt(
                event_id=rec.identity,
                target_system=str(d.get("StarSystem", "")),
                target_address=int(d.get("SystemAddress", 0)),
                fuel_used=float(d.get("FuelUsed", 0.0)),
                fuel_after=float(d.get("FuelLevel", 0.0)),
                cursor=_cursor_dict(new_cursor),
                star_class=str(d.get("StarClass") or ""),
            )

        raise LoopHalt(f"hyperspace_jump_exhausted_attempts_{next_system}")

    def _pitch_clear_of_star(
        self,
        ap,
        *,
        extra_pitch_s: float = 1.6,
        fly_away_s: float = 6.0,
        allow_overheating_escape: bool = False,
    ) -> None:
        """Pitch UP away from any star (including dim Class M/L/T/Y brown dwarfs), then optionally fly clear."""
        from EDAP_data import FlagsSupercruise

        start_hull = self.snapshot().hull_pct
        ap.keys.send("SetSpeedZero", repeat=2)
        ap.speed_demand = None
        if allow_overheating_escape and ap.keys.keys.get("DeployHeatSink"):
            self.log("Emergency thermal star clearance: deploying Heat Sink before pitching away...")
            ap.keys.send("DeployHeatSink", hold=0.10)
            time.sleep(0.25)
        else:
            time.sleep(0.35)

        bgr, _ = self._capture_bgr()
        cov = shr.star_ahead_coverage(bgr)
        sun_up = ap.is_sun_dead_ahead(ap.scrReg)
        collecting = bool(int(_read_stable_json(self.journal_dir / "Status.json").get("Flags", 0)) & FlagsScoopingFuel)
        if cov >= 4.0 or sun_up or collecting or allow_overheating_escape:
            self.log(f"Star ahead (coverage={cov:.1f}%, sun_ahead={sun_up}) — pitching away cleanly (no scooping)")
            pitch_deadline = time.monotonic() + 10.0
            ap.keys.send("PitchUpButton", state=1)
            try:
                while time.monotonic() < pitch_deadline:
                    stopped, why = self.should_stop()
                    if stopped:
                        raise LoopHalt(f"stopped_during_star_clear: {why}", status="STOPPED")
                    _, fg = _find_game_window()
                    if not fg:
                        raise LoopHalt("game_foreground_lost_during_star_clear", status="STOPPED")
                    bgr_c, _ = self._capture_bgr()
                    if shr.star_ahead_coverage(bgr_c) < 3.0 and not ap.is_sun_dead_ahead(ap.scrReg):
                        break
                    time.sleep(0.15)
                if extra_pitch_s > 0:
                    until = time.monotonic() + (max(3.0, extra_pitch_s) if collecting else extra_pitch_s)
                    while time.monotonic() < until:
                        if self.should_stop()[0] or not _find_game_window()[1]:
                            raise LoopHalt("stop_or_focus_loss_clearing_star", status="STOPPED")
                        fl_chk = int(_read_stable_json(self.journal_dir / "Status.json").get("Flags", 0))
                        hazard_mask = FlagsBeingInterdicted | FlagsIsInDanger
                        if not allow_overheating_escape:
                            hazard_mask |= FlagsOverHeating
                        if fl_chk & hazard_mask:
                            raise LoopHalt("hazard_clearing_star")
                        time.sleep(0.1)
            finally:
                ap.keys.send("PitchUpButton", state=0)

            # If in Supercruise, fly straight away from the star for a few seconds to clear its exclusion zone
            st_c = _read_stable_json(self.journal_dir / "Status.json")
            if fly_away_s > 0 and (int(st_c.get("Flags", 0)) & FlagsSupercruise):
                self.log(f"Flying away from star exclusion zone for {fly_away_s:.0f}s at 50% throttle...")
                ap.keys.send("SetSpeed50", hold=0.10)
                end_fly = time.monotonic() + fly_away_s
                hard_end = end_fly + 12.0
                try:
                    while time.monotonic() < end_fly:
                        stopped, why = self.should_stop()
                        if stopped:
                            raise LoopHalt(f"stopped_flying_clear_of_star: {why}", status="STOPPED")
                        _, fg = _find_game_window()
                        if not fg:
                            raise LoopHalt("game_foreground_lost_flying_clear_of_star", status="STOPPED")
                        cur = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                        if cur.interdicted or cur.docked or not cur.supercruise or cur.in_danger or cur.hull_pct < start_hull:
                            raise LoopHalt("hazard_flying_clear_of_star")
                        if not allow_overheating_escape and cur.overheating:
                            raise LoopHalt("hazard_flying_clear_of_star")
                        st_fly = _read_stable_json(self.journal_dir / "Status.json")
                        fl_fly = int(st_fly.get("Flags", 0))
                        if fl_fly & FlagsScoopingFuel:
                            if time.monotonic() >= hard_end:
                                raise LoopHalt("corona_exit_unconfirmed")
                            end_fly = time.monotonic() + fly_away_s
                        elif allow_overheating_escape and not cur.overheating:
                            break
                        time.sleep(0.2)
                finally:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    ap.speed_demand = None

            # Wait briefly for heat to settle if elevated
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                snap = self.snapshot()
                if not snap.overheating:
                    break
                time.sleep(0.5)

    def _scoop_fuel_at_star(self, ap, *, star_class: str) -> bool:
        """Safely graze a scoopable (KGBFOAM) star corona at 30 km/s until target fuel % or thermal guard."""
        from EDAP_data import (
            FlagsBeingInterdicted,
            FlagsDocked,
            FlagsHasLatLong,
            FlagsOverHeating,
            FlagsScoopingFuel,
            FlagsSupercruise,
        )

        fs = self.route.fuel_scoop
        snap = self.snapshot()
        fuel_cap = max(1.0, float(snap.fuel_capacity))
        aborted = False
        overheat_abort = False

        def guard_scoop():
            nonlocal overheat_abort
            stopped, why = self.should_stop()
            if stopped or not _find_game_window()[1]:
                raise LoopHalt(f"stopped_or_lost_focus_during_scoop:{why}", status="STOPPED")
            current = self.snapshot()
            if (current.interdicted or current.in_danger or current.docked
                    or not current.supercruise or current.hull_pct < snap.hull_pct):
                raise LoopHalt("fuel_scoop_hazard")
            if current.overheating:
                overheat_abort = True
                raise LoopHalt("fuel_scoop_overheating")

        start_fuel = float(snap.fuel_main)
        start_pct = (start_fuel / fuel_cap) * 100.0
        self.log(
            f"Fuel Scoop starting at class {star_class} star: "
            f"fuel={start_fuel:.2f}/{fuel_cap:.2f}t ({start_pct:.1f}% < {fs.scoop_below_pct:.0f}%), "
            f"target={fs.scoop_target_pct:.0f}% (max {fs.max_scoop_seconds:.0f}s)..."
        )

        ap.keys.send("SetSpeedZero", repeat=2)
        ap.speed_demand = None
        time.sleep(0.35)

        try:
            guard_scoop()
            # 1. Pitch nose off the star disk center so the ship only grazes the outer corona (never hits exclusion zone)
            bgr0, _ = self._capture_bgr()
            if shr.star_ahead_coverage(bgr0, center_only=True) >= 10.0 or ap.is_sun_dead_ahead(ap.scrReg):
                pitch_dl = time.monotonic() + 7.5
                ap.keys.send("PitchUpButton", state=1)
                try:
                    while time.monotonic() < pitch_dl:
                        guard_scoop()
                        stopped, why = self.should_stop()
                        if stopped:
                            raise LoopHalt(f"stopped_during_fuel_scoop_pitch: {why}", status="STOPPED")
                        _, fg = _find_game_window()
                        if not fg:
                            raise LoopHalt("game_foreground_lost_during_fuel_scoop", status="STOPPED")
                        bgr_p, _ = self._capture_bgr()
                        if shr.star_ahead_coverage(bgr_p, center_only=True) < 10.0 and not ap.is_sun_dead_ahead(ap.scrReg):
                            break
                        time.sleep(0.12)
                finally:
                    ap.keys.send("PitchUpButton", state=0)
                time.sleep(0.25)

            # 2. If not yet inside the scooping corona, creep gently forward at 50% throttle until FlagsScoopingFuel turns ON
            for creep_try in range(2):
                guard_scoop()
                st_c = _read_stable_json(self.journal_dir / "Status.json")
                fl_c = int(st_c.get("Flags", 0))
                if fl_c & (FlagsBeingInterdicted | FlagsDocked) or not (fl_c & FlagsSupercruise):
                    raise LoopHalt("hazard_before_fuel_scoop_approach", status="BLOCKED")
                if fl_c & FlagsOverHeating:
                    overheat_abort = True
                    raise LoopHalt("fuel_scoop_overheating")
                if fl_c & FlagsHasLatLong:
                    self.log("Fuel Scoop aborted before approach: thermal/exclusion warning active")
                    return False
                if fl_c & FlagsScoopingFuel:
                    break
                ap.keys.send("SetSpeed50", hold=0.10)
                creep_end = time.monotonic() + (3.2 if creep_try == 0 else 2.2)
                try:
                    while time.monotonic() < creep_end:
                        guard_scoop()
                        stopped, why = self.should_stop()
                        if stopped:
                            raise LoopHalt(f"stopped_during_fuel_scoop_approach: {why}", status="STOPPED")
                        _, fg = _find_game_window()
                        if not fg:
                            raise LoopHalt("game_foreground_lost_during_fuel_scoop", status="STOPPED")
                        st_w = _read_stable_json(self.journal_dir / "Status.json")
                        fl_w = int(st_w.get("Flags", 0))
                        if fl_w & (FlagsBeingInterdicted | FlagsDocked) or not (fl_w & FlagsSupercruise):
                            raise LoopHalt("hazard_during_fuel_scoop_approach", status="BLOCKED")
                        if fl_w & (FlagsScoopingFuel | FlagsOverHeating | FlagsHasLatLong):
                            break
                        bgr_w, _ = self._capture_bgr()
                        if shr.star_ahead_coverage(bgr_w, center_only=True) >= 18.0:
                            break
                        time.sleep(0.18)
                finally:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    ap.speed_demand = None
                time.sleep(0.35)

            st_chk = _read_stable_json(self.journal_dir / "Status.json")
            if not (int(st_chk.get("Flags", 0)) & FlagsScoopingFuel):
                self.log("Fuel Scoop did not engage cleanly after bounded approach — clearing star safely")
                return False

            # 3. Hold 0% throttle (30 km/s in SC) while scooping, monitoring live FuelMain and thermal/hazard guards
            scoop_t0 = time.monotonic()
            scoop_deadline = scoop_t0 + float(fs.max_scoop_seconds)
            last_gain_t = scoop_t0
            last_fuel = float((st_chk.get("Fuel") or {}).get("FuelMain") or start_fuel)
            scoop_lost_since: float | None = None
            scooped_any = False
            samples = []
            next_read = scoop_t0
            previous_push_rate = None
            cooling = False
            missing_since = None
            moves = 0

            while time.monotonic() < scoop_deadline:
                guard_scoop()
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_fuel_scoop: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt("game_foreground_lost_during_fuel_scoop", status="STOPPED")
                st_s = _read_stable_json(self.journal_dir / "Status.json")
                fl_s = int(st_s.get("Flags", 0))
                if fl_s & (FlagsBeingInterdicted | FlagsDocked) or not (fl_s & FlagsSupercruise):
                    raise LoopHalt("hazard_during_fuel_scoop", status="BLOCKED")
                if fl_s & FlagsOverHeating:
                    overheat_abort = True
                    raise LoopHalt("fuel_scoop_overheating")
                if fl_s & FlagsHasLatLong:
                    self.log("Fuel Scoop exclusion zone guard triggered (FlagsHasLatLong) — pitching clear immediately!")
                    break

                cur_fuel = float((st_s.get("Fuel") or {}).get("FuelMain") or last_fuel)
                cur_pct = (cur_fuel / fuel_cap) * 100.0
                if cur_fuel >= last_fuel + 0.05:
                    last_fuel = cur_fuel
                    last_gain_t = time.monotonic()
                    scooped_any = True
                if cur_pct >= float(fs.scoop_target_pct):
                    self.log(f"Fuel Scoop complete: {cur_fuel:.2f}/{fuel_cap:.2f}t ({cur_pct:.1f}%)")
                    return True

                if fl_s & FlagsScoopingFuel:
                    scoop_lost_since = None
                    now = time.monotonic()
                    if now >= next_read:
                        next_read = now + 1.0
                        frame, _ = self._capture_bgr()
                        heat, rate = shr.read_scoop_hud(frame, self._ocr_batch)
                        guard_scoop()
                        if heat is None or time.monotonic() - now > 0.9:
                            missing_since = missing_since or now
                            if now - missing_since > 3.0:
                                self.log("Scoop HUD heat unverified; clearing star")
                                break
                        else:
                            missing_since = None
                            samples = samples[-4:] + [(now, heat, cur_fuel, rate)]
                            action, prediction = scoop_control(samples, snap.scoop_limit_kg_s)
                            if heat <= 65 and prediction <= 68:
                                cooling = False
                            if action == "clear":
                                self.log(f"Scoop thermal limit: heat={heat}%; clearing star")
                                break
                            if action == "retreat":
                                cooling = True
                                if moves >= 10:
                                    break
                            if action == "advance" and (cooling or moves >= 8 or
                                    (previous_push_rate is not None and rate <= previous_push_rate + 1.0)):
                                action = "hold"
                            if action in ("advance", "retreat"):
                                self.log(f"Scoop {action}: heat={heat}%, forecast={prediction:.1f}%, rate={rate} kg/s")
                                if action == "retreat":
                                    self._hold_key_guarded(ap, "PitchUpButton", 0.65,
                                                           require_supercruise=True, guard_context="scoop_retreat")
                                    previous_push_rate = None
                                elif shr.star_ahead_coverage(frame, center_only=True) >= 16 or ap.is_sun_dead_ahead(ap.scrReg):
                                    break
                                else:
                                    previous_push_rate = rate
                                guard_scoop()
                                self._assert_safe_supercruise("scoop_adjust")
                                ap.keys.send("SetSpeed50", hold=0.1)
                                try:
                                    until = min(scoop_deadline, time.monotonic() + (0.9 if cooling else 0.65))
                                    while time.monotonic() < until:
                                        guard_scoop()
                                        if not int(self._assert_safe_supercruise("scoop_adjust").get("Flags", 0)) & FlagsScoopingFuel:
                                            break
                                        time.sleep(0.08)
                                finally:
                                    ap.keys.send("SetSpeedZero", repeat=2)
                                    ap.speed_demand = None
                                moves += 1
                                samples.clear()
                else:
                    samples.clear()
                    if scoop_lost_since is None:
                        scoop_lost_since = time.monotonic()
                    elif time.monotonic() - scoop_lost_since >= 2.5:
                        self.log(f"Fuel Scoop disengaged at {cur_fuel:.2f}/{fuel_cap:.2f}t ({cur_pct:.1f}%) — clearing star")
                        break

                if time.monotonic() - last_gain_t >= 12.0:
                    self.log(f"Fuel Scoop stalled at {cur_fuel:.2f}/{fuel_cap:.2f}t ({cur_pct:.1f}%) — clearing star")
                    break
                time.sleep(0.25)

            final_st = _read_stable_json(self.journal_dir / "Status.json")
            final_fuel = float((final_st.get("Fuel") or {}).get("FuelMain") or last_fuel)
            self.log(
                f"Fuel Scoop finished: {start_fuel:.2f}t -> {final_fuel:.2f}/{fuel_cap:.2f}t "
                f"({(final_fuel / fuel_cap) * 100.0:.1f}%)"
            )
            return scooped_any or final_fuel > start_fuel + 0.05
        except BaseException:
            aborted = True
            raise
        finally:
            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None
            if overheat_abort:
                # Never leave the ship parked at 0% throttle inside a star's corona while overheating:
                # pitch nose away and exit the corona safely before propagating LoopHalt("fuel_scoop_overheating").
                try:
                    if not self.should_stop()[0] and _find_game_window()[1]:
                        self._pitch_clear_of_star(
                            ap,
                            extra_pitch_s=2.4,
                            fly_away_s=6.0,
                            allow_overheating_escape=True,
                        )
                except Exception as exc:
                    self.log(f"Thermal corona escape interrupted: {exc}")
            elif not aborted:
                guard_scoop()
                self._pitch_clear_of_star(ap, extra_pitch_s=2.4, fly_away_s=9.0)

    def clear_star_after_jump(self, *, star_class: str = "") -> None:
        """Safe bounded star clearance with optional Fuel Scoop when fitted & needed."""
        ap = self._ensure_ap()
        fs = self.route.fuel_scoop
        snap = self.snapshot()
        sc_class = str(star_class or snap.last_star_class or "").strip()
        fuel_pct = (snap.fuel_main / snap.fuel_capacity * 100.0) if snap.fuel_capacity > 0 else 100.0

        if fs.enabled and snap.has_fuel_scoop and snap.supercruise and fuel_pct < fs.scoop_below_pct:
            if is_scoopable_star_class(sc_class):
                self._scoop_fuel_at_star(ap, star_class=sc_class)
                return
            self.log(
                f"Star class {sc_class or 'unknown'} is not scoopable "
                f"(fuel={snap.fuel_main:.2f}/{snap.fuel_capacity:.2f}t, {fuel_pct:.1f}%) — clearing star"
            )
        self._pitch_clear_of_star(ap, extra_pitch_s=2.2, fly_away_s=9.0)

    def _open_nav_panel_tab(self, ap, target_tab: int) -> dict:
        """Open Left External Panel (GuiFocus == 2) and switch deterministically to target_tab (0=Nav, 2=Contacts)."""
        st_raw = _read_stable_json(self.journal_dir / "Status.json")
        if int(st_raw.get("GuiFocus", 0)) != 2:
            ap.keys.send("HeadLookReset")
            time.sleep(0.15)
            ap.keys.send("UIFocus", state=1)
            time.sleep(0.08)
            ap.keys.send("UI_Left")
            time.sleep(0.12)
            ap.keys.send("UIFocus", state=0)
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                st_raw = _read_stable_json(self.journal_dir / "Status.json")
                if int(st_raw.get("GuiFocus", 0)) == 2:
                    break
                time.sleep(0.15)
            else:
                raise LoopHalt("failed_to_open_left_external_panel")
            time.sleep(0.45)

        for _ in range(6):
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_opening_nav_panel: {why}", status="STOPPED")
            bgr, _ = self._capture_bgr()
            nav = shr.inspect_nav_panel(bgr, self._ocr_batch)
            if nav["panel_open"] and nav["active_tab"] == target_tab:
                return nav
            if nav["panel_open"] and nav["active_tab"] is not None:
                steps = (target_tab - int(nav["active_tab"])) % 4
                if steps > 0:
                    # CycleNextPanel is often bound to Key_End in Elite Dangerous: suppress self-trigger of 'end' stop hotkey
                    self._suppress_hotkey_until = time.monotonic() + max(1.0, 0.35 * steps + 0.6)
                    ap.keys.send("CycleNextPanel", repeat=steps)
                    time.sleep(0.45)
                    continue
            # Dismiss any open sub-popup inside the Left Panel and retry
            ap.keys.send("UI_Back")
            time.sleep(0.35)
        raise LoopHalt(f"failed_to_focus_left_panel_tab_{target_tab}")

    def _close_nav_panel(self, ap) -> None:
        for _ in range(4):
            st_raw = _read_stable_json(self.journal_dir / "Status.json")
            if int(st_raw.get("GuiFocus", 0)) == 0:
                return
            ap.keys.send("UI_Back")
            time.sleep(0.35)

    def _select_station_in_nav_panel(
        self,
        ap,
        destination: StationEndpoint,
        *,
        engage_sca: bool,
        force_open_for_sca: bool = False,
    ) -> bool:
        """Select destination orbital station in Left Nav Panel via deskewed PaddleOCR and optionally engage SCA.

        Returns True if SCA button was clicked, False if plain Lock Destination was used.
        """
        target_cf = destination.station.casefold()

        def _dest_matches() -> bool:
            st = _read_stable_json(self.journal_dir / "Status.json")
            d = st.get("Destination") or {}
            return (
                int(d.get("System", 0)) == destination.system_address
                and int(d.get("Body", 0)) > 0
                and str(d.get("Name", "")).casefold() == target_cf
            )

        if _dest_matches() and not (engage_sca and force_open_for_sca):
            self._close_nav_panel(ap)
            self.log(f"Station already targeted in Status.json: {destination.station}")
            return engage_sca

        nav = self._open_nav_panel_tab(ap, target_tab=0)
        found = False
        scrolled_top = False
        last_sig: tuple[str, int | None] | None = None
        same_count = 0

        for page in range(16):
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_searching_nav_panel: {why}", status="STOPPED")

            # Check all visible rows in this frame with peer-row Top-1 + Margin safety
            vis_rows = nav.get("visible_rows", [])
            peer_names = tuple(str(r.get("text", "")) for r in vis_rows if str(r.get("text", "")).strip())
            match_row = next(
                (
                    r for r in vis_rows
                    if shr.match_nav_station_name(
                        str(r.get("text", "")),
                        float(r.get("confidence", 0.0)),
                        destination.station,
                        peer_labels=peer_names,
                    )
                ),
                None,
            )
            if match_row is not None:
                off = int(match_row["offset"])
                if off > 0:
                    ap.keys.send("UI_Down", repeat=off)
                    time.sleep(0.35)
                elif off < 0:
                    ap.keys.send("UI_Up", repeat=-off)
                    time.sleep(0.35)
                bgr2, _ = self._capture_bgr()
                nav2 = shr.inspect_nav_panel(bgr2, self._ocr_batch)
                if shr.match_nav_station_name(nav2["selected_text"], nav2["selected_conf"], destination.station):
                    found = True
                    break
                # One micro-adjustment if step offset drifted by +/-1 row
                for nudge_key in ("UI_Down", "UI_Up", "UI_Up"):
                    ap.keys.send(nudge_key)
                    time.sleep(0.3)
                    bgr3, _ = self._capture_bgr()
                    nav3 = shr.inspect_nav_panel(bgr3, self._ocr_batch)
                    if shr.match_nav_station_name(nav3["selected_text"], nav3["selected_conf"], destination.station):
                        found = True
                        break
                if found:
                    break
                nav = nav2
                continue

            if not scrolled_top:
                ap.keys.send("UI_Up", hold=1.8)
                time.sleep(0.35)
                scrolled_top = True
            else:
                sig = (str(nav.get("selected_text", "")), nav.get("selected_y"))
                if sig == last_sig:
                    same_count += 1
                    if same_count >= 2:
                        break
                else:
                    same_count = 0
                last_sig = sig
                ap.keys.send("UI_Down", repeat=4)
                time.sleep(0.4)

            bgr, _ = self._capture_bgr()
            nav = shr.inspect_nav_panel(bgr, self._ocr_batch)

        if not found:
            self._close_nav_panel(ap)
            raise LoopHalt(f"failed_to_select_station_in_nav_panel: {destination.station}")

        # Open station action popup
        ap.keys.send("UI_Select")
        time.sleep(0.45)

        sca_used = False
        if engage_sca:
            # Popup button 0 = Lock/Unlock Destination, button 1 (UI_Right) = Enable/Deactivate Supercruise Assist
            ap.keys.send("UI_Right")
            time.sleep(0.35)
            bgr_pop, _ = self._capture_bgr()
            sca_popup_state = shr.inspect_nav_popup_sca_state(bgr_pop, self._ocr_batch)
            if sca_popup_state == "already_on" and _dest_matches():
                self.log("Supercruise Assist is ALREADY enabled in station popup — not toggling it off")
                sca_used = True
            else:
                ap.keys.send("UI_Select")
                time.sleep(0.55)
                if _dest_matches():
                    sca_used = True
                else:
                    # Fallback to button 0 (Lock Destination) if popup lacked SCA option
                    ap.keys.send("UI_Left")
                    time.sleep(0.2)
                    ap.keys.send("UI_Select")
                    time.sleep(0.5)
        else:
            ap.keys.send("UI_Select")
            time.sleep(0.5)

        self._close_nav_panel(ap)
        if not _dest_matches():
            st_chk = _read_stable_json(self.journal_dir / "Status.json")
            raise LoopHalt(f"selected_station_status_mismatch: {st_chk.get('Destination')}")
        self.log(
            f"Station locked in Nav Panel: {destination.station}"
            + (" (Supercruise Assist engaged)" if sca_used else " (target locked)")
        )
        return sca_used

    def _align_compass_in_supercruise(
        self,
        ap,
        *,
        tolerance_deg: float = 1.2,
        timeout_s: float = 55.0,
    ) -> tuple[bool, bool]:
        """Two-stage bounded Supercruise station alignment:
        1) Coarse steering via compass (get_nav_offset) until station enters front windshield;
        2) Precision centering via HUD target reticle (get_target_offset) down to <= 1.2 deg
           so native Supercruise Assist locks immediately!
        Returns (aligned_ok, target_occluded).
        """
        self._assert_safe_supercruise("sc_station_align_entry")
        if self._rt_models is None:
            from MachineLearning import RapidMachLearn
            self._rt_models = RapidMachLearn()

        snap = self.snapshot()
        rpy = shr.resolve_rpy_profile(snap.ship_type)
        pitch_rate = max(6.0, float(rpy.pitch_50))
        yaw_rate = max(4.0, float(rpy.yaw_50))
        roll_rate = max(10.0, float(rpy.roll_50))
        can_roll = bool(ap.keys.keys.get("RollLeftButton") and ap.keys.keys.get("RollRightButton"))
        from smooth_alignment_candidate import compute_situational_roll

        deadline = time.monotonic() + timeout_s
        bad_frames = 0
        nudge_count = 0
        settled_hits = 0
        last_occ = False
        while time.monotonic() < deadline:
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_during_sc_station_align: {why}", status="STOPPED")
            _, fg = _find_game_window()
            if not fg:
                raise LoopHalt("game_foreground_lost_during_sc_station_align", status="STOPPED")
            st_loop = self._assert_safe_supercruise("sc_station_align_loop")
            in_oc_align = bool(int(st_loop.get("Flags", 0)) & FlagsHasLatLong)

            bgr, _ = self._capture_bgr()
            nav = ap.get_nav_offset(ap.scrReg, provider=self._rt_models, frame=bgr)
            tgt = None
            if nav is not None and float(nav.get("z", 0.0)) > 0.0:
                tgt = ap.get_target_offset(ap.scrReg, True, provider=self._rt_models, frame=bgr)

            if tgt is not None:
                bad_frames = 0
                last_occ = bool(tgt.get("occ", False))
                pit = float(tgt.get("pit", 0.0))
                yaw = float(tgt.get("yaw", 0.0))
                # Never keep steering head-first into a star when target is already obscured behind it!
                if shr.star_ahead_coverage(bgr, center_only=True) >= 18.0:
                    if last_occ:
                        self.log("Target is occluded (dashed) behind star dead ahead — aborting align to bypass star")
                        return True, True
                    obs_star, obs_star_txt = shr.detect_sc_target_obscured_banner(bgr, self._ocr_batch)
                    if obs_star:
                        self.log(
                            f"Target obscured behind star dead ahead ({obs_star_txt!r}) — aborting align to bypass star"
                        )
                        return True, True
                if abs(pit) <= tolerance_deg and abs(yaw) <= tolerance_deg:
                    settled_hits += 1
                    if settled_hits >= 2:
                        return True, last_occ
                    time.sleep(0.08)
                    continue
                settled_hits = 0
                axes_cmd: dict[str, float] = {}
                if abs(pit) > tolerance_deg:
                    key = "PitchUpButton" if pit > 0 else "PitchDownButton"
                    axes_cmd[key] = min(1.0, max(0.05, (abs(pit) * 0.65) / pitch_rate))
                if abs(yaw) > tolerance_deg:
                    key = "YawRightButton" if yaw > 0 else "YawLeftButton"
                    axes_cmd[key] = min(1.0, max(0.05, (abs(yaw) * 0.65) / yaw_rate))
                if can_roll and not in_oc_align:
                    rs = compute_situational_roll(pit, yaw, False)
                    if rs:
                        rkey = "RollRightButton" if rs > 0 else "RollLeftButton"
                        axes_cmd[rkey] = min(0.75, max(0.12, (abs(yaw) * 0.55) / roll_rate))
                self._hold_axes_guarded(
                    ap, axes_cmd, require_supercruise=True, guard_context="sc_station_align_tgt"
                )
                time.sleep(0.09)
                continue

            if nav is None:
                bad_frames += 1
                # When stationary in SC (30 km/s), a navpoint sitting right on the 90 deg compass rim
                # can cause YOLO vs color detector to disagree on front/behind on every identical frame.
                # A small bounded nudge moves the marker off the rim into an unambiguous hemisphere.
                if bad_frames >= 4 and nudge_count < 4:
                    nudge_count += 1
                    bad_frames = 0
                    if in_oc_align:
                        nudge_axes = {"PitchUpButton": 0.65}
                    elif nudge_count == 1:
                        nudge_axes = {"PitchUpButton": 0.65}
                    elif nudge_count == 2:
                        nudge_axes = {"PitchUpButton": 0.55, **({"RollRightButton": 0.55} if can_roll else {})}
                    elif nudge_count == 3:
                        nudge_axes = {"PitchDownButton": 0.75}
                    else:
                        nudge_axes = {"YawRightButton": 0.75}
                    self.log(
                        f"Compass navpoint obscured/ambiguous on rim — nudging ship "
                        f"({nudge_count}/4: {', '.join(nudge_axes.keys())})..."
                    )
                    self._hold_axes_guarded(
                        ap, nudge_axes, require_supercruise=True, guard_context="sc_station_align_nudge"
                    )
                    time.sleep(0.18)
                    continue
                if bad_frames >= 10:
                    return False, last_occ
                time.sleep(0.15)
                continue
            bad_frames = 0
            nudge_count = 0
            settled_hits = 0

            z = float(nav.get("z", 0.0))
            pit = float(nav.get("pit", 0.0))
            yaw = float(nav.get("yaw", 0.0))
            if z < 0.0:
                # Simultaneous Pitch + Yaw + Roll behind-target turn (bank into faster pitch plane!).
                # Never pitch down or roll blindly while still in planetary orbital cruise (FlagsHasLatLong).
                behind_key = "PitchDownButton" if (not in_oc_align and pit < -10.0) else "PitchUpButton"
                p_dur = min(2.0, max(0.55, 50.0 / pitch_rate))
                axes_cmd = {behind_key: p_dur}
                if abs(yaw) > 12.0:
                    ykey = "YawRightButton" if yaw > 0 else "YawLeftButton"
                    axes_cmd[ykey] = min(p_dur, max(0.25, (abs(yaw) * 0.50) / yaw_rate))
                if can_roll and not in_oc_align:
                    rs = compute_situational_roll(pit, yaw, True)
                    if rs:
                        rkey = "RollRightButton" if rs > 0 else "RollLeftButton"
                        axes_cmd[rkey] = min(0.9, max(0.20, (abs(yaw) * 0.55) / roll_rate))
                self._hold_axes_guarded(
                    ap, axes_cmd, require_supercruise=True, guard_context="sc_station_align_behind"
                )
                time.sleep(0.12)
                continue

            # Forward hemisphere but HUD target reticle not yet matched: steer via compass toward center
            if abs(pit) <= 2.5 and abs(yaw) <= 2.5:
                # Close on compass; wait briefly for target reticle or accept after 3 frames
                settled_hits += 1
                if settled_hits >= 3:
                    return True, last_occ
                time.sleep(0.12)
                continue

            axes_cmd = space_alignment_axes(pit, yaw, pitch_rate, yaw_rate, roll_rate, can_roll and not in_oc_align)
            self._hold_axes_guarded(
                ap, axes_cmd, require_supercruise=True, guard_context="sc_station_align_cmp"
            )
            time.sleep(0.10)
        return False, last_occ

    def _escape_planet_normal_space_to_supercruise(self, ap) -> None:
        """Guarded normal-space planetary escape to safe Supercruise altitude.

        Safety invariants:
        - Requires allow_planetary_escape=True and valid altitude >= 5 km, not mass-locked,
          gear & cargo scoop retracted, not docked/landed/gliding.
        - Keeps throttle at 0% while charging FSD and pitching straight UP to the cyan
          Escape Vector ('Курс отхода'), NEVER pitching down before the cyan reticle is
          visually confirmed on the windshield.
        - Aborts immediately (SetSpeedZero + BLOCKED) if altitude drops > 2 km or falls
          below 5 km, FSD charge is lost, SC drops during climb, or ship descends in SC.
        """
        st_init = _read_stable_json(self.journal_dir / "Status.json")
        ok, reason, start_alt_m = check_planetary_escape_eligibility(st_init, context="entry")
        if not ok or start_alt_m is None:
            raise LoopHalt(reason or "planetary_escape_ineligible", status="BLOCKED")

        init_flags = int(st_init.get("Flags", 0))
        started_landed = bool(init_flags & FlagsLanded)
        if started_landed:
            min_floor_m = 0.0
        elif bool(init_flags & FlagsFsdMassLocked) or start_alt_m < TARGET_PLANETARY_SURFACE_CLEAR_ALTITUDE_M:
            min_floor_m = max(200.0, start_alt_m - min(350.0, start_alt_m * 0.30))
        else:
            min_floor_m = max(MIN_SAFE_PLANETARY_ESCAPE_ALTITUDE_M, start_alt_m - MAX_PLANETARY_ESCAPE_ALTITUDE_DROP_M)
        self.log(
            f"Planetary normal-space escape starting (alt={start_alt_m / 1000.0:.2f} km, "
            f"landed={started_landed}, floor={min_floor_m / 1000.0:.2f} km) — holding 0% throttle..."
        )
        ap.keys.send("SetSpeedZero", repeat=2)
        ap.speed_demand = None

        heatsink_used = False

        def _guard_normal_tick(
            ctx: str,
            *,
            require_charging: bool = False,
            allow_mass_locked: bool = False,
            allow_landed: bool = False,
            allow_gear_down: bool = False,
        ) -> tuple[dict, bool, float]:
            nonlocal heatsink_used
            stopped, why = self.should_stop()
            if stopped:
                raise LoopHalt(f"stopped_during_planetary_escape({ctx}): {why}", status="STOPPED")
            _, fg = _find_game_window()
            if not fg:
                raise LoopHalt(f"game_foreground_lost_during_planetary_escape({ctx})", status="STOPPED")
            st = _read_stable_json(self.journal_dir / "Status.json")
            raw_fl = st.get("Flags")
            raw_fl2 = st.get("Flags2", 0)
            if isinstance(raw_fl, bool) or not isinstance(raw_fl, int):
                raise LoopHalt(f"planetary_escape_invalid_flags:{ctx}", status="BLOCKED")
            if isinstance(raw_fl2, bool) or not isinstance(raw_fl2, int):
                raise LoopHalt(f"planetary_escape_invalid_flags2:{ctx}", status="BLOCKED")
            fl = int(raw_fl)
            fl2 = int(raw_fl2)
            unsafe_mask = FlagsDocked | FlagsBeingInterdicted
            if not allow_landed:
                unsafe_mask |= FlagsLanded
            if not (fl & FlagsInMainShip) or (fl & unsafe_mask) or (fl2 & Flags2GlideMode):
                raise LoopHalt(f"planetary_escape_unsafe_state:{ctx}", status="BLOCKED")
            if (fl & FlagsOverHeating) and not heatsink_used and ap.keys.keys.get("DeployHeatSink"):
                self.log("Overheating during planetary escape — deploying Heat Sink")
                ap.keys.send("DeployHeatSink", hold=0.10)
                heatsink_used = True
            if fl & FlagsSupercruise:
                _, sc_alt, _ = _parse_planetary_altitude(st)
                return st, True, (sc_alt if sc_alt is not None else TARGET_PLANETARY_ESCAPE_SC_ALTITUDE_M)
            block_mask = FlagsCargoScoopDeployed
            if not allow_gear_down:
                block_mask |= FlagsLandingGearDown
            if not allow_mass_locked:
                block_mask |= FlagsFsdMassLocked
            if fl & block_mask:
                raise LoopHalt(f"planetary_escape_lock_or_gear:{ctx}", status="BLOCKED")
            p_ctx, cur_alt, cur_bad = _parse_planetary_altitude(st)
            if not p_ctx or cur_bad or cur_alt is None:
                raise LoopHalt(f"planetary_escape_altitude_undefined:{ctx}", status="BLOCKED")
            if cur_alt < min_floor_m:
                raise LoopHalt(
                    f"planetary_escape_altitude_drop:{ctx}(alt={cur_alt:.0f}m<floor={min_floor_m:.0f}m)",
                    status="BLOCKED",
                )
            if require_charging and not (fl & FlagsFsdCharging):
                raise LoopHalt(f"planetary_escape_fsd_charge_lost:{ctx}", status="BLOCKED")
            return st, False, cur_alt

        # Step 0.0: Planetary surface takeoff when landed (FlagsLanded == 1).
        # Hold UpThrustButton continuously at 0% throttle until liftoff (FlagsLanded -> 0),
        # climb clear of ground, and retract Landing Gear while maintaining upward thrust.
        if started_landed:
            if not ap.keys.keys.get("UpThrustButton"):
                raise LoopHalt("up_thrust_keybinding_missing_for_planetary_takeoff", status="BLOCKED")
            if not ap.keys.keys.get("LandingGearToggle"):
                raise LoopHalt("landing_gear_keybinding_missing_for_planetary_takeoff", status="BLOCKED")
            self.log(
                "Ship is landed on planetary surface — holding UpThrustButton at 0% throttle "
                "for liftoff and landing gear retraction..."
            )
            liftoff_deadline = time.monotonic() + 18.0
            liftoff_at: float | None = None
            gear_toggles = 0
            last_gear_toggle = 0.0
            alt_after_takeoff = start_alt_m

            ap.keys.send("UpThrustButton", state=1)
            try:
                while True:
                    st_to, in_sc_to, alt_to = _guard_normal_tick(
                        "takeoff",
                        require_charging=False,
                        allow_mass_locked=True,
                        allow_landed=(liftoff_at is None),
                        allow_gear_down=True,
                    )
                    alt_after_takeoff = alt_to
                    if in_sc_to:
                        break
                    fl_to = int(st_to.get("Flags", 0))
                    now_to = time.monotonic()
                    if liftoff_at is None:
                        if not (fl_to & FlagsLanded):
                            liftoff_at = now_to
                            self.log(
                                f"Planetary liftoff confirmed (alt={alt_to:.0f}m) — "
                                f"climbing clear of surface and retracting landing gear..."
                            )
                        elif now_to >= liftoff_deadline:
                            raise LoopHalt("planetary_liftoff_timeout", status="BLOCKED")
                    else:
                        gear_down = bool(fl_to & FlagsLandingGearDown)
                        climbed_enough = alt_to >= 35.0 or (now_to - liftoff_at) >= 2.2
                        if gear_down and climbed_enough and gear_toggles < 2 and (now_to - last_gear_toggle) >= 4.0:
                            ap.keys.send("LandingGearToggle", hold=0.10)
                            gear_toggles += 1
                            last_gear_toggle = now_to
                            self.log(f"Sent LandingGearToggle ({gear_toggles}/2) at alt={alt_to:.0f}m")
                        elif not gear_down and (alt_to >= 40.0 or (now_to - liftoff_at) >= 3.2):
                            self.log(
                                f"Planetary takeoff complete & landing gear retracted (alt={alt_to:.0f}m) — "
                                f"continuing ascent..."
                            )
                            break
                        if (now_to - liftoff_at) >= 14.0:
                            if gear_down:
                                raise LoopHalt("planetary_landing_gear_retract_timeout", status="BLOCKED")
                            break
                    time.sleep(0.10)
            finally:
                ap.keys.send("UpThrustButton", state=0)

            min_floor_m = max(0.0, alt_after_takeoff - 40.0)

        def _hold_escape_key(
            key_name: str,
            duration_s: float,
            ctx: str,
            *,
            require_charging: bool = True,
            allow_mass_locked: bool = False,
        ) -> bool:
            """Hold a steering/thruster key during planetary escape, returning True if SC entered mid-hold."""
            _, in_sc, _ = _guard_normal_tick(
                f"{ctx}_pre", require_charging=require_charging, allow_mass_locked=allow_mass_locked
            )
            if in_sc:
                return True
            end = time.monotonic() + max(0.08, float(duration_s))
            ap.keys.send(key_name, state=1)
            try:
                while time.monotonic() < end:
                    _, in_sc_now, _ = _guard_normal_tick(
                        ctx, require_charging=require_charging, allow_mass_locked=allow_mass_locked
                    )
                    if in_sc_now:
                        return True
                    time.sleep(0.08)
            finally:
                ap.keys.send(key_name, state=0)
            return False

        def _hold_escape_axes(
            key_durations: dict[str, float],
            ctx: str,
            *,
            require_charging: bool = True,
            allow_mass_locked: bool = False,
        ) -> bool:
            """Hold 1..3 steering keys simultaneously during planetary escape; returns True if SC entered."""
            plan = {k: max(0.08, float(d)) for k, d in key_durations.items() if float(d) > 0.0}
            if not plan:
                return False
            if len(plan) == 1:
                k, d = next(iter(plan.items()))
                return _hold_escape_key(
                    k, d, ctx, require_charging=require_charging, allow_mass_locked=allow_mass_locked
                )
            _, in_sc, _ = _guard_normal_tick(
                f"{ctx}_pre", require_charging=require_charging, allow_mass_locked=allow_mass_locked
            )
            if in_sc:
                return True
            now0 = time.monotonic()
            deadlines: dict[str, float] = {}
            try:
                for key_name, dur in plan.items():
                    ap.keys.send(key_name, state=1)
                    deadlines[key_name] = now0 + dur
                while deadlines:
                    _, in_sc_now, _ = _guard_normal_tick(
                        ctx, require_charging=require_charging, allow_mass_locked=allow_mass_locked
                    )
                    if in_sc_now:
                        return True
                    now = time.monotonic()
                    for key_name in sorted(list(deadlines), key=deadlines.get):
                        if now >= deadlines[key_name]:
                            ap.keys.send(key_name, state=0)
                            deadlines.pop(key_name, None)
                    if deadlines:
                        time.sleep(min(0.05, max(0.01, min(deadlines.values()) - time.monotonic())))
            finally:
                for key_name in list(deadlines):
                    try:
                        ap.keys.send(key_name, state=0)
                    except Exception:
                        pass
            return False

        # Step 0a: Level roll to the planetary artificial horizon at 0% throttle before climbing or
        # pitching up (eliminates sideways knife-edge bank where UpThrust / PitchUp lose vertical authority;
        # upright 0 deg vs inverted 180 deg is resolved safely by Step 0 descent check & Step 3 compass check).
        def _level_planetary_horizon() -> bool:
            """Bounded roll leveling to the visible planetary horizon. Returns True if SC entered mid-roll."""
            if not (ap.keys.keys.get("RollLeftButton") and ap.keys.keys.get("RollRightButton")):
                return False
            rpy_h = shr.resolve_rpy_profile(self.snapshot().ship_type)
            roll_rate_h = max(10.0, float(rpy_h.roll_50))
            deadline_h = time.monotonic() + 12.0
            miss_count = 0
            rolled_any = False
            prev_abs_tilt: float | None = None
            prev_sign = 0
            sign_flips = 0

            for _ in range(8):
                if time.monotonic() >= deadline_h:
                    break
                _, in_sc_h, _ = _guard_normal_tick("horizon_level", require_charging=False, allow_mass_locked=True)
                if in_sc_h:
                    return True
                bgr_h, _ = self._capture_bgr()
                det = shr.detect_planetary_horizon_roll(bgr_h)
                if det is None:
                    miss_count += 1
                    if miss_count >= 2:
                        break
                    time.sleep(0.08)
                    continue
                miss_count = 0
                tilt_deg, conf = det
                if abs(tilt_deg) <= 8.0:
                    if rolled_any:
                        self.log(f"Planetary horizon leveled (tilt={tilt_deg:+.1f} deg, conf={conf:.2f})")
                    break

                cur_sign = -1 if tilt_deg < 0.0 else 1
                if prev_sign and cur_sign != prev_sign:
                    sign_flips += 1
                    if sign_flips >= 2:
                        self.log(f"Planetary horizon leveling converged/oscillating (tilt={tilt_deg:+.1f} deg) — continuing")
                        break
                if prev_abs_tilt is not None and abs(tilt_deg) > (prev_abs_tilt + 8.0):
                    self.log(
                        f"Planetary horizon tilt increased ({prev_abs_tilt:.1f} -> {abs(tilt_deg):.1f} deg) — "
                        f"stopping roll leveling and continuing"
                    )
                    break

                prev_abs_tilt = abs(tilt_deg)
                prev_sign = cur_sign
                roll_key = "RollLeftButton" if tilt_deg < 0.0 else "RollRightButton"
                dur = min(1.8, max(0.10, (abs(tilt_deg) * 0.72) / roll_rate_h))
                self.log(
                    f"Leveling planetary horizon (tilt={tilt_deg:+.1f} deg, conf={conf:.2f}) -> "
                    f"{roll_key} {dur:.2f}s at 0% throttle"
                )
                rolled_any = True
                if _hold_escape_key(
                    roll_key,
                    dur,
                    "horizon_level_roll",
                    require_charging=False,
                    allow_mass_locked=True,
                ):
                    return True
                time.sleep(0.18)
            return False

        if _level_planetary_horizon():
            pass

        # Step 0: If low above surface (< 2.8 km) or in planetary surface mass-lock (< 2 km),
        # climb vertically clear at 0% main throttle using UpThrustButton (Key_R) before charging FSD!
        st_cur, in_sc_cur, alt_cur = _guard_normal_tick("step0_check", allow_mass_locked=True)
        if not in_sc_cur and (
            bool(int(st_cur.get("Flags", 0)) & FlagsFsdMassLocked)
            or alt_cur < TARGET_PLANETARY_SURFACE_CLEAR_ALTITUDE_M
        ):
            if not ap.keys.keys.get("UpThrustButton"):
                raise LoopHalt("up_thrust_keybinding_missing_for_planetary_masslock_escape", status="BLOCKED")
            rpy_low = shr.resolve_rpy_profile(self.snapshot().ship_type)
            roll_rate_low = max(10.0, float(rpy_low.roll_50))
            pitch_rate_low = max(8.0, float(rpy_low.pitch_50))
            self.log(
                f"Low planetary altitude / surface mass-lock (alt={alt_cur / 1000.0:.2f} km) — "
                f"climbing via UpThrustButton at 0% throttle to >= {TARGET_PLANETARY_SURFACE_CLEAR_ALTITUDE_M / 1000.0:.1f} km..."
            )
            climb0_deadline = time.monotonic() + 90.0
            inverted_flipped = False
            reorient_tries = 0
            while time.monotonic() < climb0_deadline:
                st_seg, in_sc_seg, alt_before = _guard_normal_tick("step0_loop", allow_mass_locked=True)
                if in_sc_seg:
                    break
                if (not (int(st_seg.get("Flags", 0)) & FlagsFsdMassLocked)) and alt_before >= TARGET_PLANETARY_SURFACE_CLEAR_ALTITUDE_M:
                    self.log(f"Cleared planetary surface mass-lock cleanly (alt={alt_before / 1000.0:.2f} km)!")
                    break

                # Hold UpThrustButton CONTINUOUSLY while altitude is climbing; Elite Dangerous only
                # flushes slow Altitude changes to Status.json every ~4-6s, so evaluate progress on
                # 6.5s windows (never braking every 2.2s!).
                action_needed: str | None = None
                delta_m = 0.0
                alt_after = alt_before
                win_start_t = time.monotonic()
                win_start_alt = alt_before
                win_start_ts = str(st_seg.get("timestamp", ""))

                ap.keys.send("UpThrustButton", state=1)
                try:
                    while time.monotonic() < climb0_deadline:
                        st_t, in_sc_t, alt_t = _guard_normal_tick("step0_upthrust", allow_mass_locked=True)
                        alt_after = alt_t
                        if in_sc_t:
                            break
                        if (not (int(st_t.get("Flags", 0)) & FlagsFsdMassLocked)) and alt_t >= TARGET_PLANETARY_SURFACE_CLEAR_ALTITUDE_M:
                            self.log(f"Cleared planetary surface mass-lock cleanly (alt={alt_t / 1000.0:.2f} km)!")
                            break
                        if (win_start_alt - alt_t) >= 35.0:
                            # Immediate descent detection (ship upside down -> dorsal thrusters pushing toward surface):
                            # release UpThrust immediately and roll 180 deg upright without waiting 6.5s!
                            delta_m = alt_t - win_start_alt
                            action_needed = "flip"
                            break
                        now_u = time.monotonic()
                        elapsed_win = now_u - win_start_t
                        ts_changed = str(st_t.get("timestamp", "")) != win_start_ts
                        if elapsed_win >= 6.5 and (ts_changed or elapsed_win >= 9.0):
                            delta_m = alt_t - win_start_alt
                            if delta_m >= 10.0:
                                # Climbing cleanly — keep holding UpThrustButton continuously!
                                min_floor_m = max(min_floor_m, alt_t - 450.0)
                                self.log(
                                    f"UpThrust climbing cleanly: alt={alt_t / 1000.0:.2f} km "
                                    f"(+{delta_m:.0f}m, mass_locked={bool(int(st_t.get('Flags', 0)) & FlagsFsdMassLocked)})"
                                )
                                win_start_t = now_u
                                win_start_alt = alt_t
                                win_start_ts = str(st_t.get("timestamp", ""))
                                continue
                            action_needed = "flip" if delta_m < -25.0 else "reorient"
                            break
                        time.sleep(0.10)
                finally:
                    ap.keys.send("UpThrustButton", state=0)

                if action_needed is None:
                    st_chk0, in_sc_chk0, alt_chk0 = _guard_normal_tick("step0_done_chk", allow_mass_locked=True)
                    if in_sc_chk0 or (
                        (not (int(st_chk0.get("Flags", 0)) & FlagsFsdMassLocked))
                        and alt_chk0 >= TARGET_PLANETARY_SURFACE_CLEAR_ALTITUDE_M
                    ):
                        break
                    continue

                if action_needed == "flip":
                    if not inverted_flipped:
                        self.log(f"UpThrust decreased altitude ({delta_m:+.0f}m) — rolling 180 deg upright at 0% throttle...")
                        _hold_escape_key(
                            "RollRightButton",
                            min(7.5, max(2.0, 180.0 / roll_rate_low)),
                            "step0_roll_upright",
                            require_charging=False,
                            allow_mass_locked=True,
                        )
                        inverted_flipped = True
                        time.sleep(0.25)
                        continue
                    raise LoopHalt(
                        f"planetary_low_climb_descending(alt={alt_after:.0f}m,delta={delta_m:+.0f}m)",
                        status="BLOCKED",
                    )

                if reorient_tries < 3:
                    reorient_tries += 1
                    self.log(
                        f"UpThrust altitude flat ({delta_m:+.0f}m over 6.5s) — pitching +45 deg at 0% throttle "
                        f"({reorient_tries}/3)..."
                    )
                    _hold_escape_key(
                        "PitchUpButton",
                        min(4.5, max(1.8, 45.0 / pitch_rate_low)),
                        "step0_reorient_pitch",
                        require_charging=False,
                        allow_mass_locked=True,
                    )
                    time.sleep(0.25)
                    continue
                raise LoopHalt(
                    f"planetary_low_climb_stalled(alt={alt_after:.0f}m,delta={delta_m:+.0f}m)",
                    status="BLOCKED",
                )
            else:
                raise LoopHalt("planetary_low_climb_timeout", status="BLOCKED")

            # Refresh strict altitude floor now that we are safely clear of surface mass-lock
            _, _, alt_post0 = _guard_normal_tick("step0_complete", allow_mass_locked=False)
            min_floor_m = max(2_000.0, alt_post0 - min(MAX_PLANETARY_ESCAPE_ALTITUDE_DROP_M, max(500.0, alt_post0 - 2_000.0)))

        # Step 1: Wait out any FSD cooldown at 0% throttle
        if int(st_init.get("Flags", 0)) & FlagsFsdCooldown:
            self.log("Waiting for FSD cooldown at 0% throttle before planetary escape...")
            cd_deadline = time.monotonic() + 48.0
            while time.monotonic() < cd_deadline:
                st_c, in_sc, _ = _guard_normal_tick("cooldown")
                if in_sc or not (int(st_c.get("Flags", 0)) & FlagsFsdCooldown):
                    break
                time.sleep(0.35)
            else:
                raise LoopHalt("planetary_escape_fsd_cooldown_timeout", status="BLOCKED")

        # Retract hardpoints if deployed before charging FSD
        self._ensure_hardpoints_retracted(ap)
        st_pre_fsd, in_sc, _ = _guard_normal_tick("pre_fsd")

        # Step 2: Charge Supercruise AT 0% THROTTLE so Escape Vector illuminates without diving!
        if not in_sc and not (int(st_pre_fsd.get("Flags", 0)) & FlagsFsdCharging):
            if not ap.keys.keys.get("Supercruise"):
                raise LoopHalt("supercruise_keybinding_missing_for_planetary_escape", status="BLOCKED")
            ap.keys.send("SetSpeedZero", repeat=2)
            started = False
            for sc_try in range(2):
                ap.keys.send("Supercruise", hold=0.10)
                charge_wait = time.monotonic() + 4.5
                while time.monotonic() < charge_wait:
                    st_c, in_sc_c, _ = _guard_normal_tick("charge_confirm")
                    if in_sc_c or (int(st_c.get("Flags", 0)) & FlagsFsdCharging):
                        started = True
                        in_sc = in_sc_c
                        break
                    time.sleep(0.2)
                if started:
                    break
                bgr_hp, _ = self._capture_bgr()
                hp_warn, hp_txt = shr.detect_hardpoints_warning_banner(bgr_hp, self._ocr_batch)
                if sc_try == 0 and hp_warn:
                    self.log(f"Planetary escape FSD refused due to hardpoints ({hp_txt!r}) — retracting and retrying...")
                    ap.keys.send("DeployHardpointToggle", hold=0.10)
                    time.sleep(3.5)
                    continue
                raise LoopHalt("planetary_escape_fsd_charge_not_confirmed", status="BLOCKED")

        # Step 3: Pitch straight UP to the cyan Escape Vector AT 0% THROTTLE (never pitch down blind!)
        if not in_sc:
            if self._rt_models is None:
                from MachineLearning import RapidMachLearn
                self._rt_models = RapidMachLearn()
            rpy = shr.resolve_rpy_profile(self.snapshot().ship_type)
            pitch_rate = max(6.0, float(rpy.pitch_50))
            yaw_rate = max(4.0, float(rpy.yaw_50))
            roll_rate = max(10.0, float(rpy.roll_50))

            align_deadline = time.monotonic() + 75.0
            ev_centered_hits = 0
            compass_centered_hits = 0
            pitched_up_deg = 0.0
            ev_seen = False
            ev_rolled_upright = False

            while time.monotonic() < align_deadline:
                _, in_sc, _ = _guard_normal_tick("align_ev", require_charging=True)
                if in_sc:
                    break
                bgr_ev, _ = self._capture_bgr()
                ret = shr.detect_escape_vector_reticle(bgr_ev)
                if ret is not None:
                    dx, dy = ret
                    if not ev_seen:
                        self.log(f"Planetary Escape Vector reticle acquired (dx={dx:+.3f}, dy={dy:+.3f}) — centering at 0% throttle...")
                        ev_seen = True
                    compass_centered_hits = 0
                    if abs(dx) <= 0.045 and abs(dy) <= 0.045:
                        ev_centered_hits += 1
                        if ev_centered_hits >= 2:
                            self.log("Planetary Escape Vector centered — ready for full-throttle ascent!")
                            break
                        time.sleep(0.10)
                        continue
                    ev_centered_hits = 0
                    ev_axes: dict[str, float] = {}
                    if abs(dy) > 0.03:
                        key = "PitchUpButton" if dy < 0 else "PitchDownButton"
                        ev_axes[key] = min(1.0, max(0.08, abs(dy) * 4.5))
                    if abs(dx) > 0.03:
                        key = "YawRightButton" if dx > 0 else "YawLeftButton"
                        ev_axes[key] = min(1.0, max(0.08, abs(dx) * 5.0))
                    if ev_axes and _hold_escape_axes(ev_axes, "align_ev_axes"):
                        in_sc = True
                        break
                    time.sleep(0.10)
                    continue

                # Reticle not yet visible on windshield: check compass for inverted attitude
                # (Escape Vector strongly below ship -> roll 180 deg upright at 0% throttle once),
                # and check compass centering after climbing >= 45 deg.
                ev_centered_hits = 0
                nav = ap.get_nav_offset(ap.scrReg, provider=self._rt_models, frame=bgr_ev)
                if not ev_rolled_upright and nav is not None and float(nav.get("pit", 0.0)) < -25.0:
                    self.log(
                        f"Escape Vector is below ship on compass (pit={float(nav.get('pit', 0.0)):+.1f} deg) — "
                        f"rolling 180 deg upright at 0% throttle..."
                    )
                    if _hold_escape_key("RollRightButton", min(7.5, max(2.0, 180.0 / roll_rate)), "align_ev_roll_upright"):
                        in_sc = True
                        break
                    ev_rolled_upright = True
                    time.sleep(0.15)
                    continue
                if pitched_up_deg >= 45.0 and nav is not None:
                    z = float(nav.get("z", 0.0))
                    pit = float(nav.get("pit", 0.0))
                    yaw = float(nav.get("yaw", 0.0))
                    if z > 0.0 and abs(pit) <= 7.0 and abs(yaw) <= 7.0:
                        compass_centered_hits += 1
                        if compass_centered_hits >= 3:
                            self.log("Planetary Escape Vector centered via compass after climb — ready for ascent!")
                            break
                        time.sleep(0.12)
                        continue
                    compass_centered_hits = 0
                    if z > 0.0 and pit > 5.0 and abs(yaw) > 8.0:
                        key = "YawRightButton" if yaw > 0 else "YawLeftButton"
                        dur = min(0.9, max(0.10, (abs(yaw) * 0.65) / yaw_rate))
                        if _hold_escape_key(key, dur, "align_ev_compass_yaw"):
                            in_sc = True
                            break
                else:
                    compass_centered_hits = 0

                if pitched_up_deg >= 300.0:
                    raise LoopHalt("planetary_escape_vector_not_found_after_pitch_up", status="BLOCKED")

                step_deg = 16.0
                step_dur = min(1.3, max(0.35, step_deg / pitch_rate))
                if _hold_escape_key("PitchUpButton", step_dur, "align_ev_pitch_up"):
                    in_sc = True
                    break
                pitched_up_deg += step_deg
                time.sleep(0.12)
            else:
                raise LoopHalt("planetary_escape_vector_align_timeout", status="BLOCKED")

        # Step 4: Engage 100% throttle ONLY now that nose is aligned straight up to Escape Vector
        if not in_sc:
            _, in_sc, _ = _guard_normal_tick("pre_throttle_100", require_charging=True)
        if not in_sc:
            self.log("Engaging 100% throttle along Escape Vector to enter Supercruise...")
            ap.keys.send("SetSpeed100", hold=0.10)
            engage_t0 = time.monotonic()
            engage_deadline = engage_t0 + 25.0
            reasserted = False
            try:
                while time.monotonic() < engage_deadline:
                    _, in_sc, _ = _guard_normal_tick("engage_sc", require_charging=True)
                    if in_sc:
                        break
                    if not reasserted and (time.monotonic() - engage_t0) >= 3.0:
                        ap.keys.send("SetSpeed100", hold=0.10)
                        reasserted = True
                    bgr_e, _ = self._capture_bgr()
                    ret_e = shr.detect_escape_vector_reticle(bgr_e)
                    if ret_e is not None:
                        dx, dy = ret_e
                        if abs(dy) > 0.03:
                            key = "PitchUpButton" if dy < 0 else "PitchDownButton"
                            if _hold_escape_key(key, min(0.6, max(0.08, abs(dy) * 3.5)), "engage_ev_pitch"):
                                in_sc = True
                                break
                        if abs(dx) > 0.03:
                            key = "YawRightButton" if dx > 0 else "YawLeftButton"
                            if _hold_escape_key(key, min(0.6, max(0.08, abs(dx) * 4.0)), "engage_ev_yaw"):
                                in_sc = True
                                break
                    time.sleep(0.15)
                else:
                    raise LoopHalt("planetary_escape_supercruise_entry_timeout", status="BLOCKED")
            except Exception:
                ap.keys.send("SetSpeedZero", repeat=2)
                ap.speed_demand = None
                raise

        # Step 5: Climb completely clear of planetary orbital zone (FlagsHasLatLong == 0) in Supercruise.
        # Do NOT stop early at 450 km while still in orbital cruise, or the subsequent bypass would pitch
        # sideways off the radial Escape Vector!
        self.log(
            f"Entered Supercruise from planet — climbing clear of orbital zone "
            f"(min safe >= {TARGET_PLANETARY_ESCAPE_SC_ALTITUDE_M / 1000.0:.0f} km, target: exit orbital cruise)..."
        )
        ap.keys.send("SetSpeed100", hold=0.10)
        climb_deadline = time.monotonic() + 65.0
        peak_alt_m = 0.0
        last_alt_m: float | None = None
        passed_min_logged = False
        cleared_orbital_zone = False
        try:
            while time.monotonic() < climb_deadline:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_planetary_sc_climb: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt("game_foreground_lost_during_planetary_sc_climb", status="STOPPED")
                st_sc = _read_stable_json(self.journal_dir / "Status.json")
                fl_sc = int(st_sc.get("Flags", 0))
                if not (fl_sc & FlagsSupercruise):
                    raise LoopHalt("planetary_escape_lost_supercruise_during_climb", status="BLOCKED")
                p_ctx, alt_sc, bad_sc = _parse_planetary_altitude(st_sc)
                if not p_ctx:
                    self.log("Cleared planetary orbital zone completely!")
                    cleared_orbital_zone = True
                    break
                if bad_sc or alt_sc is None:
                    raise LoopHalt("planetary_escape_sc_altitude_undefined", status="BLOCKED")
                last_alt_m = alt_sc
                if alt_sc > peak_alt_m:
                    peak_alt_m = alt_sc
                elif peak_alt_m - alt_sc > 25_000.0:
                    raise LoopHalt(
                        f"planetary_escape_descending_in_sc(alt={alt_sc:.0f}m,peak={peak_alt_m:.0f}m)",
                        status="BLOCKED",
                    )
                if alt_sc >= TARGET_PLANETARY_ESCAPE_SC_ALTITUDE_M and not passed_min_logged:
                    self.log(
                        f"Passed {alt_sc / 1000.0:.0f} km in Supercruise — continuing radial climb out of orbital zone..."
                    )
                    passed_min_logged = True
                time.sleep(0.20)
        finally:
            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None

        if not cleared_orbital_zone:
            if last_alt_m is None or last_alt_m < TARGET_PLANETARY_ESCAPE_SC_ALTITUDE_M:
                raise LoopHalt(
                    f"planetary_escape_climb_timeout(alt={last_alt_m},peak={peak_alt_m:.0f}m)",
                    status="BLOCKED",
                )
            self.log(
                f"Reached high Supercruise orbital altitude ({last_alt_m / 1000.0:.0f} km); proceeding carefully."
            )

        time.sleep(0.6)
        self._assert_safe_supercruise("planetary_escape_complete")

    def recover_star_drop(self):
        snap = self.snapshot()
        if (not snap.dropped_at_primary or not snap.verified_departure or not snap.foreground
                or snap.interdicted or snap.overheating or snap.in_danger or self.should_stop()[0]):
            raise LoopHalt("star_escape_not_verified")
        self.log("[AUTO] Confirmed primary star drop; recovering via Supercruise escape vector")
        ap = self._ensure_ap()
        try:
            self._ensure_supercruise_for_station_approach(ap, star_escape=True)
        except LoopHalt:
            try:
                status = _read_stable_json(self.journal_dir / "Status.json")
                if int(status.get("Flags", 0)) & FlagsFsdCharging and _find_game_window()[1]:
                    result = cancel_fsd_charge(self.journal_dir, keys=ap.keys)
                    self.log(f"Star escape FSD cancellation: {result}")
            except Exception as exc:
                self.log(f"Star escape cancellation unconfirmed: {exc}")
            raise

    def _ensure_supercruise_for_station_approach(self, ap, *, star_escape=False) -> None:
        """If currently in normal space (e.g. after relogging or emergency drop near star), clear star and enter Supercruise."""
        from EDAP_data import FlagsFsdCharging, FlagsFsdCooldown, FlagsSupercruise

        st_raw = _read_stable_json(self.journal_dir / "Status.json")
        fl = int(st_raw.get("Flags", 0))
        if fl & FlagsSupercruise:
            return

        # Wait out any FSD cooldown (e.g. 40s after an emergency drop)
        if fl & FlagsFsdCooldown:
            self.log("Waiting for FSD cooldown to finish before entering Supercruise...")
            cd_deadline = time.monotonic() + 48.0
            while time.monotonic() < cd_deadline:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_waiting_fsd_cooldown: {why}", status="STOPPED")
                st_c = _read_stable_json(self.journal_dir / "Status.json")
                if not (int(st_c.get("Flags", 0)) & FlagsFsdCooldown):
                    break
                time.sleep(0.4)

        self.log("Ship is in normal space — retracting hardpoints (if out), clearing star, and entering Supercruise...")
        self._ensure_hardpoints_retracted(ap)
        self._pitch_clear_of_star(ap, extra_pitch_s=2.0, fly_away_s=0.0)

        # Load the compass model before charging. A cold start costs seconds
        # during which a ship at a star's exclusion limit is heating rapidly.
        if self._rt_models is None:
            from MachineLearning import RapidMachLearn
            self._rt_models = RapidMachLearn()
        baseline = self.snapshot()
        initial_hull = baseline.hull_pct
        if star_escape:
            if (not baseline.dropped_at_primary or not baseline.verified_departure or not baseline.foreground
                    or baseline.gui_focus or baseline.in_danger or baseline.overheating or baseline.interdicted
                    or self.should_stop()[0] or not ap.keys.keys.get("DeployHeatSink")
                    or not ap.keys.keys.get("Supercruise")):
                raise LoopHalt("cannot_prepare_star_escape")
            self.log("Deploying heat sink before primary-star escape charge")
            ap.keys.send("DeployHeatSink", hold=0.10)
            time.sleep(0.35)
            if self.should_stop()[0] or not _find_game_window()[1]:
                raise LoopHalt("stopped_before_star_escape", status="STOPPED")

        st_raw = _read_stable_json(self.journal_dir / "Status.json")
        fl = int(st_raw.get("Flags", 0))
        if fl & FlagsSupercruise:
            return

        if not (fl & FlagsFsdCharging):
            if not ap.keys.keys.get("Supercruise"):
                raise LoopHalt("supercruise_keybinding_missing_for_station_approach")
            for sc_try in range(2):
                ap.keys.send("Supercruise", hold=0.10)
                charge_wait = time.monotonic() + 4.5
                started = False
                while time.monotonic() < charge_wait:
                    stopped, why = self.should_stop()
                    if stopped:
                        raise LoopHalt(f"stopped_entering_supercruise: {why}", status="STOPPED")
                    st_c = _read_stable_json(self.journal_dir / "Status.json")
                    cfl = int(st_c.get("Flags", 0))
                    if cfl & (FlagsSupercruise | FlagsFsdCharging):
                        started = True
                        break
                    time.sleep(0.2)
                if started:
                    break
                # Check if FSD refused due to hardpoints deployed ('FSD не включен: выпущены гнезда')
                bgr_hp, _ = self._capture_bgr()
                hp_warn, hp_txt = shr.detect_hardpoints_warning_banner(bgr_hp, self._ocr_batch)
                if sc_try == 0 and hp_warn:
                    self.log(f"FSD refused due to hardpoints ({hp_txt!r}) — retracting and retrying Supercruise...")
                    ap.keys.send("DeployHardpointToggle", hold=0.10)
                    time.sleep(3.5)
                    continue
                raise LoopHalt("supercruise_charge_not_confirmed_for_station_approach", status="UNCERTAIN_NEEDS_REVIEW")

        ap.keys.send("SetSpeed100", hold=0.10)
        enter_deadline = time.monotonic() + 55.0
        reasserted = False
        escape_logged = False
        t0 = time.monotonic()
        rpy = shr.resolve_rpy_profile(self.snapshot().ship_type)
        pitch_rate = max(6.0, float(rpy.pitch_50))
        yaw_rate = max(4.0, float(rpy.yaw_50))

        while time.monotonic() < enter_deadline:
            stopped, why = self.should_stop()
            if stopped:
                ap.keys.send("SetSpeedZero", repeat=2)
                raise LoopHalt(f"stopped_waiting_supercruise: {why}", status="STOPPED")
            _, fg = _find_game_window()
            if not fg:
                ap.keys.send("SetSpeedZero", repeat=2)
                raise LoopHalt("game_foreground_lost_entering_supercruise", status="STOPPED")
            cur = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
            if cur.interdicted or cur.docked:
                ap.keys.send("SetSpeedZero", repeat=2)
                raise LoopHalt("hazard_entering_supercruise_for_station_approach", status="BLOCKED")
            if cur.overheating or cur.hull_pct < initial_hull or cur.in_danger:
                ap.keys.send("SetSpeedZero", repeat=2)
                raise LoopHalt("hazard_during_star_escape")
            st_c = _read_stable_json(self.journal_dir / "Status.json")
            cfl = int(st_c.get("Flags", 0))
            if cfl & FlagsSupercruise:
                # Fly away from star for 8 seconds before turning toward station
                self.log("Entered Supercruise — flying 8s clear of star exclusion zone before turning to station...")
                fly_end = time.monotonic() + 8.0
                ap.keys.send("SetSpeed50", hold=0.10)
                while time.monotonic() < fly_end:
                    stopped, why = self.should_stop()
                    if stopped:
                        ap.keys.send("SetSpeedZero", repeat=2)
                        raise LoopHalt(f"stopped_clearing_star_in_sc: {why}", status="STOPPED")
                    safe = self.snapshot()
                    if (not safe.foreground or not safe.supercruise or safe.interdicted or safe.overheating
                            or safe.in_danger or safe.hull_pct < initial_hull):
                        ap.keys.send("SetSpeedZero", repeat=2)
                        raise LoopHalt("hazard_clearing_star_after_entry")
                    time.sleep(0.2)
                ap.keys.send("SetSpeedZero", repeat=2)
                ap.speed_demand = None
                time.sleep(0.6)
                return

            elapsed = time.monotonic() - t0
            if (cfl & FlagsFsdCharging) and not reasserted and elapsed >= 5.5:
                ap.keys.send("SetSpeed100", hold=0.10)
                reasserted = True

            # Escape Vector ('Курс отхода') tracking: track full-windshield cyan reticle immediately,
            # falling back to compass (with brief memory across cyan compass blinks) when behind ship.
            if (cfl & FlagsFsdCharging) and (star_escape or elapsed >= 2.0):
                bgr_ev, _ = self._capture_bgr()
                ret = shr.detect_escape_vector_reticle(bgr_ev)
                if ret is not None:
                    dx, dy = ret
                    if not escape_logged:
                        self.log(f"Escape Vector reticle detected (dx={dx:+.3f}, dy={dy:+.3f}) — centering...")
                        escape_logged = True
                    # Preserve the reticle's normalized dead zone. Only bank on
                    # calibrated compass angles, never on a pixel offset.
                    axes = {}
                    if abs(dx) > 0.02:
                        axes["YawRightButton" if dx > 0 else "YawLeftButton"] = min(0.45, max(0.08, abs(dx)*6))
                    if abs(dy) > 0.02:
                        axes["PitchUpButton" if dy < 0 else "PitchDownButton"] = min(0.45, max(0.08, abs(dy)*5))
                    self._hold_axes_guarded(ap, axes, guard_context="escape_reticle")
                    ap.keys.send("SetSpeed100", hold=0.08)
                elif elapsed >= (1.0 if star_escape else 5.0):
                    nav = ap.get_nav_offset(ap.scrReg, provider=self._rt_models, frame=bgr_ev)
                    if nav is not None:
                        if not escape_logged:
                            self.log(f"Escape Vector active on compass (z={nav.get('z')}, pit={nav.get('pit')}, yaw={nav.get('yaw')}) — turning...")
                            escape_logged = True
                        z = float(nav.get("z", 0.0))
                        pit = float(nav.get("pit", 0.0))
                        yaw = float(nav.get("yaw", 0.0))
                        axes = space_alignment_axes(pit, yaw, pitch_rate, yaw_rate, max(10, rpy.roll_50),
                            bool(ap.keys.keys.get("RollLeftButton") and ap.keys.keys.get("RollRightButton")),
                            behind=z < 0, cap=0.45)
                        self._hold_axes_guarded(ap, axes, guard_context="escape_compass")
                        ap.keys.send("SetSpeed100", hold=0.08)
            time.sleep(0.15)

        ap.keys.send("SetSpeedZero", repeat=2)
        raise LoopHalt("supercruise_entry_timeout_for_station_approach", status="UNCERTAIN_NEEDS_REVIEW")

    def _try_collect_station_exit_receipt(
        self,
        ap,
        base_cursor: Cursor,
        destination: StationEndpoint,
        *,
        wait_s: float = 3.5,
    ) -> StationExitReceipt | None:
        """If Supercruise ended because native SCA cleanly dropped at destination station, return its receipt."""
        deadline = time.monotonic() + max(0.2, float(wait_s))
        cur = base_cursor
        drop_rec = None
        exit_rec = None
        target_cf = destination.station.casefold()
        while time.monotonic() < deadline:
            batch = read_events(self.journal_dir, cur, max_records=300)
            if not batch.capped and not batch.pending_line and batch.cursor.file == cur.file:
                for rec in batch.records:
                    ev = rec.data.get("event")
                    if ev == "SupercruiseDestinationDrop":
                        drop_rec = rec
                    elif ev == "SupercruiseExit":
                        exit_rec = rec
                cur = batch.cursor
            if exit_rec is not None:
                break
            time.sleep(0.2)
        if exit_rec is None:
            return None
        if (
            exit_rec.data.get("BodyType") != "Station"
            or int(exit_rec.data.get("SystemAddress", 0)) != destination.system_address
            or str(exit_rec.data.get("Body", "")).casefold() != target_cf
        ):
            return None
        market_id = int(drop_rec.data.get("MarketID", 0)) if drop_rec is not None else destination.market_id
        if market_id != destination.market_id:
            return None
        ap.keys.send("SetSpeedZero", repeat=2)
        ap.speed_demand = None
        self.log(f"Native Supercruise Assist completed station drop at {destination.station} during alignment!")
        return StationExitReceipt(
            drop_event_id=drop_rec.identity if drop_rec is not None else exit_rec.identity,
            exit_event_id=exit_rec.identity,
            system=str(exit_rec.data.get("StarSystem", "")),
            system_address=int(exit_rec.data.get("SystemAddress", 0)),
            station=str(exit_rec.data.get("Body", "")),
            market_id=market_id,
            body_id=int(exit_rec.data.get("BodyID", 0)),
            cursor=_cursor_dict(cur),
        )

    def select_and_approach_station(
        self,
        destination: StationEndpoint,
        *,
        use_sca: bool,
        timeout_s: int,
        allow_occlusion_bypass: bool,
    ) -> StationExitReceipt:
        from EDAP_data import Flags2SupercruiseAssistActive, FlagsHasLatLong, FlagsSupercruise

        ap = self._ensure_ap()
        snap = self.snapshot()

        # Enter Supercruise FIRST if currently in normal space (transitioning normal->SC clears SCA!).
        # Fail closed immediately if in normal space near a planet OR in SC with unsafe/undefined altitude.
        st_init = _read_stable_json(self.journal_dir / "Status.json")
        init_flags = st_init.get("Flags")
        if isinstance(init_flags, bool) or not isinstance(init_flags, int):
            raise LoopHalt("invalid_status_flags:select_and_approach_entry", status="BLOCKED")
        init_planetary, _, _ = _parse_planetary_altitude(st_init)
        entered_sc_now = False
        just_escaped_planet = False
        if not (init_flags & FlagsSupercruise):
            if init_planetary:
                if self.route.safety.allow_planetary_escape:
                    self._escape_planet_normal_space_to_supercruise(ap)
                    entered_sc_now = True
                    just_escaped_planet = True
                else:
                    _, why_ns = check_supercruise_safety(st_init, context="select_and_approach_entry")
                    raise LoopHalt(why_ns, status="BLOCKED")
            else:
                self._ensure_supercruise_for_station_approach(ap)
                entered_sc_now = True
        else:
            self._assert_safe_supercruise("select_and_approach_entry")
            if init_planetary:
                # Zero throttle before opening Nav Panel in Orbital Cruise so the ship cannot descend to drop altitude.
                ap.keys.send("SetSpeedZero", repeat=2)
                ap.speed_demand = None
                time.sleep(0.25)

        # Select target orbital station in Left Nav Panel and enable SCA while ALREADY in Supercruise
        st_pre_nav = self._assert_safe_supercruise("pre_nav_select")
        sca_already_active = bool(int(st_pre_nav.get("Flags2", 0)) & Flags2SupercruiseAssistActive)
        if use_sca and not sca_already_active and not entered_sc_now:
            # Also check cockpit HUD for armed SCA banner (active before Flags2 turns on!)
            bgr_hud, _ = self._capture_bgr()
            hud_sca_ok, hud_sca_txt = shr.detect_sca_armed_banner(bgr_hud, self._ocr_batch)
            if hud_sca_ok:
                sca_already_active = True
                self.log(f"SCA already armed on cockpit HUD ({hud_sca_txt!r}) — skipping Nav Panel toggle")
        sca_engaged = self._select_station_in_nav_panel(
            ap,
            destination,
            engage_sca=use_sca,
            force_open_for_sca=bool(use_sca and (entered_sc_now or not sca_already_active)),
        )
        time.sleep(0.35)

        # Fail closed if Supercruise was lost or altitude dropped dangerously during Nav Panel selection
        st_raw = self._assert_safe_supercruise("post_nav_select")
        dest_id = identity(st_raw)
        if dest_id[0] != destination.system_address or dest_id[2].casefold() != destination.station.casefold():
            raise LoopHalt(f"selected_station_status_mismatch: {dest_id}")

        if sca_engaged or use_sca:
            rpy_sc = shr.resolve_rpy_profile(snap.ship_type)
            sc_pitch_rate = max(6.0, float(rpy_sc.pitch_50))

            def _ensure_star_cleared_in_sc(ctx: str, *, extra_pitch_s: float = 2.2) -> bool:
                """If a star disk is still visible ahead on the windshield, stop and pitch UP until
                completely clear of the star exclusion zone before accelerating in Supercruise.
                """
                bgr_s, _ = self._capture_bgr()
                cov_s = shr.star_ahead_coverage(bgr_s)
                sun_s = bool(ap.is_sun_dead_ahead(ap.scrReg))
                if cov_s < 3.0 and not sun_s:
                    return False
                self.log(
                    f"Star ahead during {ctx} (coverage={cov_s:.1f}%, sun_ahead={sun_s}) — "
                    f"stopping and pitching clear of star exclusion zone..."
                )
                ap.keys.send("SetSpeedZero", repeat=2)
                ap.speed_demand = None
                pitch_dl = time.monotonic() + 12.0
                ap.keys.send("PitchUpButton", state=1)
                try:
                    while time.monotonic() < pitch_dl:
                        stopped_s, why_s = self.should_stop()
                        if stopped_s:
                            raise LoopHalt(f"stopped_clearing_star_{ctx}: {why_s}", status="STOPPED")
                        _, fg_s = _find_game_window()
                        if not fg_s:
                            raise LoopHalt(f"game_foreground_lost_clearing_star_{ctx}", status="STOPPED")
                        self._assert_safe_supercruise(f"star_clear_{ctx}")
                        bgr_c, _ = self._capture_bgr()
                        if shr.star_ahead_coverage(bgr_c) < 2.5 and not ap.is_sun_dead_ahead(ap.scrReg):
                            break
                        time.sleep(0.15)
                    # Extra pitch margin past visible limb to clear the invisible yellow exclusion zone
                    if extra_pitch_s > 0.0:
                        extra_end = time.monotonic() + extra_pitch_s
                        while time.monotonic() < extra_end:
                            stopped_s, why_s = self.should_stop()
                            if stopped_s:
                                raise LoopHalt(f"stopped_clearing_star_{ctx}: {why_s}", status="STOPPED")
                            _, fg_s = _find_game_window()
                            if not fg_s:
                                raise LoopHalt(f"game_foreground_lost_clearing_star_{ctx}", status="STOPPED")
                            self._assert_safe_supercruise(f"star_clear_margin_{ctx}")
                            time.sleep(0.10)
                finally:
                    ap.keys.send("PitchUpButton", state=0)
                time.sleep(0.25)
                return True

            def _fly_around_obscuring_planet(
                reason: str,
                leg_s: float,
                attempt_idx: int,
                *,
                skip_initial_pitch: bool = False,
            ) -> tuple[bool, bool]:
                st_p = self._assert_safe_supercruise("planet_bypass_start")
                self.log(
                    f"Station {destination.station} obscured by planet/star ({reason}) — "
                    f"climbing away & flying around obstacle ({attempt_idx}/5, {leg_s:.0f}s)..."
                )
                ap.keys.send("SetSpeedZero", repeat=2)
                ap.speed_demand = None
                time.sleep(0.35)
                st_p = self._assert_safe_supercruise("planet_bypass_pre_pitch")
                in_oc = bool(int(st_p.get("Flags", 0)) & FlagsHasLatLong)
                if not skip_initial_pitch:
                    # Pitch up ~65 deg (never >70 deg) so we climb cleanly off the limb without
                    # over-rotating past zenith and pitching back toward the planet surface.
                    pitch_deg = 65.0 if in_oc else 70.0
                    pitch_dur = min(3.8, max(1.8, pitch_deg / sc_pitch_rate))
                    self._hold_key_guarded(
                        ap, "PitchUpButton", pitch_dur, require_supercruise=True, guard_context="planet_bypass_pitch"
                    )
                    time.sleep(0.25)
                else:
                    self.log("Already pointing into clear sky away from obstacle — flying straight clear without extra pitch.")
                # CRITICAL: never engage 100% throttle while a star disk still occupies the windshield!
                _ensure_star_cleared_in_sc("bypass_pre_throttle", extra_pitch_s=2.2)
                st_start = self._assert_safe_supercruise("planet_bypass_pre_throttle")
                _, start_bp_alt, _ = _parse_planetary_altitude(st_start)
                peak_bp_alt = start_bp_alt if start_bp_alt is not None else 0.0
                ap.keys.send("SetSpeed100", hold=0.10)
                fly_t0 = time.monotonic()
                fly_end = fly_t0 + leg_s
                pitched_extra = False
                flipped_away = False
                oc_clear_since: float | None = None
                last_star_chk = 0.0
                try:
                    while time.monotonic() < fly_end:
                        stopped, why = self.should_stop()
                        if stopped:
                            raise LoopHalt(f"stopped_during_sc_planet_bypass: {why}", status="STOPPED")
                        _, fg = _find_game_window()
                        if not fg:
                            raise LoopHalt("game_foreground_lost_during_sc_planet_bypass", status="STOPPED")
                        st_bp = self._assert_safe_supercruise("planet_bypass_loop")
                        p_bp, alt_bp, _ = _parse_planetary_altitude(st_bp)
                        now_bp = time.monotonic()
                        # Active star collision / overheating guard during bypass flight
                        if (now_bp - last_star_chk) >= 0.45 or (int(st_bp.get("Flags", 0)) & FlagsOverHeating):
                            last_star_chk = now_bp
                            bgr_bp, _ = self._capture_bgr()
                            if (
                                shr.star_ahead_coverage(bgr_bp) >= 4.0
                                or ap.is_sun_dead_ahead(ap.scrReg)
                                or (int(st_bp.get("Flags", 0)) & FlagsOverHeating)
                            ):
                                _ensure_star_cleared_in_sc("bypass_mid_flight", extra_pitch_s=2.0)
                                ap.keys.send("SetSpeed100", hold=0.10)
                                continue
                        if p_bp and alt_bp is not None:
                            oc_clear_since = None
                            if start_bp_alt is None:
                                start_bp_alt = alt_bp
                            if alt_bp > peak_bp_alt:
                                peak_bp_alt = alt_bp
                            elif peak_bp_alt - alt_bp > 25_000.0:
                                if not flipped_away and alt_bp >= TARGET_PLANETARY_ESCAPE_SC_ALTITUDE_M:
                                    # Planet is above the ship's roof: pitching UP pointed INTO the planet.
                                    # Reverse nose ~125 deg downward away from the planet once while still high!
                                    self.log(
                                        f"Altitude descending toward planet above ship (alt={alt_bp / 1000.0:.0f} km) — "
                                        f"reversing pitch ~125 deg away from planet..."
                                    )
                                    ap.keys.send("SetSpeedZero", repeat=2)
                                    ap.speed_demand = None
                                    time.sleep(0.25)
                                    self._hold_key_guarded(
                                        ap,
                                        "PitchDownButton",
                                        min(5.0, max(2.8, 125.0 / sc_pitch_rate)),
                                        require_supercruise=True,
                                        guard_context="planet_bypass_flip_away",
                                    )
                                    time.sleep(0.25)
                                    st_flipped = self._assert_safe_supercruise("planet_bypass_post_flip")
                                    _, alt_fl, _ = _parse_planetary_altitude(st_flipped)
                                    start_bp_alt = alt_fl
                                    peak_bp_alt = alt_fl if alt_fl is not None else 0.0
                                    flipped_away = True
                                    ap.keys.send("SetSpeed100", hold=0.10)
                                    fly_t0 = time.monotonic()
                                    fly_end = max(fly_end, fly_t0 + 10.0)
                                    continue
                                raise LoopHalt(
                                    f"planet_bypass_descending_near_planet(alt={alt_bp:.0f}m,peak={peak_bp_alt:.0f}m)",
                                    status="BLOCKED",
                                )
                            # Only pitch up extra if altitude is NOT already climbing cleanly!
                            if (
                                not pitched_extra
                                and (now_bp - fly_t0) >= 4.0
                                and alt_bp < 400_000
                                and alt_bp <= (start_bp_alt + 15_000.0)
                            ):
                                self.log("Altitude not climbing in orbital cruise — pitching up +25 deg away from planet...")
                                self._hold_key_guarded(
                                    ap,
                                    "PitchUpButton",
                                    min(1.8, max(0.8, 25.0 / sc_pitch_rate)),
                                    require_supercruise=True,
                                    guard_context="planet_bypass_extra_pitch",
                                )
                                pitched_extra = True
                        elif reason.startswith("initial_orbital_cruise"):
                            # Exited orbital cruise completely: give 2.5s extra clearance then proceed directly to align
                            if oc_clear_since is None:
                                oc_clear_since = now_bp
                            elif now_bp - oc_clear_since >= 2.5:
                                self.log("Exited planetary orbital cruise during initial climb — proceeding to align.")
                                break
                        time.sleep(0.25)
                finally:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    ap.speed_demand = None
                time.sleep(1.5)
                self._assert_safe_supercruise("planet_bypass_pre_align")
                self.log(f"Re-centering on {destination.station} after planet bypass...")
                return self._align_compass_in_supercruise(ap, tolerance_deg=1.2, timeout_s=45.0)

            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None
            time.sleep(0.3)

            align_snap = self.snapshot()
            align_base_cursor = Cursor(
                file=align_snap.cursor["file"],
                offset=int(align_snap.cursor["offset"]),
                sequence=int(align_snap.cursor["sequence"]),
                anchor=align_snap.cursor.get("anchor"),
            )

            try:
                # Re-verify Supercruise & altitude BEFORE deciding orbital-cruise bypass vs direct alignment!
                st_pre_align = self._assert_safe_supercruise("pre_align")
                planet_bypass_count = 0
                if int(st_pre_align.get("Flags", 0)) & FlagsHasLatLong:
                    if not allow_occlusion_bypass:
                        raise LoopHalt("station_in_orbital_cruise_bypass_disabled", status="BLOCKED")
                    planet_bypass_count += 1
                    aligned_ok, tgt_occ = _fly_around_obscuring_planet(
                        f"initial_orbital_cruise(alt={st_pre_align.get('Altitude')})",
                        25.0 if just_escaped_planet else 20.0,
                        planet_bypass_count,
                        skip_initial_pitch=just_escaped_planet,
                    )
                else:
                    # Check center-screen 'Цель не в прямой видимости, переместитесь' BEFORE turning back into a star!
                    bgr_pre, _ = self._capture_bgr()
                    obs_pre, obs_pre_txt = shr.detect_sc_target_obscured_banner(bgr_pre, self._ocr_batch)
                    if obs_pre and allow_occlusion_bypass:
                        planet_bypass_count += 1
                        clear_ahead = (
                            shr.star_ahead_coverage(bgr_pre) < 3.0 and not ap.is_sun_dead_ahead(ap.scrReg)
                        )
                        aligned_ok, tgt_occ = _fly_around_obscuring_planet(
                            f"pre_align_banner({obs_pre_txt!r})",
                            18.0,
                            planet_bypass_count,
                            skip_initial_pitch=clear_ahead,
                        )
                    else:
                        self.log(f"Precision-aligning to {destination.station} (HUD target <= 1.2 deg) for Supercruise Assist...")
                        aligned_ok, tgt_occ = self._align_compass_in_supercruise(ap, tolerance_deg=1.2, timeout_s=55.0)

                if not aligned_ok:
                    raise LoopHalt(f"failed_to_align_station_in_supercruise: {destination.station}")

                # Clear ANY planet or star obstruction BEFORE checking Flags2SupercruiseAssistActive or touching Nav Panel!
                while True:
                    st_chk_obs = self._assert_safe_supercruise("pre_sca_obstruction_check")
                    bgr_chk, _ = self._capture_bgr()
                    in_oc_now, alt_obs, _ = _parse_planetary_altitude(st_chk_obs)
                    low_oc_now = in_oc_now and (alt_obs is None or alt_obs < TARGET_PLANETARY_ESCAPE_SC_ALTITUDE_M)
                    obs_banner, obs_txt = shr.detect_sc_target_obscured_banner(bgr_chk, self._ocr_batch)
                    center_star_cov = shr.star_ahead_coverage(bgr_chk, center_only=True)

                    if low_oc_now or tgt_occ or obs_banner:
                        if not allow_occlusion_bypass or planet_bypass_count >= 5:
                            raise LoopHalt(f"station_obscured_by_planet_before_sca(oc={low_oc_now},occ={tgt_occ})", status="BLOCKED")
                        planet_bypass_count += 1
                        why_obs = (
                            f"orbital_cruise(alt={st_chk_obs.get('Altitude')})" if low_oc_now
                            else (f"banner({obs_txt!r})" if obs_banner else "dashed_target")
                        )
                        aligned_ok, tgt_occ = _fly_around_obscuring_planet(
                            why_obs,
                            (18.0, 22.0, 26.0, 30.0, 34.0)[planet_bypass_count - 1],
                            planet_bypass_count,
                        )
                        if not aligned_ok:
                            raise LoopHalt(f"failed_to_realign_station_after_planet_bypass: {destination.station}")
                        continue

                    if center_star_cov >= 15.0 or ap.is_sun_dead_ahead(ap.scrReg):
                        if planet_bypass_count >= 5:
                            break
                        planet_bypass_count += 1
                        self.log(
                            f"Star blocking direct path to {destination.station} "
                            f"(center_star={center_star_cov:.1f}%) — flying around star ({planet_bypass_count}/5)..."
                        )
                        self._pitch_clear_of_star(ap, extra_pitch_s=1.5, fly_away_s=12.0)
                        aligned_ok, tgt_occ = self._align_compass_in_supercruise(ap, tolerance_deg=1.2, timeout_s=45.0)
                        if not aligned_ok:
                            raise LoopHalt(f"failed_to_realign_station_after_star_bypass: {destination.station}")
                        continue
                    break

                # 75% throttle puts ship in the blue zone so native SCA takes over and auto-drops at station
                self._assert_safe_supercruise("pre_sca_throttle")
                self.log(f"Clear line of sight to {destination.station} — engaging 75% throttle for native SCA approach")
                ap.keys.send("SetSpeed75", hold=0.10)

                # Verify via Status.json Flags2 that native Supercruise Assist locked on (ONLY while unobstructed!).
                def _wait_sca_flag(wait_s: float) -> bool:
                    dl = time.monotonic() + wait_s
                    while time.monotonic() < dl:
                        st_chk = self._assert_safe_supercruise("wait_sca_flag")
                        if int(st_chk.get("Flags2", 0)) & Flags2SupercruiseAssistActive:
                            return True
                        time.sleep(0.2)
                    return False

                sca_confirmed = _wait_sca_flag(3.5)
                if use_sca and not sca_confirmed:
                    self.log("SCA not locked yet — fine-centering HUD target reticle (<= 1.0 deg)...")
                    _, tgt_occ2 = self._align_compass_in_supercruise(ap, tolerance_deg=1.0, timeout_s=20.0)
                    self._assert_safe_supercruise("pre_sca_rethrottle")
                    ap.keys.send("SetSpeed75", hold=0.10)
                    sca_confirmed = _wait_sca_flag(3.5)
                    # Only toggle Nav Panel if target is NOT obscured (never toggle SCA off when simply obstructed!)
                    bgr_s, _ = self._capture_bgr()
                    obs_s, _ = shr.detect_sc_target_obscured_banner(bgr_s, self._ocr_batch)
                    if not sca_confirmed and not tgt_occ2 and not obs_s:
                        self._assert_safe_supercruise("pre_sca_nav_retry")
                        self.log("Still not active while centered & clear — enabling SCA in Nav Panel once...")
                        ap.keys.send("SetSpeedZero", repeat=2)
                        time.sleep(0.25)
                        self._select_station_in_nav_panel(ap, destination, engage_sca=True, force_open_for_sca=True)
                        self._align_compass_in_supercruise(ap, tolerance_deg=1.0, timeout_s=25.0)
                        self._assert_safe_supercruise("pre_sca_nav_retry_throttle")
                        ap.keys.send("SetSpeed75", hold=0.10)
                        sca_confirmed = _wait_sca_flag(3.5)
            except LoopHalt as exc:
                if exc.reason.startswith("not_in_supercruise:"):
                    early_rcpt = self._try_collect_station_exit_receipt(
                        ap, align_base_cursor, destination, wait_s=3.5
                    )
                    if early_rcpt is not None:
                        return early_rcpt
                raise

            if sca_confirmed:
                self.log(f"Native Supercruise Assist ACTIVE for {destination.station} (Flags2 confirmed)")

            base_cursor = Cursor(
                file=snap.cursor["file"],
                offset=int(snap.cursor["offset"]),
                sequence=int(snap.cursor["sequence"]),
                anchor=snap.cursor.get("anchor"),
            )
            drop_rec = None
            exit_rec = None
            final_cursor = base_cursor
            deadline = time.monotonic() + float(timeout_s)
            last_align_check = time.monotonic()
            last_disengage_check = time.monotonic()
            disengage_seen_at: float | None = None
            disengage_sent = False
            sc_lost_since: float | None = None
            sca_was_active = bool(sca_confirmed)
            occ_reticle_streak = 0

            try:
                while time.monotonic() < deadline:
                    stopped, why = self.should_stop()
                    if stopped:
                        raise LoopHalt(f"stopped_during_sc_approach: {why}", status="STOPPED")
                    _, fg = _find_game_window()
                    if not fg:
                        raise LoopHalt("game_foreground_lost_during_sc_approach", status="STOPPED")

                    cur_snap = read_live_game_snapshot(self.journal_dir, profiles_path=self.profiles_path, require_fresh_status=False)
                    if cur_snap.overheating or cur_snap.interdicted or cur_snap.docked:
                        raise LoopHalt("hazard_during_sc_station_approach", status="BLOCKED")

                    batch = read_events(self.journal_dir, final_cursor, max_records=200)
                    if not batch.capped and not batch.pending_line and batch.cursor.file == final_cursor.file:
                        for rec in batch.records:
                            ev = rec.data.get("event")
                            if ev == "SupercruiseDestinationDrop":
                                drop_rec = rec
                            elif ev == "SupercruiseExit":
                                exit_rec = rec
                        final_cursor = batch.cursor

                    st_now = _read_stable_json(self.journal_dir / "Status.json")
                    fl_now = int(st_now.get("Flags", 0))
                    in_sc_now = bool(fl_now & FlagsSupercruise)

                    if exit_rec is not None and not in_sc_now:
                        break

                    if not in_sc_now and exit_rec is None:
                        planetary_drop, _, _ = _parse_planetary_altitude(st_now)
                        if planetary_drop:
                            _, why_drop = check_supercruise_safety(st_now, context="sc_approach_unexpected_drop")
                            raise LoopHalt(why_drop, status="BLOCKED")
                        if sc_lost_since is None:
                            sc_lost_since = time.monotonic()
                        elif time.monotonic() - sc_lost_since >= 5.0:
                            raise LoopHalt("sc_lost_unexpectedly_during_approach", status="BLOCKED")
                        # Wait briefly (no motion commands) for station SupercruiseExit journal event to land
                        time.sleep(0.3)
                        continue
                    sc_lost_since = None

                    # Verify destination hasn't changed while still in SC
                    dest_now = st_now.get("Destination") or {}
                    if (
                        dest_now
                        and str(dest_now.get("Name", "")).casefold() != destination.station.casefold()
                    ):
                        raise LoopHalt(f"station_destination_changed_in_sc: {dest_now}")

                    now = time.monotonic()
                    # Fail closed on hazardous/undefined planetary altitude in Supercruise
                    sc_ok, sc_reason = check_supercruise_safety(st_now, context="sc_approach_loop")
                    if not sc_ok:
                        raise LoopHalt(sc_reason, status="BLOCKED")
                    in_orbital_cruise, alt_now, _ = _parse_planetary_altitude(st_now)
                    low_orbital_cruise = in_orbital_cruise and (
                        alt_now is None or alt_now < TARGET_PLANETARY_ESCAPE_SC_ALTITUDE_M
                    )
                    sca_active_now = bool(int(st_now.get("Flags2", 0)) & Flags2SupercruiseAssistActive)
                    sca_just_dropped = sca_was_active and not sca_active_now
                    if sca_active_now:
                        sca_was_active = True
                        occ_reticle_streak = 0
                    elif sca_just_dropped:
                        sca_was_active = False

                    obscured_reason = ""
                    if low_orbital_cruise:
                        obscured_reason = f"low_orbital_cruise(alt={alt_now})"
                    elif sca_just_dropped or (now - last_disengage_check >= 0.8):
                        last_disengage_check = now
                        bgr, _ = self._capture_bgr()
                        obs_sc, obs_txt = shr.detect_sc_target_obscured_banner(bgr, self._ocr_batch)
                        if obs_sc:
                            obscured_reason = f"banner({obs_txt!r})"
                        elif not sca_active_now:
                            # Fallback: if native SCA is inactive and YOLO sees the dashed occluded reticle
                            # across 2 consecutive checks, trigger planet bypass without waiting for banner OCR.
                            tgt_occ_chk = ap.get_target_offset(ap.scrReg, True, provider=self._rt_models, frame=bgr)
                            if tgt_occ_chk is not None and bool(tgt_occ_chk.get("occ", False)):
                                occ_reticle_streak += 1
                                if occ_reticle_streak >= 2:
                                    obscured_reason = "dashed_target_reticle"
                            elif tgt_occ_chk is not None:
                                occ_reticle_streak = 0
                        if not obscured_reason and not disengage_sent:
                            # Also check Russian/English Safe Disengage prompt on the same captured frame
                            dis_ok, dis_txt = shr.detect_sc_disengage_banner(bgr, self._ocr_batch)
                            if dis_ok:
                                if disengage_seen_at is None:
                                    disengage_seen_at = now
                                    self.log(f"Safe disengage prompt detected ({dis_txt!r}); giving SCA 2.5s to auto-drop...")
                                elif now - disengage_seen_at >= 2.5:
                                    self.log("Triggering manual safe disengage from Supercruise...")
                                    ap.keys.send("HyperSuperCombination", hold=0.10)
                                    disengage_sent = True
                            else:
                                disengage_seen_at = None

                    if obscured_reason:
                        if not allow_occlusion_bypass or planet_bypass_count >= 5:
                            raise LoopHalt(
                                f"station_obscured_by_planet_bypass_limit({obscured_reason})",
                                status="BLOCKED",
                            )
                        self._assert_safe_supercruise("approach_planet_bypass_start")
                        planet_bypass_count += 1
                        leg_s = (16.0, 20.0, 24.0, 28.0, 32.0)[planet_bypass_count - 1]
                        self.log(
                            f"Station {destination.station} obscured by planet ({obscured_reason}) — "
                            f"pitching away & flying around planet limb ({planet_bypass_count}/5, {leg_s:.0f}s)..."
                        )
                        ap.keys.send("SetSpeedZero", repeat=2)
                        time.sleep(0.35)
                        pitch_dur = min(3.8, max(1.8, 65.0 / sc_pitch_rate))
                        self._hold_key_guarded(
                            ap, "PitchUpButton", pitch_dur, require_supercruise=True, guard_context="approach_planet_bypass_pitch"
                        )
                        time.sleep(0.25)
                        st_bp_start = self._assert_safe_supercruise("approach_planet_bypass_pre_throttle")
                        _, start_abp_alt, _ = _parse_planetary_altitude(st_bp_start)
                        peak_abp_alt = start_abp_alt if start_abp_alt is not None else 0.0
                        ap.keys.send("SetSpeed75", hold=0.10)
                        fly_t0 = time.monotonic()
                        fly_end = fly_t0 + leg_s
                        pitched_extra = False
                        flipped_away = False
                        try:
                            while time.monotonic() < fly_end:
                                stopped, why = self.should_stop()
                                if stopped:
                                    raise LoopHalt(f"stopped_during_sc_planet_bypass: {why}", status="STOPPED")
                                _, fg = _find_game_window()
                                if not fg:
                                    raise LoopHalt("game_foreground_lost_during_sc_planet_bypass", status="STOPPED")
                                st_bp = self._assert_safe_supercruise("approach_planet_bypass_loop")
                                p_bp, alt_bp, _ = _parse_planetary_altitude(st_bp)
                                if p_bp and alt_bp is not None:
                                    if start_abp_alt is None:
                                        start_abp_alt = alt_bp
                                    if alt_bp > peak_abp_alt:
                                        peak_abp_alt = alt_bp
                                    elif peak_abp_alt - alt_bp > 25_000.0:
                                        if not flipped_away and alt_bp >= TARGET_PLANETARY_ESCAPE_SC_ALTITUDE_M:
                                            self.log(
                                                f"Altitude descending toward planet above ship (alt={alt_bp / 1000.0:.0f} km) — "
                                                f"reversing pitch ~125 deg away from planet..."
                                            )
                                            ap.keys.send("SetSpeedZero", repeat=2)
                                            ap.speed_demand = None
                                            time.sleep(0.25)
                                            self._hold_key_guarded(
                                                ap,
                                                "PitchDownButton",
                                                min(5.0, max(2.8, 125.0 / sc_pitch_rate)),
                                                require_supercruise=True,
                                                guard_context="approach_planet_bypass_flip_away",
                                            )
                                            time.sleep(0.25)
                                            st_fl = self._assert_safe_supercruise("approach_planet_bypass_post_flip")
                                            _, alt_fl, _ = _parse_planetary_altitude(st_fl)
                                            start_abp_alt = alt_fl
                                            peak_abp_alt = alt_fl if alt_fl is not None else 0.0
                                            flipped_away = True
                                            ap.keys.send("SetSpeed75", hold=0.10)
                                            fly_t0 = time.monotonic()
                                            fly_end = max(fly_end, fly_t0 + 10.0)
                                            continue
                                        raise LoopHalt(
                                            f"approach_planet_bypass_descending(alt={alt_bp:.0f}m,peak={peak_abp_alt:.0f}m)",
                                            status="BLOCKED",
                                        )
                                    if (
                                        not pitched_extra
                                        and (time.monotonic() - fly_t0) >= 4.0
                                        and alt_bp < 250_000
                                        and alt_bp <= (start_abp_alt + 15_000.0)
                                    ):
                                        self.log("Altitude not climbing during bypass — pitching up +25 deg away from planet...")
                                        self._hold_key_guarded(
                                            ap,
                                            "PitchUpButton",
                                            min(1.8, max(0.8, 25.0 / sc_pitch_rate)),
                                            require_supercruise=True,
                                            guard_context="approach_planet_bypass_extra_pitch",
                                        )
                                        pitched_extra = True
                                time.sleep(0.25)
                        finally:
                            ap.keys.send("SetSpeedZero", repeat=2)
                            ap.speed_demand = None
                        time.sleep(1.5)
                        self._assert_safe_supercruise("approach_planet_bypass_pre_align")
                        self.log(f"Re-centering on {destination.station} after planet bypass...")
                        aligned_bp, _ = self._align_compass_in_supercruise(ap, tolerance_deg=1.2, timeout_s=45.0)
                        if not aligned_bp:
                            raise LoopHalt(f"failed_to_realign_station_after_planet_bypass: {destination.station}")
                        self._assert_safe_supercruise("approach_planet_bypass_post_align")
                        ap.keys.send("SetSpeed75", hold=0.10)
                        last_align_check = time.monotonic()
                        last_disengage_check = time.monotonic()
                        occ_reticle_streak = 0
                        sca_was_active = False
                        continue

                    # Gentle periodic re-alignment ONLY when native SCA is not actively steering
                    if not sca_active_now and (now - last_align_check >= 3.5):
                        last_align_check = now
                        bgr, _ = self._capture_bgr()
                        tgt = ap.get_target_offset(ap.scrReg, True, provider=self._rt_models, frame=bgr)
                        nav = ap.get_nav_offset(ap.scrReg, provider=self._rt_models, frame=bgr)
                        if tgt is not None:
                            if bool(tgt.get("occ", False)):
                                # Dashed target reticle detected -> check immediately on next cycle
                                occ_reticle_streak += 1
                                last_disengage_check = 0.0
                                continue
                            pit = float(tgt.get("pit", 0.0))
                            yaw = float(tgt.get("yaw", 0.0))
                            if abs(pit) > 1.8 or abs(yaw) > 1.8:
                                self.log(f"Fine re-centering HUD target in SC (pit={pit:+.1f}, yaw={yaw:+.1f})")
                                self._align_compass_in_supercruise(ap, tolerance_deg=1.0, timeout_s=15.0)
                                self._assert_safe_supercruise("sc_approach_post_fine_align")
                                ap.keys.send("SetSpeed75", hold=0.10)
                        elif nav is not None:
                            z = float(nav.get("z", 0.0))
                            pit = float(nav.get("pit", 0.0))
                            yaw = float(nav.get("yaw", 0.0))
                            if z < 0.0 or abs(pit) > 5.0 or abs(yaw) > 5.0:
                                self.log(f"Re-centering station via compass in SC (z={z:.1f}, pit={pit:.1f}, yaw={yaw:.1f})")
                                self._align_compass_in_supercruise(ap, tolerance_deg=1.2, timeout_s=20.0)
                                self._assert_safe_supercruise("sc_approach_post_compass_align")
                                ap.keys.send("SetSpeed75", hold=0.10)

                    time.sleep(0.35)
                else:
                    raise LoopHalt(f"sc_station_approach_timeout_for_{destination.station}", status="UNCERTAIN_NEEDS_REVIEW")
            finally:
                try:
                    ap.keys.send("SetSpeedZero", repeat=2)
                    ap.speed_demand = None
                except Exception:
                    pass

            if drop_rec is None:
                drop_rec, final_cursor = self._wait_journal_event(snap.cursor, ("SupercruiseDestinationDrop",), timeout_s=6.0)
            if exit_rec is None:
                exit_rec, final_cursor = self._wait_journal_event(snap.cursor, ("SupercruiseExit",), timeout_s=6.0)
        else:
            # Non-SCA fallback: delegate guarded SC approach with proper scope & teardown
            ap._sc_approach_scope = True
            ap._sc_approach_guard = None
            ap.sc_assist_enabled = True
            try:
                ap._sc_guard_quiesce_monitor()
                ap._sc_disengage_active = False
                ap._sc_assist_guarded(ap.scrReg, do_docking=False)
            finally:
                ap.stop_sco_monitoring()
                ap._sc_approach_guard = None
                ap._sc_approach_scope = False
                ap.sc_assist_enabled = False
            drop_rec, _ = self._wait_journal_event(snap.cursor, ("SupercruiseDestinationDrop",), timeout_s=10.0)
            exit_rec, final_cursor = self._wait_journal_event(snap.cursor, ("SupercruiseExit",), timeout_s=10.0)

        if exit_rec.data.get("BodyType") != "Station":
            raise LoopHalt(f"sc_exit_not_a_station: {exit_rec.data.get('BodyType')}", status="UNCERTAIN_NEEDS_REVIEW")
        ap.keys.send("SetSpeedZero", repeat=2)
        ap.speed_demand = None
        return StationExitReceipt(
            drop_event_id=drop_rec.identity,
            exit_event_id=exit_rec.identity,
            system=str(exit_rec.data.get("StarSystem", "")),
            system_address=int(exit_rec.data.get("SystemAddress", 0)),
            station=str(exit_rec.data.get("Body", "")),
            market_id=int(drop_rec.data.get("MarketID", 0)),
            body_id=int(exit_rec.data.get("BodyID", 0)),
            cursor=_cursor_dict(final_cursor),
        )

    def read_normal_range(self, destination: StationEndpoint, *, require_settled_pair: bool) -> NormalRangeReading:
        snap = self.snapshot()
        # Warm up OCR model BEFORE starting the read deadline so cold-start (~6s) never starves retries!
        self._ensure_ocr()
        station = Station(destination.system, destination.station, destination.market_id)
        gate = RangeGate(station)
        seq = 0
        deadline = time.monotonic() + (20.0 if require_settled_pair else 6.0)
        last_dist, last_spd = math.nan, math.nan
        last_reason = "no_frames"
        last_ev = None
        attempts = 0
        while time.monotonic() < deadline or attempts < 3:
            attempts += 1
            bgr, at = self._capture_bgr()
            res = shr.inspect_cockpit_range(bgr, self._ocr_batch, snap.ship_type, destination.station, profiles_path=self.profiles_path)
            if res["verified"]:
                last_dist, last_spd = float(res["distance_km"]), float(res["speed_mps"])
                if not require_settled_pair:
                    return NormalRangeReading(last_dist, last_spd, True, False)
                seq += 1
                sample = RangeSample(station, at, seq, last_dist, last_spd, True, True)
                if gate.consume(sample, time.monotonic()):
                    return NormalRangeReading(last_dist, last_spd, True, True)
            else:
                last_reason = str(res.get("reason", ""))
                last_ev = res.get("evidence")
            time.sleep(0.15)
        self.log(f"[DIAG] read_normal_range unverified ({destination.station}): {last_reason} | ocr={last_ev}")
        return NormalRangeReading(last_dist, last_spd, False, False)

    def bounded_approach_step(self, destination: StationEndpoint, current_distance_km: float, target_km: float) -> NormalRangeReading:
        """Short bounded forward pulse -> 0% throttle -> settle speed <= 1 m/s -> re-read OCR distance."""
        ap = self._ensure_ap()
        gap_km = max(0.2, current_distance_km - target_km)
        # Conservative pulse: ~150 m/s average at 50% throttle -> cap at 5.5s per step
        pulse_s = min(5.5, max(1.5, (gap_km * 1000.0) / 220.0))
        ap.keys.send("SetSpeed50", hold=0.10)
        end = time.monotonic() + pulse_s
        try:
            while time.monotonic() < end:
                stopped, why = self.should_stop()
                if stopped:
                    raise LoopHalt(f"stopped_during_approach_step: {why}", status="STOPPED")
                _, fg = _find_game_window()
                if not fg:
                    raise LoopHalt("game_foreground_lost_during_approach_step", status="STOPPED")
                time.sleep(0.1)
        finally:
            ap.keys.send("SetSpeedZero", repeat=2)
            ap.speed_demand = None
        # Wait for ship to settle to <= 1 m/s and obtain a physically plausible normal-space reading
        # (guards against a single transient dropped-decimal OCR spike such as '746KM' for '7,46км').
        settle_deadline = time.monotonic() + 18.0
        last_reading: NormalRangeReading | None = None
        while time.monotonic() < settle_deadline:
            reading = self.read_normal_range(destination, require_settled_pair=False)
            if reading.verified and reading.speed_mps <= 1.0:
                last_reading = reading
                if 0.0 < reading.distance_km <= max(25.0, current_distance_km + 2.0):
                    return reading
                self.log(
                    f"[DIAG] Ignoring implausible normal-space distance spike "
                    f"({current_distance_km:.2f} -> {reading.distance_km:.2f} km); re-reading..."
                )
            time.sleep(0.4)
        if last_reading is not None:
            return last_reading
        raise LoopHalt("ship_failed_to_settle_after_approach_step")

    def request_docking_and_wait(self, destination: StationEndpoint, queue_timeout_s: int) -> DockReceipt:
        ap = self._ensure_ap()
        snap = self.snapshot()
        station = Station(destination.system, destination.station, destination.market_id)

        # Open Left Panel -> Contacts tab (tab 2) via deskewed PaddleOCR
        self._open_nav_panel_tab(ap, target_tab=2)
        for key, kw in (("UI_Down", {}), ("UI_Up", {"hold": 2.0}), ("UI_Right", {})):
            ap.keys.send(key, **kw)
            time.sleep(0.2)

        bgr, _ = self._capture_bgr()
        check = shr.inspect_contacts_request(bgr, self._ocr_batch, snap.ship_type, destination.station, profiles_path=self.profiles_path)
        if not check["verified"]:
            fb = shr.inspect_contacts_dock_fallback(bgr, self._ocr_batch, destination.station)
            if not fb["verified"]:
                self._close_nav_panel(ap)
                raise LoopHalt(f"contacts_dock_request_unverified: primary={check['reason']}; fallback={fb['reason']}")
            if not fb.get("action_focused"):
                ap.keys.send("UI_Right")
                time.sleep(0.25)
                bgr2, _ = self._capture_bgr()
                fb2 = shr.inspect_contacts_dock_fallback(bgr2, self._ocr_batch, destination.station)
                if not fb2["verified"] or not fb2.get("action_focused"):
                    self._close_nav_panel(ap)
                    raise LoopHalt(f"contacts_dock_button_not_focused: {fb2['reason']}")

        # SINGLE docking request
        ap.keys.send("UI_Select")
        time.sleep(0.25)
        self._close_nav_panel(ap)
        cursor = Cursor(
            file=snap.cursor["file"],
            offset=int(snap.cursor["offset"]),
            sequence=int(snap.cursor["sequence"]),
            anchor=snap.cursor.get("anchor"),
        )
        request_rec, grant_rec = wait_request_receipt(
            lambda c: read_events(self.journal_dir, c, max_records=500),
            cursor,
            station,
            time.monotonic,
            time.sleep,
            self.log,
            timeout=12.0,
            return_records=True,
        )
        pad = grant_rec.data["LandingPad"]
        # Passive bounded wait for native ADC to land
        dock_rec, new_cursor = self._wait_journal_event(snap.cursor, ("Docked",), timeout_s=float(queue_timeout_s))
        # Confirm Status.json FlagsDocked
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cur = self.snapshot()
            if cur.docked and cur.market_id == destination.market_id:
                return DockReceipt(
                    request_event_id=request_rec.identity,
                    grant_event_id=grant_rec.identity,
                    docked_event_id=dock_rec.identity,
                    landing_pad=pad,
                    station=str(dock_rec.data.get("StationName", destination.station)),
                    market_id=int(dock_rec.data.get("MarketID", destination.market_id)),
                    cursor=_cursor_dict(new_cursor),
                )
            time.sleep(0.3)
        raise LoopHalt("docked_status_flag_confirmation_timeout", status="UNCERTAIN_NEEDS_REVIEW")
