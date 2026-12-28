# GUI lifecycle (offline design candidate)

## Current code evidence, not diagnosis of exact hung thread

- EDAPGui.py:591 close_window calls stop_fsd and stop_sc even if already idle. Both perform notifications; Voice.py:45 uses blocking Queue.put with capacity 5, so a busy/stalled voice service can hang the GUI. Idle close should not enqueue spoken status.
- ED_AP.py:3444 quit releases keys, sets voice quit, posts overlay close, and **only then** sets terminate. EDAPGui.py destroys Tk 100 ms later without confirming worker exits. Engine calls UI callback synchronously from worker; destroying Tk first can strand/interrupt it.
- Overlay.py:75 starts non-daemon native message pump, then publishes HWND later. overlay_quit:280 posts WM_CLOSE only if HWND is already present; if close happens during startup, PumpMessages may be entered without a close message. WM_DESTROY:493 posts WM_QUIT.
- ED_AP.py:3693 idle sleep(1) introduces up to 1s ordinary request latency. Multiple periodic housekeeping and debug checks occur every cycle; removing fallback polling would change behavior.
- All seven set_*assist methods use ctypes asynchronous interruption on stop. Do not remove/replace that cancellation mechanism as part of this candidate. Some callbacks (notably fsd_stop and sc_start) have action semantics and must not be blindly made asynchronous.
- EDMesgServer can invoke external callbacks or direct game operations; hotkeys and Tk controls are additional ingress. A mere GUI "Idle" string is insufficient to authorize close. Source inspection cannot establish which route caused the observed live hang.

## Staging recommendation (no code changed outside this folder)

**Phase 1: independent worker wake.** The IdleWake primitive is not used by live code. In future review, create it before starting ED_AP engine, invoke before_cycle at the loop top before reading persistent request flags, replace only the final sleep(1) with wait(1), keep EDAP_Interrupt catch. Notify after successful publication in each setter, and shutdown exit request. Preserve existing start/stop flag checks, foreground checks, asynchronous interrupt behavior, debug and housekeeping fallback. Never replace unrelated sleeps (many are game delays). Wake is advisory, never authorization. Captured request state remains persistent; never clear at the end of loop or before wait.

**Phase 2: native overlay race.** OverlayCloseLatch: publish HWND on native thread just after successful CreateWindowEx. If publish returns False, native owner destroys its own HWND and returns without pumping. If close occurs after publish, request returns HWND and existing asynchronous WM_CLOSE route remains. WM_DESTROY calls destroyed, existing PostQuitMessage retained. Cleanup thread should be signaled separately; do not make overlay daemon to hide a hang. Use mocked native function tests and actual Win32 owner lifecycle test that opens only a standalone synthetic overlay, not game/helper, before deployment.

**Phase 3: idle-only close coordinator.** APGui's close should not invoke stop_fsd/stop_sc on known idle, because these are speech and control callbacks, not shutdown primitives. IdleClose performs orderly engine exit -> cleanup signal -> wait for resources -> destroy Tk. Tk owner schedules short liveness checks using its own after callback; no blocking joins; timeout retains window and avoids killing processes. Duplicate close only rechecks after timeout. Keep GUI owner alive to service outstanding worker callback calls. On active/uncertain state, leave current manual stop accessible and defer close; do not claim idle or stop active operations based on stale UI.

**Required before Phase 3 integration:** independently verify no active flags, calibration, CLI mode, SCO/honk auxiliary activity, run lease or pending task; explicitly account for externally initiated EDMesg operations and current manual controls. The prepare_idle adapter must atomically seal new actions (not merely new CLI starts) before reporting success. This includes callback start/partial handoff, direct Tk start/calibration/throttle controls, hotkeys, CLI dispatcher start/prepare, external EDMesg actions. Keep stop/manual controls separate. Avoid disabling stop shortcuts while active; seal new work only for proven idle. Cancel/restrict the CLI after timer during shutdown without consuming or auto-retrying unknown mailbox actions, and do not remove other applications' keyboard hooks. Once actual engine and auxiliary workers have finished, release keys and initiate voice/overlay cleanup without posting audible messages; check non-daemon workers before Tk destroy. This is intentionally a candidate, not executable integration. Actual adapter definitions and active manual-stop behavior require independent verification; don't substitute a loose "Idle" check.

**Deferred:** cross-thread Tk callback migration. Keep control callbacks synchronous in normal mode. Later separate visual-only notifications from action handlers and move only proven non-control UI updates through a bounded owner queue. Avoid a worker waiting for Tk while Tk waits for worker. A blanket root.after(0, ...) wrapper from worker still invokes Tk across threads and can change action order, so not proposed.

## Tests

14 mocked tests passed in 0.012s. Covered staged cleanup, full voice queue untouched by idle close, active close defers without sealing controls, duplicate close, timeouts/late acknowledgement, cleanup failure, owner-thread enforcement, event wake before wait, fallback, exit wake, wake latency below 500ms with 1s configured fallback, startup-close races (50 iterations). Real current helper untouched; no Tk or Win32/game imports in candidate.

From the checkout root:

    python -B -m unittest -v test_gui_lifecycle

Actual source integration, live shutdown verification and latency benchmark are pending. No claim that current observed hang is fixed.
