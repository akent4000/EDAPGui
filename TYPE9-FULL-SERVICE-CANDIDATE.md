# Type-9 full service proof candidate

Isolated OCR/crop reviewer for the observed Russian 2560×1600 Type-9
quick-service layout, calibrated on one dock visit. Caller must independently
resolve a current ship/layout profile and provide the exact separately
reviewed local calibration identifier; the repository contains no real
operator profile. No default trusted profile, capture, game input or
automatic service executor is supplied.

A unique white selected tile, central visible dark icon, actual white tooltip
glyph structure, exact full-state label from fixed 2x enlargement, no
numeric price quote, and separate exact visible 100% hull for repair are
required. Nonwhite payable recognition delegates to the original verifier.
The proof is one-shot and tied to the exact frame and requested service.
All existing independent dock/session/foreground/status/journal/age gates
remain mandatory. Do not extrapolate one visit to a new layout or station.

On three privately retained reviewed game frames all full labels matched;
warm recognizer+proof times 0.813, 1.170 and 0.383 s. This does not include
capture/context overhead or prove the default 1.5 s age budget in live use.
No action is authorized by timing or the candidate alone. Additional
independent visits and payable/occlusion holdouts are needed.

Run `python -B -m unittest -q test_type9_full_proof_synthetic` from the
checkout root. Synthetic tests include three full-state no-ops through the
standalone ServiceRuntime without Select or debit; raw fixtures not shipped.
