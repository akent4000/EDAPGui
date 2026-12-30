# Bounded manual keyboard tool for EDAPGui

This tool is only for the existing Elite Dangerous menu workflow. It uses standard Windows scan-code SendInput, with no attempt to escalate privileges, interact with protected windows, inject drivers, defeat game protections, or override the EDAP flight gate. It cannot send arbitrary commands, text, OS shortcuts or flight macros.

From the EDAPGui checkout:
`venv\Scripts\python.exe -B manual_keyboard_tool.py escape`
prints a dry-run plan and sends nothing. For a live one-shot menu key, first independently inspect the current Elite game window, ensure its EDAP assists are idle, and verify GuiFocus. Then, only as part of a user-authorized operation, run:
`venv\Scripts\python.exe -B manual_keyboard_tool.py escape --live --expect-focus 0`
For arrows/Enter/Space/Backspace, additionally require a freshly observed menu via `--menu-observed`. It never activates the game or steals focus. It accepts pulse lengths 50–200 ms, defaults to 100 ms, releases on failure or focus loss, and does not retry if Windows rejects input. A successful OS receipt does not prove that the game acted; inspect the actual UI after each press. Use `python -B -m unittest test_manual_keyboard_tool` for offline regression tests.
