# Invariants — scarecrow

> System contract. The harvest tool reads `area:` globs to map HISTORY bug entries
> to invariants. Per-project convention: HISTORY bug entries that touch an invariant
> area SHOULD cite it as `inv: INV-<id>` alongside the required `| files:` list.
>
> These are the foundational contracts whose violation is a serious regression —
> derived from the recurring failure classes in the 2026-06-30 and 2026-07-01
> whole-project reviews (recording-integrity data loss, UI-thread freezes,
> failure-path leaks, silent failures). They are NOT any single plan's feature
> requirements; they hold across every future change.

### INV-1 — A recording's audio file is never read (compressed, summarized, diarized) until its writer thread has flushed and durably closed it; an unclean close marks the segment incomplete, never silently truncated.
area: ["scarecrow/recorder.py", "scarecrow/sys_audio.py", "scarecrow/__main__.py", "scarecrow/segments.py", "scarecrow/app.py", "scarecrow/capture.py", "scarecrow/shutdown.py"]
gate_test: tests/test_recorder.py::test_durable_close_before_downstream_read
threshold: 3
rationale: Prevents the critical writer-close race — the tail of a recording being cut or a partial WAV compressed because a consumer read the file before the writer finished (2026-07-01 CR-1, recorder.py:389).

### INV-2 — Each capture's SoundFile handle is owned and closed by exactly one thread; no other thread ever closes it.
area: ["scarecrow/recorder.py", "scarecrow/sys_audio.py"]
gate_test: tests/test_recorder.py::test_soundfile_closed_once_by_writer
threshold: 3
rationale: Prevents concurrent access / double-close of the non-thread-safe libsndfile handle when the caller closes while the writer may still be writing (the root of the critical corruption finding).

### INV-3 — Recorder teardown, executor shutdown, and blocking waits (`.join`, `Future.result`, `done.wait`) never run on the Textual event-loop thread.
area: ["scarecrow/app.py", "scarecrow/recorder.py", "scarecrow/sys_audio.py", "scarecrow/batching.py", "scarecrow/devices.py", "scarecrow/capture.py", "scarecrow/shutdown.py"]
gate_test: tests/test_app_shutdown.py::test_teardown_dispatched_off_event_loop
threshold: 3
rationale: Prevents the TUI freezing (no input, no render) for seconds during stop, rotation, device switch, mute, and shutdown (the RC2 cluster of high findings).

### INV-4 — A failed `start()` releases every resource it opened before returning, and a single-item failure never destroys another item's already-good output.
area: ["scarecrow/recorder.py", "scarecrow/sys_audio.py", "scarecrow/app.py", "scarecrow/diarizer.py", "scarecrow/devices.py", "scarecrow/capture.py", "scarecrow/shutdown.py", "scarecrow/aec_capture.py"]
gate_test: tests/test_recorder.py::test_failed_start_releases_resources
threshold: 3
rationale: Prevents fd/thread leaks on a failed device open, and prevents a broad `except` from wiping already-completed segments' sidecars (RC3 + RC5).

### INV-5 — No tool or script moves, renames, or deletes a session directory while its `.active` marker is live **or not evaluable**.
area: ["scripts/cleanup.py", "scripts/report.py", "scarecrow/session.py"]
gate_test: tests/test_cleanup.py::test_live_session_never_discarded; tests/test_remote_producer_contract.py::ActiveMarkerDeviceScopingTests; tests/test_remote_producer_contract.py::DeviceIdPersistenceFailureTests; tests/test_remote_producer_contract.py::RelocatedSessionTests; tests/test_marker_liveness.py::test_a_marker_older_than_its_pids_current_holder_is_stale; tests/test_marker_liveness.py::test_a_mismatched_owner_create_time_does_not_by_itself_condemn
threshold: 3
rationale: Prevents cleanup from moving an in-progress recording out from under the running process, corrupting/losing the rest of the session (2026-07-01 critical, cleanup.py:111). Extended 2026-08-21 for remote producers: a PID is an identity only within one running kernel, so a marker naming another device is *not evaluable* here, and evaluating it locally fails destructively in both directions — reads-dead releases a directory a phone is still recording into, and reads-alive (PIDs are dense and recycled) wedges a session owned by a device that has been off for a week. `active_marker_liveness()` is the canonical tri-state primitive; `session_is_protected()` is the INV-5 predicate and `session_is_live()` answers the narrower liveness question only. The protect-when-unsure bias carries a cost that must be paid at the write side: an owner id that is unreproducible on a later read is not a degraded marker but a permanently unevaluable one, so the session goes invisible to recovery, reporting, and cleanup at once. Hence two write-side rules — never stamp an id that was not persisted (omit `owner_device` instead, which reads as legacy and is evaluated locally), and resolve `.device_id` from the *device's* recordings root rather than from `session_dir.parent`, which is only a proxy for it while the directory has not moved. Amended 2026-08-22 for the *local* half of the same recycle hazard: `os.kill(pid, 0)` asks whether some process wears a number, not whether it is the owner, so after a crash any process that later inherits the PID makes the marker read live for as long as it runs — and every recovery path is gated on this predicate, so the session is stranded rather than lost (never finalized, never offered, never cleaned). Liveness therefore compares the holder's `create_time()` against the marker's mtime: a process cannot have written a file that predates it. The comparison uses mtime rather than the marker's `start` field because `start` is a naive `datetime.now()`, and across a DST fall-back local wall time is not monotonic — the repeated hour would read a live session as stale, in the one direction that costs a recording. The marker additionally records the owner's `create_time` as `owner_create_time`, which makes the common case an identity check rather than an inference from file times. It is a confirmer only: a match short-circuits to live, a mismatch falls through to the mtime rule and never condemns on its own. The asymmetry is required, not cautious — psutil documents `create_time()` as affected by clock changes and on macOS shifts it by the difference between the boot time captured at that process's import and the current one, so a writer running since before a step stores a value a freshly started reader recomputes differently. Since the app returns to IDLE between sessions rather than exiting, that writer is reachable, and treating the disagreement as proof of recycling would release a live session. Same write-side rule as `owner_device`: omit the field rather than write one no reader can trust.

