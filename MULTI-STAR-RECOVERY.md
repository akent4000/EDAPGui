# Multi-star thermal recovery (offline candidate)

This game-only state machine models synthetic arrivals with two or three nearby stars. It requires independently verified safe direction relative to every obstacle, multiple fresh temperature observations and exact settled state. A dark patch in the HUD is not sufficient evidence for a safe route.

It returns review-only proposals, never game input or automatic resumption. A simulated sink review requires a rising verified heat trend, fresh exact same-ship loaded inventory, and a reserve. Confirmation requires independent exact evidence of a single decrement. Unavailable, stale, contradictory or changed evidence, manual/native takeover, damage, receipt timeout or journal discontinuity causes a stop; no blind retry.

Actual numeric temperature is not available in Status.json, and a real-time dedicated heat sink receipt has not been verified. HUD temperature and direction evidence first need separate calibrated observations. Synthetic thresholds are not validated live flight limits.

Run from repository root: python -B -m unittest -v test_double_star_candidate
