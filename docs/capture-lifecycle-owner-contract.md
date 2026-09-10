# Capture lifecycle owner and lease contract

## Status and scope

This is a **future-state contract**, not a description of runtime enforcement.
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

## Current owner inventory and required disposition

Every current-state claim in this table names its repository source and symbol.

| Operation | Current behavior (inventory, not an enforcement claim) | Required future disposition |
|---|---|---|
| Raw-device restart | The TUI watchdog sets `_rotation_pending`, calls `AudioRecorder.restart_stream` off the Textual loop, then clears the flag in callbacks (`scarecrow/app.py::ScarecrowApp._check_device_loss`; `scarecrow/recorder.py::AudioRecorder.restart_stream`). | Admit `raw-device-restart` through the owner with an operation-ID-bound exclusive rebuild lease; commit only after the restarted recorder proves ready. |
| Discard-quit | The TUI confirmation path dispatches blocking cleanup and later renames/exits (`scarecrow/app.py::ScarecrowApp.action_discard_quit`; `scarecrow/app.py::ScarecrowApp._execute_discard_quit`). The headless executor serializes discard against capture work with `_capture_operation_lock` (`scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner.discard`; `scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner._discard_locked`). | Admit `discard-quit` as terminal and exclusive; it supersedes rebuild leases, waits only to their deadlines, quarantines unresolved resources, and performs rename only after capture writers are closed. |
| Cleanup-after-exit | The TUI holds `_shutdown_lock` and runs a fixed step list with per-step exception logging (`scarecrow/app.py::ScarecrowApp.cleanup_after_exit`; `scarecrow/shutdown.py::CLEANUP_STEP_NAMES`). Post-exit processing separately retains and finally releases the active marker (`scarecrow/app.py::ScarecrowApp.post_exit_cleanup`). | Admit `cleanup-after-exit` once, make repeated callers join the same operation, and preserve the required shutdown ordering below. |
| Rotation | The TUI drains, polls, builds off-loop, validates its generation, then swaps recorder slots (`scarecrow/app.py::ScarecrowApp._rotate_segment`; `scarecrow/app.py::ScarecrowApp._finalize_rotation`; `scarecrow/capture.py::finalize_rotation_worker`). The headless executor performs a synchronous poll-thread equivalent with its own generation check (`scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner._rotate_segment`). | Admit `rotation` through the single owner; its boundary write and recorder-slot swap form one commit guarded by the operation lease. |
| AEC replacement | The TUI removes the live AEC slot, advances its rebuild generation, builds off-loop, and conditionally installs a replacement (`scarecrow/app.py::ScarecrowApp._recover_aec_tier2`). The headless executor separately uses `_rebuild_busy` and replaces on its poll thread (`scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner._aec_tier2_replace`). | Admit `aec-replacement` through the owner, keep raw mic as the declared fallback during prepare, and never create another Process Tap or aggregate as fallback. |
| Device switch | The TUI rebuilds mic/AEC resources and validates a TUI generation (`scarecrow/app.py::ScarecrowApp._switch_input_device`). The headless executor advances its own guard under `_rebuild_busy` and `_capture_operation_lock` (`scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner.switch_input`; `scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner._prepare_input_switch`). | Admit `device-switch` through the owner; commit the new device identity, segment, and capture slots atomically. |
| Topology refresh | The TUI compares a self-excluded topology snapshot, stops old streams, refreshes PortAudio, and conditionally installs rebuilt resources (`scarecrow/app.py::ScarecrowApp._sync_audio_devices_if_stale`; `scarecrow/audio_plane.py::AudioPlane.snapshot_device_topology`). | Admit `topology-refresh` through the owner; coalesce equivalent observations and bind the observed topology identity to the operation lease. |
| Native runtime owner | `RuntimeCoordinator` gates commands and holds a process-local `WriterLease`; the bridge uses `ScarecrowHeadlessCaptureOwner`, while the TUI registers an externally started capture through a migration seam (`scarecrow/native_runtime.py::WriterLease`; `scarecrow/native_runtime.py::RuntimeCoordinator.observe_external_capture`; `scarecrow/native_bridge.py::NativeBridgeServer.__init__`; `scarecrow/app.py::ScarecrowApp.__init__`). | `RuntimeCoordinator` is the sole lifecycle admission, generation, and lease owner for both surfaces. `observe_external_capture` may bridge state during migration but may not mint, mutate, or bypass lifecycle authority. |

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
`scarecrow/shutdown.py::shutdown_executor`; `scarecrow/shutdown.py::shutdown_transcriber`),
but there is no current operation-lease quarantine enforcement.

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
after capture closure. The current TUI step inventory is
`scarecrow/shutdown.py::CLEANUP_STEP_NAMES`; current post-exit marker release is
`scarecrow/app.py::ScarecrowApp.post_exit_cleanup`.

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
live state. Current locks and busy flags (`scarecrow/app.py::ScarecrowApp.cleanup_after_exit`;
`scarecrow/native_runtime.py::ScarecrowHeadlessCaptureOwner.switch_input`) are
inputs to the migration, not proof of this operation-ID idempotency.

## Compatibility boundaries

**Required.** `CallbackCaptureOwner` remains a resource-execution adapter only
(`scarecrow/native_runtime.py::CallbackCaptureOwner`). It may accept owner-issued
tokens while the TUI migrates, but it may not admit lifecycle operations,
allocate generations, own leases, or translate a stale completion into success.
`RuntimeCoordinator.observe_external_capture` and `release_external_capture`
may report an externally constructed graph during migration, but registration
must bind to an owner-issued operation ID and must not independently acquire or
release mutation authority. Native bridge clients continue to send commands to
`RuntimeCoordinator.dispatch` (`scarecrow/native_runtime.py::RuntimeCoordinator.dispatch`);
they never call capture executors directly.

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
