# Batch B GPU qualification

The sole measurement entrypoint remains `benchmarks/gpu_efficiency.py measure`,
using the existing cadence replay and retained-model warmup. Defaults and model
selection are unchanged. Source checks and fixture results do not qualify a
hardware run.

## Observed device profile

`benchmarks/_pipeline_qualification/device_probe.py` normalizes the captured
powermetrics shape without collecting anything:

| Field | Meaning supported by source | Conversion |
| --- | --- | --- |
| `gpu.gpu_energy` | Energy in mJ for an elapsed interval | Joules = mJ / 1000 |
| `elapsed_ns` | Interval duration in ns | Seconds = ns / 1e9 |
| `gpu.idle_ratio` | Idle fraction in [0, 1] | Active percent = (1 − idle) × 100 |
| `is_delta` | Must be the actual boolean `true` | Never difference interval energy as cumulative |
| `timestamp` | Producer UTC plist date | Endpoint meaning remains unresolved |

Average power in mW is `gpu_energy / (elapsed_ns / 1e9)`. The parser retains the
original energy and `elapsed_ns` as well as converted values. Missing optional
counters remain unavailable; genuine zero remains zero. Unknown units, malformed
required fields, nonfinite/range errors and non-delta samples refuse admission.

The primary [MacSlowCooker parser](https://github.com/hakaru/MacSlowCooker/blob/main/Shared/PowerMetricsParser.swift)
and its [numeric fixtures](https://github.com/hakaru/MacSlowCooker/blob/main/MacSlowCookerTests/PowerMetricsParserTests.swift)
support the mJ/elapsed conversion. The
[asitop parser](https://github.com/tlkh/asitop/blob/main/asitop/parsers.py)
independently supports the idle-ratio conversion. These sources do not prove
whether the producer date denotes the start or end of its interval. The local
powermetrics man page documents NUL framing; it does not establish these units.

## Current admission boundary

The bounded captured prefix has whole-second producer dates while interval
lengths include fractions of a second. For example, consecutive dates differ by
2 seconds while one actual interval is 2.014210125 seconds. This cannot establish
exact adjacent interval endpoints. Even perfectly matching differences would
not independently establish whether those dates label interval starts or ends.

`observed_interval_contiguity()` records interval-end alignment error and always
reports the currently unresolved endpoint qualification. It never constructs an
exact timeline by summing intervals or replacing producer dates with pipe-arrival
times.

`observed_device_schema()` emits the honest marker
`verification: observed_frame_source_units`, the captured sample digest, source
references, the adapter digest and unresolved timing. It does **not** emit an
owner-reviewed marker. Passing that profile through the existing measurement
entrypoint fails before any stream read, model or service activity with
`observed producer timestamp endpoint/resolution unavailable`.

The prior direct-schema API remains available through
`resources.NulPlistDeviceProbe`. Its existing explicit schema and clock guards
are preserved; it must not be used to relabel this observed stream as reviewed
or to bypass its timing refusal.

Root must supply independently evidenced producer endpoint/resolution semantics
before this stream can qualify a resource window. Historical asset verification,
shared-service activation, privilege, renewed quiet admission and actual paired
trials retain their separate gates. No collector, inference, status connection,
model change or hardware qualification is performed by these helpers or tests.
