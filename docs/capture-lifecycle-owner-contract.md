# Capture lifecycle owner and lease contract

## Status and scope

Current enforcement uses `RuntimeCoordinator` and the native
`HeadlessCaptureExecutor` (`scarecrow/native_runtime/core.py`,
`scarecrow/capture_executor/base.py`, `scarecrow/capture_executor/teardown.py`).
The default maintenance CLI creates no capture. Native terminal outcomes retain
failed source/batch graphs and markers, and source closure precedes routing
retirement. `tests/test_native_terminal_retention.py`,
`tests/test_native_system_terminal_retention.py`, and
`tests/test_native_inv3_responsiveness.py` qualify synthetic software boundaries.
They do not qualify physical capture, models, installation, or owner acceptance.

### Historical migration specification

The status, source inventory, and Required dispositions below record the original
migration baseline. References to removed TUI modules are historical citations,
not current callers or current enforcement claims.

This is a **migration contract**. Phase 5 now routes terminal capture close
through the shared coordinator/executor and gives downstream work a finalized
artifact boundary; later phases still migrate every capture mutation behind
that authority.
The source citations below inventory behavior present today; every statement
labelled **Required** specifies work for a later implementation batch. Passing
the static contract tests proves only that this document remains complete. It
does not prove hardware behavior, installation, deployment, or owner acceptance.

The required singular lifecycle owner is `RuntimeCoordinator`. It alone admits
capture lifecycle operations, allocates their operation IDs and generations,
issues and retires leases, and publishes their terminal outcome. The concrete
`ScarecrowHeadlessCaptureOwner` remains the resource executor behind that owner;
it must not become a second command or generation owner. This extends the
existing separation between `RuntimeCoordinator._dispatch_validated` and
`ScarecrowHeadlessCaptureOwner` (`scarecrow/native_runtime.py::RuntimeCoordinator._dispatch_validated`,
`scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner`).

## Construction seam

`scarecrow.capture_factories.CaptureFactories` is the typed construction bundle
for sessions, raw recorders, aggregate-fed system writers, AEC instances, the
single mic+tap aggregate, batches, and device adapters. It does not own any
resource or lifecycle state and it does not move construction to another
thread. The TUI and headless owner both consume the bundle; legacy individual
factory keyword arguments remain compatibility overlays while callers migrate.

The bundle is the hardware-free test boundary: a test supplies sentinels for
every constructor and can fail immediately if a default concrete constructor
is reached. Production defaults are lazy and resolve to the same concrete
classes and aggregate helpers used before this seam was introduced.

## Historical owner inventory and required disposition

Every current-state claim in this table names its repository source and symbol.

