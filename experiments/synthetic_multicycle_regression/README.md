# Extended synthetic multicycle regression and Python harness profiling

Public dependency HEAD: 770c321521f7ac4d16dd8b1bb63e181f4ea2a6bf. No copied/reimplemented simulator, no game access/input, no live data, no production/source changes. Only the already published synthetic_multicycle_sim and its pure validators are used. Artificial system/resource/market/ship values remain the published invented fixtures. The test scripts use no actual account information.

## Regression matrix

Combined suite **78/78 tests passed in 58.275s** (5 new methods and 73 previous tests).

- 5 published fault kinds × each of 16 legs (8 cycles) × direct vs immediately-prior-boundary restart = **160 virtual runs**. Every restarted fault report equals the uninterrupted fault report exactly, including journal, virtual resources, stopped phase and one synthetic effect if applicable. Confirmed receipt counts distinguish post-trade wrong departure from an unverified trade receipt. No new effect on unexpected service event. All stop at the exact designated leg, preserve the complete synthetic prefix unchanged, have unique effect tokens and do not export an uncertain resume checkpoint. Both buy and sell legs covered.
- Several successive completed-boundary restarts 3→8→12→16 reproduce the uninterrupted result, including five faults at the last leg after the restart chain. Fault outside the resumed interval is refused rather than silently ignored.
- At legs 1/2, 7/8 and 15/16 (buy and sell) inject stale/disagreeing Market timestamp, stale Status timestamp and Cargo count disagreement; at buy legs also reduce local synthetic stock to 1 for an exact 2-unit request. The test wraps only the artificial evidence passed into the **original RouteTask.authorize_trade**. The pure market/account validators themselves are unmodified. 21 case placements × direct/restart = 42 runs; each is refused before a new claim/effect, after expected six-virtual-credit service debit. Displayed sell demand is deliberately not treated as a stock cap.
- Wrong actual synthetic selected target at legs 1/2/9/16 reaches original jump gate, blocks before new effect; stopped instance refuses another leg.
- Coherent alternative initial synthetic fuel=5 (exact boundary updated; not a replay checkpoint) hits original fuel_budget guard; coherent synthetic credits=390 hits exact amount unavailable after service reserve calculation. Both zero new claim/effect. No fake live authorization or continued execution.

The test methods deliberately run longer than the small regular multicycle regression. They are intended as an optional expanded offline suite, not a second game executor.

## Profiling (Python harness only)

Reproduce profile with 9 repeats in rotated/interleaved order for cycle counts 1..8, and a distinct cProfile run of 3×8 full cycles. Per-leg elapsed/CPU and full ranges are in profile-results.json. Values below are milliseconds for the whole Python harness including its initial/final serialization, **not real game timings**; virtual seconds are predetermined fixture inputs. Elapsed is median; process CPU is mean across repeated samples because Windows process accounting here was coarse (~15.625ms increments per call). Mean CPU is not directly comparable to median elapsed under varying host load.

| Cycles | Virtual seconds | Total elapsed median ms (range) | Total CPU mean ms | First/last leg elapsed median ms |
|---:|---:|---:|---:|---:|
|1|171|31.95 (8.97–33.68)|26.04|12.47 / 14.88|
|2|337|70.58 (19.91–76.55)|43.40|13.21 / 19.75|
|3|503|118.69 (32.90–127.97)|83.33|13.57 / 22.25|
|4|669|168.90 (49.07–182.14)|116.32|12.10 / 25.79|
|5|835|76.66 (69.17–253.65)|147.57|4.73 / 15.89|
|6|1001|95.69 (83.75–323.27)|187.50|4.39 / 10.42|
|7|1167|120.56 (108.94–390.05)|227.43|4.51 / 12.07|
|8|1333|287.00 (134.59–485.80)|289.93|4.66 / 41.07|

High observed runtime variation means the raw unpaired size/elapsed medians should not be read as a performance scaling law. The process CPU average grows with cycles; the cumulative journal is repeatedly reviewed/serialized. cProfile distinctly identifies the bottleneck in the 48 profiled legs: total 4934.15ms; synthetic departure review 2239.64ms cumulative (~45%); snapshot 1210.32ms cumulative (~25%), nested deepcopy and dataclasses.asdict most expensive. cProfile overhead is not normal elapsed; recursive cumulative values overlap and must not be added.

## Isolated optimization experiment (not a patch)

Benchmark an exact, temporary projection only for type(obj) is synthetic_multicycle_sim.Record in the simulator's local asdict binding, returning its four fields (including the existing data dictionary). Ordinary dataclasses continue to use original asdict. The existing JSON digest/wire step immediately serializes this synchronous synthetic primitive projection and detaches it; no change to hash formula, journal records, snapshot schema, byte canonicalization, pure gates, defensive departure-review copies or actual code. No cache across frames or observations, no threshold change. Because this is a temporary benchmark patch for the known single-threaded artificial pipeline, it is not a general-purpose dataclass projection or a proposal to remove copy checks from live or mutable concurrent code.

74 exact canonical JSON comparisons pass: success at each cycle count, six representative resumed-success boundaries, and five fault kinds at six buy/sell positions in direct and resumed candidate paths. A nested mutation of returned snapshot/report after serialization does not alter source journal (explicit alias isolation test). Every performance pair also asserts exact output equality. In 12 alternating paired runs per size:

| Cycles | Baseline elapsed median ms | Candidate elapsed median ms | Paired median reduction | CPU mean baseline → candidate ms |
|---:|---:|---:|---:|---:|
|2|69.03|63.36|8.66%|66.41 → 62.50|
|4|166.13|146.44|11.15%|158.85 → 144.53|
|8|447.95|385.09|13.90%|432.29 → 371.09|

The candidate is worthwhile if faster **offline** regression matters. It only avoids redundant recursive copies at the single-threaded JSON boundary, not the dominant defensive departure lineage checks. No change has been applied to the published simulator or working project. Future production-ish use would need an explicit immutability/concurrency contract, not this benchmark patch.

## Reproduce

Publish-safe experiment files only: test_synthetic_multicycle_regression.py, profile_synthetic_multicycle.py, benchmark_synthetic_record_serialization.py, README.md, optional synthetic-only profile-results.json and benchmark-results.json. Place them in their own independent experiment folder; point PYTHONPATH explicitly at the existing clean public checkout, and run from the experiment folder:

    python -B -m unittest -q test_synthetic_multicycle_regression test_synthetic_multicycle_sim test_synthetic_departure_handoff_review test_route_replay_continuation test_route_departure_contract test_route_task_orchestrator test_departure_task_runtime test_telemetry_replay
    python -B profile_synthetic_multicycle.py --repeats 9 --profile-repeats 3
    python -B benchmark_synthetic_record_serialization.py --repeats 12

Benchmark scripts report synthetic execution overhead only. No account data, real journal, inputs, current display or gameplay measurements.

## Adopted in the synthetic harness

The two synchronous snapshot/report JSON projections now use a dedicated explicit helper. The benchmark script compares that implementation to the previous recursive dataclass conversion at the two sites. The figures above are the original isolated measurements at 770c321; no production or gameplay performance is claimed. Defensive departure review copies remain unchanged.

Independent adopted-code run: 78/78 tests passed in 46.762 s; 74 exact comparisons. Six alternating pairs at eight cycles: 464.99 -> 395.07 ms, paired median 15.2%; at four cycles 177.54 -> 155.18 ms (11.0%); at two cycles 69.97 -> 65.65 ms (6.14%). Variable host timing; only synthetic Python-harness overhead.
