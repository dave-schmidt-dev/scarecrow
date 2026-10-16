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

## Owned triggered collector and conservative bounds

The optional `gpu_monitor.sh --triggered --period 0.25 --count 7200` mode is
source preparation for an explicitly owner-launched privileged collection. It
never invokes sudo or connects to a service. It owns one powermetrics child,
using documented `-i 0 -a 0`, NUL plist output and sequential SIGINFO requests.
No collector was launched to validate this change.

Local `powermetrics(1)` documents disabled periodic sampling and an immediate
sample on SIGINFO. The primary [Apple vs. Oranges study, section 3.3](https://arxiv.org/html/2502.05317v2#S3.SS3)
empirically reports CPU/GPU delta energy between successive requests on older
macOS versions. This is a supported causal design basis, not a vendor guarantee
or current-host qualification. During later admitted use, each actual interval
must be consistent with its adjacent measured brackets; unexpected frames,
missing deltas, sequence gaps, queued output and inconsistent durations refuse.

The supervisor records monotonic time immediately before sending each signal
and after receiving its complete frame, rounding numeric bounds outward. The
sample endpoint is somewhere within that interval; frame receipt is never
substituted for the endpoint. Requests are serialized after each full response;
periodic output, initial-usage output and power averages are disabled. The first
sample initializes the sequence and its energy is discarded. Each later record
contains adjacent endpoint brackets, actual delta duration, system-wide energy,
occupancy, stream identity, sequence and producer-frame digest. Only that owned
child is signalled or terminated, and progress goes to stderr.

Schema `owned_siginfo_delta_bounds_v1` carries these records through the existing
measurement entrypoint; `trigger_schema()` supplies its exact source contract.
The workload's real monotonic start and completion are recorded separately.
A sample wholly proven inside that workload contributes to the lower cost bound.
Every positive-energy sample that could overlap it contributes its whole energy
to the upper bound. No proportional allocation of a boundary sample is assumed.
Adjacent records must describe one continuous sequence that encloses the entire
workload. Brackets wider than one second or cost uncertainty above ten percent
of the upper cost are refused. Broad bounds cannot produce an accepted gain.

Every repeated pair now requires candidate **upper** cost to be strictly below
95% of baseline **lower** cost, with the existing complete-work, coverage,
identity, loss and latency/freshness guards. At least three alternating pairs
remain mandatory. A point cost is never emitted for bounded observations;
missing counters and real zeros retain their distinct meanings. Existing direct
schema behavior remains available. The old whole-second captured stream has no
trigger brackets and remains unqualified. Current-host ordering and source
acceptance, actual workload completion, owner availability and GPU admission
remain separate future checks. No optimization or default changed.