### INV-6 — Dropped audio frames, transcript/recording write failures, and dead capture streams are always surfaced to the user, never silently swallowed.
area: ["scarecrow/recorder.py", "scarecrow/sys_audio.py", "scarecrow/session.py", "scarecrow/audio_tap.py", "scarecrow/app.py", "scarecrow/transcriber.py", "scarecrow/batching.py", "scarecrow/devices.py", "scarecrow/shutdown.py", "scarecrow/aec_capture.py", "scarecrow/native_bridge.py"]
gate_test: tests/test_sys_audio.py::test_sys_write_failure_is_surfaced; tests/test_stt_backend.py::test_daemon_stt_failure_is_surfaced; tests/test_native_bridge.py::BoundedDeliveryTests::test_a_silent_producer_still_gets_its_loss_surfaced
threshold: 3
rationale: Prevents silent data loss the user only discovers later — sys-audio frame drops, ongoing transcript-write failures, a dead Process Tap, a swallowed PortAudio re-init that breaks the mic (RC6), or a daemon-only STT failure vanishing instead of surfacing (M1: scarecrow's batch STT has no in-process fallback, so a daemon failure must reach the user, never be silently dropped).

### INV-7 — Speaker identity is per-segment provenance: an ephemeral per-clustering `SPEAKER_xx` ordinal is never persisted as a durable cross-segment or cross-chunk identity.
area: ["scarecrow/speaker_review.py", "scarecrow/speaker_bootstrap.py", "scarecrow/segments.py", "scarecrow/diarizer.py"]
gate_test: tests/test_speaker_review.py::test_live_multi_segment_review_no_name_swap
threshold: 3
rationale: pyannote renumbers SPEAKER_xx independently per clustering unit (segment, and any pre-chunk), so treating a bare label as a stable identity conflates unrelated speakers — producing wrong names in summaries and, worse, admitting a wrong-person embedding into the voice-fingerprint library (F9/F9b; Tasks 12 + 10b). Prevents the biometric-provenance corruption class. Added 2026-07-17 (Tier B plan, warp review CR-7).

### INV-8 — The speaker library never persists non-finite numeric values (NaN/Infinity); `save()` validates and raises on any non-finite threshold or embedding component, and the mutators (`set_thresholds`, `admit`) reject non-finite input.
area: ["scarecrow/speaker_library.py", "scarecrow/speaker_bootstrap.py"]
gate_test: tests/test_speaker_library.py::test_save_rejects_non_finite
threshold: 3
rationale: A NaN/Inf threshold silently disables all speaker auto-suggest — `score >= NaN` is always False, so every match tiers to "none" — and the poison persists across loads because `json.dump` emits non-standard `NaN` and the loader re-reads it faithfully. Read-side guards alone are scattered defenses around an unvalidated store; the class is eliminated only by failing loudly at the write boundary. Calibration (`compute_calibration`) must also never return a non-finite threshold. Added 2026-07-18 (integrity consolidation, contrarian CR-5/CR-9).

### INV-9 — Exactly one CoreAudio Process Tap is live per session; archived system audio is derived from the far channel of the mic+tap aggregate, never from an independent capture stream.
area: ["scarecrow/audio_tap.py", "scarecrow/sys_audio.py", "scarecrow/aec_capture.py", "scarecrow/app.py", "scarecrow/__main__.py", "scarecrow/native_bridge.py", "scarecrow/native_protocol.py"]
gate_test: tests/test_inv9_single_tap.py
threshold: 3
rationale: Two independent taps on the global system-audio source are the precondition for the tap-wedging failure behind INV-6's repeated recoveries. The aggregate is created before live streams open, and its far frames feed the single system-audio writer. The invariant is unconditional: no focus or fallback path may create a second tap. Added 2026-08-07 (unified aggregate capture plan).

## Native Mac contract ownership (M1)

The native session and bridge contracts extend, but do not replace, the gate
tests above.  Their owner and focused automated check are frozen here so a
later Swift/Python implementation cannot split a responsibility across
threads or invent a second rendezvous:

| invariant | native owner | focused automated check |
| --- | --- | --- |
| INV-1 | `NativeSessionWriter`; readers start only after owner-only WAV close and `fsync` | `tests/test_native_contracts.py::test_shutdown_order_and_durable_close` |
| INV-2 | one `NativeWAVWriter` actor/thread per handle; no bridge/UI close path | `tests/test_native_contracts.py::test_single_writer_ownership` |
| INV-3 | worker-owned stop/drain; callback and UI actor never block | `tests/test_native_contracts.py::test_shutdown_order_and_durable_close` |
| INV-4 | transactional `NativeSessionWriter.start`; failed attempt cleans only its resources | `tests/test_native_contracts.py::test_start_failure_is_transactional` |
| INV-5 | native `.active` owner PID and phase marker; cleanup checks liveness | `tests/test_native_contracts.py::test_active_phase_and_cleanup_protection` |
| INV-6 | bridge status/error publisher and session writer counters; every drop/failure is visible | `tests/test_native_contracts.py::test_drop_and_failure_visibility` |
| INV-9 | one `NativeTapAggregate`/Process Tap per session; far data comes from its paired frame | `tests/test_native_contracts.py::test_single_tap_and_no_second_rendezvous` |

The complete normative details are in `docs/native/session-contract.md` and
`docs/native/live-bridge-protocol.md`.  Contract tests also reject malformed
frames, unsupported versions, timestamp/sequence skew, missing terminal
metrics, shared writer ownership, unsafe shutdown order, hardware
initialization during import, and a second filesystem rendezvous.

## Remote producer contract ownership (iOS capture client)

The iPhone records its own session directory and transfers it after durable
close; it is **not** a live-bridge producer.  That is structural rather than a
preference: a v1 `audio_frame` requires paired near/far of equal length and iOS
has no Process Tap, so an iOS frame is unrepresentable, not merely unsupported.
The normative rules are `docs/native/session-contract.md` §"Remote producers
(version 1)"; the sync boundary is `docs/icloud/sync-boundary.md`.

| invariant | remote-producer obligation | focused automated check |
| --- | --- | --- |
| INV-1 | on-device writer flushes, `fsync`s and closes before transfer is permitted; a placeholder or dataless path is "not yet readable", never "empty" | `tests/test_remote_producer_contract.py::TransferPreconditionTests` |
| INV-5 | `.active` names `owner_device`; a foreign owner is not evaluable and protects unconditionally | `tests/test_remote_producer_contract.py::ActiveMarkerDeviceScopingTests` |
| INV-6 | origin and source set are **declared** in `session_start`, never inferred; a legacy default is surfaced, not applied silently | `tests/test_remote_producer_contract.py::RemoteProducerDeclarationTests` |
| INV-7 | per-session clustering ordinals stay per-session across the device boundary; voice embeddings never cross it in either direction | `docs/icloud/sync-boundary.md` §S4 |
| INV-9 | not in scope on iOS — no Process Tap, no aggregate; the Mac still has exactly one tap per Mac session | `tests/test_native_contracts.py::test_single_tap_and_no_second_rendezvous` |

Additionally: no session directory, on any device, is created inside an iCloud
ubiquity container.  A synchronisation daemon relocates, evicts and
dematerialises files under a writer that believes it owns them, which is INV-5
with the operating system as the offending tool and no defensive coding
position available.

Note the scope: that is a rule about live session *directories*, not a rule
against iCloud.  A sealed, verifiable archive of a session that is already
closed is neither a directory nor open, and iCloud is the transport for exactly
that — `docs/native/icloud-transfer.md`, decided 2026-08-21.  Recorded here
because the clause above was read as the broader prohibition for most of a day,
by way of a summary of it rather than the clause itself.