| Operation | Current behavior (inventory, not an enforcement claim) | Required future disposition |
|---|---|---|
| Raw-device restart | The TUI watchdog sets `_rotation_pending`, calls `AudioRecorder.restart_stream` off the Textual loop, and carries the prepared result through `DeviceRebuildTransaction` (`scarecrow/app.py::ScarecrowApp._check_device_loss`; `scarecrow/capture_devices.py::DeviceRebuildTransaction`). | Admit `raw-device-restart` through the owner with an operation-ID-bound exclusive rebuild lease; commit only after the restarted recorder proves ready. |
| Discard-quit | The TUI confirmation path dispatches blocking cleanup and later renames/exits (`scarecrow/app.py::ScarecrowApp.action_discard_quit`; `scarecrow/app.py::ScarecrowApp._execute_discard_quit`). The shared executor performs terminal close and discard under coordinator admission (`scarecrow/capture_executor.py::HeadlessCaptureExecutor.discard`). | Admit `discard-quit` as terminal and exclusive; it supersedes rebuild leases, waits only to their deadlines, quarantines unresolved resources, and performs rename only after capture writers are closed. |
| Cleanup-after-exit | The coordinator admits terminal close and the executor joins repeated stop/discard/shutdown calls (`scarecrow/native_runtime.py::RuntimeCoordinator.dispatch_operation`; `scarecrow/capture_executor.py::CaptureExecutor._run_terminal`). The TUI keeps its fixed step list in `scarecrow/app.py::ScarecrowApp.cleanup_after_exit`; downstream work consumes the native finalized capture boundary and releases `.active` after completion. | Keep one terminal operation and preserve the required shutdown ordering below. |
| Rotation | Both surfaces use the shared prepare/commit/rollback transaction (`scarecrow/capture_rotation.py::RotationTransaction`). The TUI admits the transaction through `RuntimeCoordinator`; the headless executor admits it on the poll thread and waits only there (`scarecrow/app.py::ScarecrowApp._finalize_rotation`; `scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner._rotate_segment`). | Keep the boundary write and recorder-slot swap as one commit guarded by the operation lease; stale or failed preparation must tear down every uncommitted replacement. |
| AEC replacement | Both adapters use the shared handle-transfer effect and replacement transaction (`scarecrow/capture_aec.py::prepare_aec_replacement`; `scarecrow/app.py::ScarecrowApp._recover_aec_tier2`; `scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner._aec_tier2_replace`). | Admit `aec-replacement` through the owner, keep raw mic as the declared fallback during prepare, and never create another Process Tap or aggregate as fallback. |
| Device switch | Both adapters retain their surface-specific preparation but use the shared prepared-resource transaction (`scarecrow/capture_devices.py::DeviceRebuildTransaction`; `scarecrow/app.py::ScarecrowApp._switch_input_device`; `scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner.switch_input`). | Admit `device-switch` through the owner; commit the new device identity, segment, and capture slots atomically. |
| Topology refresh | The TUI compares a self-excluded topology snapshot, stops old streams, refreshes PortAudio, and carries rebuilt resources through `DeviceRebuildTransaction` (`scarecrow/app.py::ScarecrowApp._sync_audio_devices_if_stale`; `scarecrow/capture_devices.py::DeviceRebuildTransaction`; `scarecrow/audio_plane.py::AudioPlane.snapshot_device_topology`). | Admit `topology-refresh` through the owner; coalesce equivalent observations and bind the observed topology identity to the operation lease. |
| Native runtime owner | `RuntimeCoordinator` gates commands and holds a process-local `WriterLease`; both bridge and TUI supply a `CaptureExecutor` graph (`scarecrow/native_runtime.py::WriterLease`; `scarecrow/native_bridge.py::NativeBridgeServer.__init__`; `scarecrow/app.py::ScarecrowApp.__init__`). | `RuntimeCoordinator` is the sole lifecycle admission, generation, and lease owner for both surfaces. Capture executors perform only owner-admitted resource work. |

## Required authority model

### One generation source

**Required.** The owner maintains one monotonic, process-local capture generation.
Every admitted operation receives exactly one `(operation_id, generation)` pair;
only the owner may advance it. All preparation, callbacks, progress, commit,
rollback, and visible outcomes carry that pair. A completion is current only
when both values match the active lease, not merely when an integer generation
matches.

Current code has a reusable guard (`scarecrow/native_runtime.py::RebuildGenerationGuard`),
but the TUI exposes `_rebuild_generation` as a read/write compatibility property
and its setter calls `RebuildGenerationGuard.set` (`scarecrow/app.py::ScarecrowApp._rebuild_generation`;
`scarecrow/native_runtime.py::RebuildGenerationGuard.set`). The headless executor
also owns a separate guard (`scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner.__init__`).
These are current migration facts, not proof of one-source enforcement.

**Prohibition.** A compatibility property, setter, callback adapter, or external
capture registration must not retain independent mutation. In particular, the
future implementation must remove the `_rebuild_generation` setter and must not
replace it with any setter that forwards arbitrary generation values. A
read-only diagnostic view may expose the owner's current generation.

### Operation-ID-bound leases

**Required.** A lease contains `operation_id`, `generation`, operation kind,
admission time, deadline, state (`preparing`, `committing`, `rolling-back`, or
`quarantined`), and the exact resources it owns. Lease acquisition and release
are owner-only. Resource executors receive a lease token and may report against
it; they cannot transfer, renew, or release authority. The current `WriterLease`
is owner-name-bound rather than operation-ID-bound (`scarecrow/native_runtime.py::WriterLease.acquire`;
`scarecrow/native_runtime.py::WriterLease.release`), so it is a compatibility
boundary, not the required lease implementation.

