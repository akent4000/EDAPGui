# Type-9 read-only service reviewer

This CLI never navigates, selects, dispatches, creates a transaction
checkpoint, or authorizes payment. Requires an explicit one-frame live
review of a currently selected full service, independently validated exact
dock/session/ship/profile/window/status and journal continuity. The final
age includes all OCR and context checks, maximum 1.5 s. A previously
recorded service receipt is not a new task. Unchanged docked Status.json
may be old, but must postdate the actual Docked event, remain exact and
agree with the active session.

Use a separately reviewed private JSON scope containing schema_version (1),
profile_id (64 lowercase hexadecimal characters), system, system_address,
station and market_id. Do not generate trust from a current unreviewed
profile. Local cached OCR models are required; no images or raw user data
are emitted. Example from the checkout root:

```powershell
python -B type9_service_review_cli.py --live --journal-dir '<local journals>' --graphics-dir '<local graphics>' --review-calibration '<private reviewed scope.json>' --action refuel
```

Permitted review actions: refuel, repair, restock. Diagnostic result always
has authorization=false and does not establish a service executor. No
automatic retries or age extensions. The actual current neutral frame was
refused and selected refuel passed; repair was refused for exceeding the
freshness budget. Timing and visual scope vary; a failed check is correct.

Tests: `python -B -m unittest -q test_type9_service_review_cli`. Includes
synthetic real resolver, journal mutation, clock, window, text, identity
and DPI/mock-CLI scenarios.

Explicit optional `--repair-line-ocr` (only with `--action repair`) uses a
recognizer-only adapter after independent selected-white repair geometry.
All label/hull/quote guards and final 1.5 s age remain, with no recognition
fallback. Other branches retain the original detector+recognizer. Both
cached models initialize before capture. Offline current repair median
about 1.21 s to 0.61 s for recognition and frame proof only; whole-context
live age remains a separate check.
