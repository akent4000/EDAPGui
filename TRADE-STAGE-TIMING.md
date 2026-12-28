# Optional trade stage timing

`TradeRuntime(..., timing=TradeStageTiming())` opts into diagnostic durations
only. Read `timing.snapshot()` for at most 512 fixed stage labels, monotonic
nanosecond durations, and returned/raised outcomes. These are not trade
verdicts. No files, game I/O, screenshots, order IDs, exception strings or
arbitrary event data are recorded.

The verifier timing is nested in preview timing: do not sum overlapping
durations. Poll duration is per attempt, not the inter-poll scheduling gap.
The existing transaction wall clock, exact foreground and freshness checks,
durable token claim, one-shot submission and observation retry remain
unchanged. A diagnostic clock/storage failure drops the sample.
The standalone runtime is not wired to live market execution; this cannot
establish a live timing gain or attribute historical operator gaps.

Run `python -B -m unittest -q test_trade_post_snapshot_transient test_trade_stage_timing`
from the checkout root. Tests use synthetic inputs and fake callbacks.