Only one exclusive capture mutation lease may be current. Read-only topology
observations can be coalesced, but the rebuild they trigger requires the same
exclusive lease as every other operation. Admission rejects or joins conflicting
work before a resource is stopped or created.

## Required transaction semantics

### Linearization points

**Required.** Admission linearizes when the owner atomically records the lease
and advances the single generation. Cancellation or shutdown intent linearizes
when the owner marks that lease superseded. Each operation then has this single
success linearization point:

| Operation | Commit linearization point |
|---|---|
| `raw-device-restart` | The owner installs the ready restarted recorder and records its liveness rearm under the owner lock. |
| `rotation` | The owner writes the segment boundary and swaps segment plus recorder slots in one critical section. |
| `aec-replacement` | The owner installs the ready AEC instance and retargets the existing far-sink relationship without creating a second tap. |
| `device-switch` | The owner swaps mic/AEC slots, selected device identity, and segment in one critical section. |
| `topology-refresh` | The owner swaps all rebuilt slots and stores the exact post-refresh topology baseline in one critical section. |
| `discard-quit` | After durable capture close, the session rename succeeds and the owner records discarded terminal state. |
| `cleanup-after-exit` | Capture sources are durably closed and the owner publishes the closed-capture state; post-processing ownership continues separately until `.active` release. |

No callback, UI flag, segment counter, device identity, topology baseline, or
terminal event may be published before its operation's commit point.

### Commit and rollback

**Required.** Prepare creates replacement resources without mutating live slots.
Commit first revalidates `(operation_id, generation)`, session identity, and
shutdown state under the owner lock. It then atomically installs all operation
state and retires superseded resources. The lease reaches a terminal outcome
exactly once.

On build failure, stale completion, cancellation, partial commit exception, or
deadline, rollback stops every prepared-but-uncommitted resource and preserves
the last good live graph where possible. If old resources were already stopped,
rollback must enter a named degraded state rather than claim restoration.
Discard and cleanup never roll back to recording after terminal intent; they
continue fail-safe teardown and preserve the `.active` marker until directory
movement and downstream ownership are safe. Current cleanup logs and continues
after individual step failures (`scarecrow/app.py::ScarecrowApp.cleanup_after_exit`),
while current stale rebuild cleanup uses `_discard_resources`
(`scarecrow/app.py::ScarecrowApp._discard_resources`); neither alone is the
required atomic transaction.

### In-flight deadline and quarantine

**Required.** Every lease has a finite, operation-specific deadline. The owner
must surface progress while waiting and must never perform an unbounded join,
future result, event wait, or hardware call on the Textual loop. At deadline the
owner marks the lease expired, advances the generation, blocks its commit, and
moves any resource whose stopped/closed state cannot be proven into quarantine.
Quarantined resources are never reused, installed, or treated as closed. A
bounded reaper may retry teardown away from the UI loop; process exit remains
fail-closed if durable writer closure cannot be proven. Existing bounded waits
include rotation polling and executor/transcriber shutdown
(`scarecrow/app.py::ScarecrowApp._poll_rotation_flush`;
`scarecrow/native_runtime.py::RuntimeCoordinator.dispatch_operation`).
Terminal close is serialized by the coordinator and executor; unresolved
lifecycle leases still use the existing bounded quarantine path.

## Required shutdown and re-entrancy

### Shutdown ordering

**Required.** Shutdown intent first stops admission and advances the generation;
then it cancels or expires rebuild leases, waits to their deadlines, and
quarantines unresolved resources. It next pauses timers, prevents new batch
results, stops AEC then system writer then raw recorder, proves writer flush and
durable close, drains only results already admitted, shuts down the batch
executor and transcriber, writes metrics/end metadata, finalizes the session,
clears capture slots and the writer lease, and only then publishes capture
closed. Compression, diarization, summary, and final `.active` release occur
after capture closure. Terminal cleanup ordering and the `.active` marker
release are owned by the native coordinator and executor
(`scarecrow/native_runtime.py::RuntimeCoordinator.dispatch_operation`;
`scarecrow/capture_executor.py::CaptureExecutor._run_terminal`).

