"""One bounded, consent-scoped keyboard pulse for Elite Dangerous.
Dry run by default. Windows standard SendInput, no elevation, hooks, focus
stealing, global shortcuts, background input, or game-file modifications.
A successful API call is not proof the game accepted the key.
"""
import argparse
import ctypes
import json
import math
import os
import time

# Standard scan codes. E0 prefix is an explicit SendInput flag.
KEYS = {
    "escape": (0x01, False),
    "backspace": (0x0E, False),
    "enter": (0x1C, False),
    "space": (0x39, False),
    "up": (0x48, True),
    "down": (0x50, True),
    "left": (0x4B, True),
    "right": (0x4D, True),
}
MIN_MS, MAX_MS = 50, 200
TITLE = "Elite - Dangerous (CLIENT)"
PROCESS = "elitedangerous64.exe"


class Refused(RuntimeError):
    pass


def plan(key, hold_ms):
    if key not in KEYS or type(hold_ms) is not int or not MIN_MS <= hold_ms <= MAX_MS:
        raise Refused("unsupported key or pulse length")
    code, extended = KEYS[key]
    return {"key": key, "scan_code": code, "extended": extended, "hold_ms": hold_ms}


def validate_idle(status, expected_focus, key, menu_observed):
    if not isinstance(status, dict):
        raise Refused("EDAPGui status unavailable")
    if (status.get("game_foreground") is not True or status.get("running") is not False
            or status.get("other_assists") is not False or status.get("mode") is not None):
        raise Refused("game must own foreground and all assists must be idle")
    if type(expected_focus) is not int or expected_focus < 0:
        raise Refused("explicit observed GuiFocus required")
    if type(status.get("gui_focus")) is not int or status["gui_focus"] != expected_focus:
        raise Refused("GuiFocus does not match the observed screen")
    if key != "escape" and menu_observed is not True:
        raise Refused("navigation keys require a freshly observed menu")
    return True


def pulse(key, hold_ms, *, context_ok, send, clock=time.monotonic, sleep=time.sleep):
    p = plan(key, hold_ms)
    if not context_ok():
        raise Refused("game foreground or identity changed")
    # Always attempt release after the first key-down call, even on exceptions.
    pressed = False
    interrupted = False
    release_ok = False
    try:
        pressed = True
        if send(p["scan_code"], p["extended"], False) != 1:
            raise Refused("Windows rejected key-down; no retry or fallback")
        deadline = clock() + hold_ms / 1000
        while clock() < deadline:
            if not context_ok():
                interrupted = True
                break
            sleep(min(.01, max(0, deadline - clock())))
    finally:
        if pressed:
            release_ok = send(p["scan_code"], p["extended"], True) == 1
        if not release_ok:
            raise Refused("key release not confirmed; stop and inspect input state")
    if interrupted or not context_ok():
        raise Refused("focus changed; key released, no additional input")
    return {**p, "input_submitted": True, "game_effect_verified": False}


def windows_send(scan, extended, release):
    # The existing project already defines correctly sized INPUT and unions.
    # This adds the extended flag and checks the standard Windows return value.
    from directinput import Input, Input_I, KeyBdInput
    extra = ctypes.c_ulong(0)
    flags = 0x0008 | (0x0001 if extended else 0) | (0x0002 if release else 0)
    data = Input_I()
    data.ki = KeyBdInput(0, scan, flags, 0, ctypes.pointer(extra))
    event = Input(1, data)
    return int(ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(event)))


def live_context():
    from game_hud_diagnostic import windows_reader, validate_window
    from edap_local_cli import ROOT, submit, wait_response
    response = wait_response(ROOT, submit(ROOT, "status", ttl=5), timeout=5)
    if response.get("ok") is not True:
        raise Refused("EDAPGui status request rejected")
    status = response.get("result")
    w = windows_reader()
    validate_window(w)
    import psutil
    # Match the exact observed game process and path for this local owner.
    expected = os.path.normcase(os.path.normpath(
        r"C:\Program Files (x86)\Steam\steamapps\common\Elite Dangerous\Products\elite-dangerous-odyssey-64\EliteDangerous64.exe"))
    actual = os.path.normcase(os.path.normpath(psutil.Process(w.pid).exe()))
    if actual != expected:
        raise Refused("unexpected game executable path")
    def context_ok():
        try:
            now = windows_reader()
            validate_window(now)
            return now.hwnd == w.hwnd and now.pid == w.pid
        except Exception:
            return False
    return status, context_ok


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("key", choices=tuple(KEYS))
    cli.add_argument("--hold-ms", type=int, default=100)
    cli.add_argument("--live", action="store_true", help="send exactly one observed menu key")
    cli.add_argument("--expect-focus", type=int)
    cli.add_argument("--menu-observed", action="store_true",
                     help="operator has just verified the visible game menu")
    args = cli.parse_args(argv)
    try:
        p = plan(args.key, args.hold_ms)
        if not args.live:
            result = {**p, "mode": "dry_run", "input_submitted": False}
        else:
            status, context_ok = live_context()
            validate_idle(status, args.expect_focus, args.key, args.menu_observed)
            result = pulse(args.key, args.hold_ms, context_ok=context_ok, send=windows_send)
        print(json.dumps({"ok": True, **result}))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
