# EDAPGui development fork

This is an experimental fork of [SumZer0-git/EDAPGui](https://github.com/SumZer0-git/EDAPGui), based on eaff732. Upstream license and attribution are preserved (MIT).

## Development status

- Integrated: local CLI and GUI bridge; real-time HUD detection and bounded alignment; one-leg jump verification; stricter snapshot reading and release diagnostics.
- Experimental/offline: route and mixed-cargo planning, state-machine orchestration, station services, trade verification, bounded recovery and motion watchdog. These modules are not yet a complete unattended trading executor.
- This is not a production-ready release. Some local game-specific recognition profiles and fixtures must be independently calibrated; no profile is trusted by default. Game automation may violate game rules; check the current Frontier terms before live use.

## Offline validation

The public checkout intentionally omits private gameplay captures, journal records, operator-specific HUD calibration, credentials, local configuration and fixture-dependent tests. Source for recognition and diagnostics is included, but exact local replay benchmarks cannot be reproduced without separately collected and reviewed game-only fixtures. Example HUD profile configuration is empty and grants no input authority. The Type-6 example ship identity is a placeholder rather than the original operator's ship identity.

Use Python 3.12 on Windows with the upstream requirements and ONNX Runtime installed. The development environment used ONNX Runtime 1.32.0, NumPy 2.2.6, OpenCV 4.13.0.92, MSS 10.2.0 and Pillow 12.2.0. The dependency list has not been independently minimized.

From the repository root:
```powershell
python -B run_offline_tests.py
```

The runner uses fake inputs / synthetic data rather than launching the game. A skipped recorded-frame test is intentional.

## Next steps

1. Confirm cancellation releases and zero-throttle cleanup, without issuing input to another application.
2. Handle transient snapshot write races without acting on stale or conflicting state.
3. Unite verified vehicle-game stages into a local state-machine executor; reconcile receipts before moving or trading.
4. Benchmark HUD and market OCR on exact reviewed frames; assess native code only if profiling demonstrates a bottleneck.

Changes will be published incrementally after offline tests and separate live verification where applicable. No account data or personal recordings should be committed.