`discard-quit` follows the same hardware closure prefix but skips transcript
flush, metrics, and end-header; it may rename only after closure. If rename
fails, the session remains protected and the failure is visible. This preserves
the current intent documented by `scarecrow/app.py::ScarecrowApp._execute_discard_quit`
without claiming it already has lease enforcement.

### Re-entrancy and idempotency

**Required.** Repeating the same request with the same operation ID joins the
existing operation and returns its recorded outcome. Reusing an operation ID
with different parameters is rejected visibly. A second cleanup, discard, or
shutdown request joins the terminal operation; it cannot stop or rename twice.
A rebuild request while another exclusive lease is active is rejected as busy,
or an equivalent topology observation is coalesced without a new generation.
Callbacks for stale, unknown, expired, or quarantined leases may only clean up
their own prepared resources and publish a stale outcome; they cannot mutate
live state. The coordinator's terminal handle table and executor terminal join
guard (`scarecrow/native_runtime.py::RuntimeCoordinator.dispatch_operation`;
`scarecrow/capture_executor.py::CaptureExecutor._run_terminal`) enforce this
for terminal operations; non-terminal capture work uses the same lifecycle
admission and owner-issued token.

## Compatibility boundaries

Capture executors expose one resource graph and accept only owner-issued
operation tokens. They do not admit lifecycle operations, allocate generations,
own leases, or translate stale completion into success. Native bridge clients
continue to send commands to `RuntimeCoordinator.dispatch`
(`scarecrow/native_runtime.py::RuntimeCoordinator.dispatch`); they never call
capture executors directly.

Compatibility covers command and event shape, not competing mutation paths.
No compatibility setter may retain independent mutation, and no legacy UI flag
such as `_rotation_pending` may serve as lifecycle authority after migration.

## Visible failure

**Required.** Admission rejection, prepare failure, stale completion, rollback,
deadline, quarantine, incomplete durable close, and degraded fallback each emit
a bounded user-visible status or error carrying operation kind and operation ID.
Logs may add detail but are never the only signal. Waiting longer than a
perceptible interval emits progress through the active surface. A failed
operation must not publish a success event, advance a segment/device/topology
projection, or silently clear an error. Current surfaces include
`ScarecrowHeadlessCaptureOwner._runtime_status` and the TUI callbacks wired by
`AudioPlane.stop_replaced_sys_capture_off_loop`
(`scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner._runtime_status`;
`scarecrow/audio_plane.py::AudioPlane.stop_replaced_sys_capture_off_loop`).

## Invariant mapping

These are required future enforcement obligations; the cited `INVARIANTS.md`
entries remain authoritative definitions.

| Invariant | Lifecycle obligation |
|---|---|
| INV-1 | Commit, rotation, discard, and shutdown must prove writer flush and durable close before reading, renaming for downstream work, or publishing closed (`INVARIANTS.md::INV-1`). |
| INV-2 | Each prepared or live writer remains owned and closed by its writer thread; lease rollback requests closure and never closes its `SoundFile` from the owner thread (`INVARIANTS.md::INV-2`). |
| INV-3 | All hardware teardown and bounded waiting occurs off the Textual event loop with visible progress (`INVARIANTS.md::INV-3`). |
| INV-4 | Prepare failure and rollback release every resource opened by that operation without destroying an already-good output or live graph (`INVARIANTS.md::INV-4`). |
| INV-5 | Cleanup/discard preserve the live `.active` marker through capture closure and any protected processing or decision phase; unreadable ownership fails safe (`INVARIANTS.md::INV-5`). |
| INV-6 | Dead streams, dropped frames, write/close failures, stale completions, deadlines, rollback, and quarantine are visible rather than log-only (`INVARIANTS.md::INV-6`). |
| INV-9 | Replacement, switch, topology refresh, rollback, and degraded fallback retain exactly one Process Tap and derive the system archive only from the aggregate far channel (`INVARIANTS.md::INV-9`). |
