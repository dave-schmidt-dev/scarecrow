"""Segment-recorder construction — free functions + a result dataclass.

Owns the pure recorder-building logic ``ScarecrowApp`` used to construct
(and start) the mic/sys recorder pair for a segment, plus the off-loop
worker-thread body that stops the outgoing recorders before building their
replacements during segment rotation.

Extracted from ``scarecrow/app.py`` (Phase 5 of the ScarecrowApp
decomposition — see
``~/Documents/Projects/.plans/scarecrow/scarecrowapp-decomposition-2026-07-18.md``
and ``scarecrowapp-decomposition-2026-07-18-tasks.md`` Task 5.1). Behavior-
preserving over Phase 4 (``devices.py``, commit ``0182963``): every function
body is a verbatim port of the app.py method/closure it replaces — see each
docstring for the exact origin line ranges.

Textual-free (pipeline.py-style free-function module, NOT a stateful
class): recorder and system-writer construction is supplied by the typed
``CaptureFactories`` bundle; no concrete constructor is imported here at
runtime.
``Config``/``Session`` are imported only under ``TYPE_CHECKING`` for type
hints — this module never touches Textual, an App, or a reactive.

Push-per-call DI: every function takes its dependencies (the session, the
config, the outgoing recorders, a ``build_recorders`` callable) as
arguments. Nothing is held across calls; ``ScarecrowApp`` keeps ALL state
(``_session``, ``_cfg``, ``_audio_recorder``, ``_sys_capture``, ...) and the
on-loop ``_done``/``_err`` appliers that mutate it. ``_run_teardown_off_loop``
stays the sole off-loop dispatch chokepoint (INV-3) — this module supplies
only the blocking bodies that already ran on a worker thread pre-extraction.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from scarecrow import capture_factories
from scarecrow.capture_factories import CaptureFactories
from scarecrow.capture_rotation import BuiltRecorders
from scarecrow.capture_rotation import (
    finalize_rotation_worker as _finalize_rotation_worker,
)

if TYPE_CHECKING:
    from scarecrow.aec_capture import EchoCancelledCapture
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder
    from scarecrow.session import Session

log = logging.getLogger(__name__)


def build_recorders_for_segment(
    session: Session | None,
    cfg: Config,
    segment_number: int,
    *,
    mic_device_id: int | None,
    sys_audio_enabled: bool,
    aggregate_sample_rate: int | float | None = None,
    factories: CaptureFactories | None = None,
) -> BuiltRecorders:
    """Worker-safe: CONSTRUCT + start() mic and aggregate-fed sys recorders for
    the segment.

    app.py origin: ``ScarecrowApp._build_recorders_for_segment`` (2093-2164),
    verbatim except ``self._session``/``self._cfg`` become the *session*/
    *cfg* parameters (the ONLY two ``self`` reads the original method made)
    and the bare 2-tuple return becomes ``BuiltRecorders``.

    Tolerates individual recorder failures by logging and returning ``None``
    for that slot. Callable from a worker thread: reads only its arguments
    (safe — a rotation in flight holds ``_rotation_pending``, which blocks
    any concurrent mutation of ``_session``/``_cfg``, and those attributes
    are not reassigned mid-session). Called (via ``ScarecrowApp``'s thin
    ``_build_recorders_for_segment`` delegator, which supplies *session*/
    *cfg* from ``self``) by ``finalize_rotation_worker``,
    ``devices.refresh_devices`` — both invoke it from a worker thread.
    """
    recorder_factory = (
        factories.recorder_factory
        if factories
        else capture_factories.segment_recorder_factory
    )
    system_capture_factory = (
        factories.system_capture_factory
        if factories
        else capture_factories.segment_system_capture_factory
    )

    if session is None:
        return BuiltRecorders(mic_recorder=None, sys_capture=None)

    mic_recorder: object | None
    mic_path = session.audio_path_for_segment(segment_number)
    try:
        mic_recorder = recorder_factory(
            output_path=mic_path,
            sample_rate=cfg.RECORDING_SAMPLE_RATE,
            device=mic_device_id,
            cfg=cfg,
        )
        mic_recorder.start()
    except Exception:
        log.exception("Failed to start mic recorder for segment %d", segment_number)
        mic_recorder = None

    sys_capture = None
    if sys_audio_enabled:
        sys_path = session.audio_sys_path_for_segment(segment_number)
        try:
            if aggregate_sample_rate is None:
                raise ValueError("aggregate_sample_rate is required for sys capture")
            sys_capture = system_capture_factory(
                output_path=sys_path,
                sample_rate=int(aggregate_sample_rate),
            )
            sys_capture._gain = cfg.SYS_GAIN
            sys_capture.start()
        except Exception:
            log.exception("Failed to start sys capture for segment %d", segment_number)
            sys_capture = None

    return BuiltRecorders(mic_recorder=mic_recorder, sys_capture=sys_capture)


def finalize_rotation_worker(
    old_mic_recorder: object | None,
    old_sys_capture: object | None,
    build_recorders: Callable[..., tuple[object | None, object | None]],
    next_seg: int,
    mic_device_id: int | None,
) -> BuiltRecorders:
    """Compatibility facade for the shared worker body.

    app.py origin: ``_finalize_rotation``'s ``_blocking`` (760-774),
    The shared implementation stops the outgoing mic recorder (exception
    logged, not raised), leaves the outgoing aggregate-backed writer alive
    until the on-loop holder swap, then builds the replacement pair via the
    injected
    *build_recorders* callable — the exact bound method
    (``ScarecrowApp._build_recorders_for_segment``) the
    closure called pre-extraction, which itself still returns a bare tuple
    (see ``BuiltRecorders``'s docstring), wrapped here into a
    ``BuiltRecorders`` for this function's typed return.
    """
    return _finalize_rotation_worker(
        old_mic_recorder,
        old_sys_capture,
        build_recorders,
        next_seg,
        mic_device_id,
    )


def _start_recording_impl(app) -> None:
    if app.state is not type(app.state).IDLE:
        return
    if app._transcriber is None or not app._transcriber.is_ready:
        app._show_error("Transcriber not ready.")
        return

    # Reset view state for a fresh session.
    # Pass wall-clock epoch so the grid's Time column can render
    # ``HH:MM`` alongside elapsed time — matches the wall-clock
    # timestamps shown on note confirmations in the overlay.
    app._view.reset(session_start_epoch=time.time())
    app._clear_overlay()

    app._bind_callbacks()
    app._batch.set_ignore_results(False)
    # Clear a prior session's bound method before constructing this
    # session's writer; the holder itself remains app-owned and stable.
    app._runtime_capture.resource_view.aggregate.target = None

    try:
        session = app._factories.session_factory(
            base_dir=app._cfg.DEFAULT_RECORDINGS_DIR,
            name=app._session_dir_name,
            cfg=app._cfg,
        )
        app._runtime_capture.update_resources(session=session)
    except Exception as exc:
        log.exception("Failed to create recording session directory")
        app._show_error(f"Could not create session: {exc}")
        return

    recorder = app._factories.recorder_factory(
        output_path=app._runtime_capture.resource_view.session.audio_path,
        sample_rate=app._cfg.RECORDING_SAMPLE_RATE,
        cfg=app._cfg,
    )
    app._runtime_capture.update_resources(mic=recorder)

    try:
        app._runtime_capture.resource_view.mic.start()
    except Exception as exc:
        log.exception("Failed to start recording session")
        try:
            app._runtime_capture.resource_view.mic.stop()
        except Exception:
            log.exception("Failed to unwind audio recorder after startup error")
        try:
            app._runtime_capture.resource_view.session.finalize()
        except Exception:
            log.exception("Failed to finalize session after startup error")
        # This session never reaches Phase 2 (post_exit_cleanup) —
        # _completed_session is never set on this abort path — so
        # nothing else will release the .active marker. Release it here
        # to avoid a permanently-stuck marker (INV-5).
        app._runtime_capture.resource_view.session.release_active_marker()
        app._show_error(f"Could not start recording session: {exc}")
        app._runtime_capture.update_resources(mic=None, session=None)
        return

    if app._sys_audio_enabled:
        if app._runtime_capture.resource_view.mic_tap is None:
            log.error(
                "System audio unavailable: mic+tap aggregate creation "
                "failed; no standalone fallback (INV-6)"
            )
            app._show_error("System audio unavailable (aggregate failed; INV-6)")
        else:
            try:
                sample_rate = getattr(
                    app._runtime_capture.resource_view.mic_tap, "sample_rate", None
                )
                if sample_rate is None:
                    raise ValueError("mic+tap aggregate has no sample rate")
                app._tee_sample_rate = int(sample_rate)
                system_capture = app._factories.system_capture_factory(
                    output_path=app._runtime_capture.resource_view.session.audio_sys_path,
                    sample_rate=app._tee_sample_rate,
                )
                system_capture._gain = app._cfg.SYS_GAIN
                # Start the writer before the AEC stream can deliver its
                # first aggregate callback.
                system_capture.start()
                app._runtime_capture.update_resources(system=system_capture)
                app._plane.set_far_sink_target(system_capture)
            except Exception:
                log.exception(
                    "Failed to start aggregate-fed system audio capture (INV-6)"
                )
                app._runtime_capture.update_resources(system=None)
                app._plane.set_far_sink_target(None)
    # Signal-level AEC (Stage C) — construct the cleaned-mic capture after
    # the raw recorder + tap exist. INV-4: start() never raises; on any
    # failure is_alive stays False and STT routes through the raw recorder
    # for this session. AEC never blocks recording.
    aec_capture = app._factories.aec_factory(
        cfg=app._cfg,
        mic_tap_handle=app._runtime_capture.resource_view.mic_tap,
        far_sink_holder=app._runtime_capture.resource_view.aggregate,
    )
    app._runtime_capture.update_resources(mic_tap=None)  # one-shot: consumed above
    app._runtime_capture.update_resources(aec=aec_capture)
    aec_capture.start()
    app._remember_aggregate_sample_rate(aec_capture)
    app._aec_policy.reset_for_new_session()
    app._stamp_aec_started("cold_start")
    if aec_capture.is_alive:
        log.info("Signal-level AEC active — STT routed through cleaned mic")
    else:
        log.warning("AEC start failed — STT stays on raw mic (INV-4)")
        app._set_status("AEC unavailable — using raw mic")

    # Baseline the live CoreAudio device topology so a mid-session hot-plug
    # (e.g. a Bluetooth disconnect) or a same-count UID swap is detectable
    # when the menu next opens.
    baseline = app._plane.snapshot_device_topology()
    app._runtime_capture.update_resources(topology=baseline)
    app._ca_device_count = None if baseline is None else baseline.count
    app._ca_device_uids = None if baseline is None else baseline.uids

    app._batch_timer = app.set_interval(
        app._cfg.VAD_POLL_INTERVAL_MS / 1000,
        app._on_vad_poll,
    )
    app._recording_start_time = time.monotonic()
    app._elapsed = 0
    # Fresh session: force the next _stt_mic_source call to log its
    # resolution (#25 diagnostic), even if the last session ended on the
    # same source kind.
    app._stt_source_kind = None
    app._pending_raw_flush = False
    app._batch.reset_windows(0)
    app._batch_countdown = app._cfg.BATCH_INTERVAL
    app._word_count = 0
    app.state = type(app.state).RECORDING
    app._tick_timer.resume()
    app._set_status("")

    # Apply initial mute state from launch flags
    if app._mic_muted and app._runtime_capture.resource_view.mic is not None:
        app._runtime_capture.resource_view.mic.pause()
        if app._runtime_capture.resource_view.aec is not None:
            app._runtime_capture.resource_view.aec.pause(mic=True, far=False)
        app._write_mute_event("mic", True)
    if app._sys_muted:
        if (
            app._sys_audio_enabled
            and app._runtime_capture.resource_view.aec is not None
        ):
            app._runtime_capture.resource_view.aec.pause(mic=False, far=True)
        elif app._runtime_capture.resource_view.system is not None:
            app._runtime_capture.resource_view.system.pause()
        app._write_mute_event("sys", True)

    # Show session header in transcript pane
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    app._write_overlay(f"[dim]Session Start: {ts}[/dim]")

    if app._runtime_capture.resource_view.session is not None:
        app._runtime_capture.resource_view.session.append_event(
            {
                "type": "recording_start",
                "elapsed": 0,
                "timestamp": datetime.now().isoformat(timespec="seconds"),
            }
        )


def _stt_mic_source(app) -> AudioRecorder | EchoCancelledCapture | None:
    """Resolve which capture object feeds the STT mic slot right now.

    The single chokepoint (CR-3) every mic drain routes through: the
    AEC-cleaned capture when healthy, else the raw AudioRecorder
    (fallback — INV-4/INV-6). One liveness check governs
    poll, boundary, pause, flush, mute, and shutdown drains alike.

    Liveness is ``is_alive AND has_received_callback`` — the SAME compound
    predicate ``_recover_aec_if_dead`` uses (see there, ~line 1635, and
    the note at ``__init__``). ``is_alive`` alone is not sufficient:
    ``restart_stream()`` stamps ``_last_callback_time = now`` before any
    real callback arrives, so a capture that was reopened but "never
    stayed alive" reads ``is_alive`` True (staleness < 2s) while
    ``has_received_callback`` is still False. During the active-recovery
    FLAP (each ~2s window right after a ``restart_stream`` call), routing
    on ``is_alive`` alone handed STT that not-yet-warm capture — no audio —
    AND let ``_discard_raw_if_aec_alive`` wipe the raw fallback each tick.
    Matching the watchdog's predicate closes that flap-window hazard.

    NOTE (#25, still open): this does NOT by itself explain the
    rest-of-session mic silence observed in ``17-19-32``. After the tier-1
    give-up, ``restart_stream`` stops being called, ``_last_callback_time``
    ages past the 2s staleness threshold within seconds, and ``is_alive``
    goes False — so the OLD ``is_alive``-only predicate already routed to
    the raw recorder through the silent stretch, yet the mic produced zero
    frames. The remaining suspect is the raw ``AudioRecorder`` itself
    delivering nothing once the shared VPIO aggregate has failed; the
    source-flip DEBUG log below is instrumentation to settle that on the
    next ``--debug`` capture.
    """
    aec = app._runtime_capture.resource_view.aec
    if aec is not None and aec.is_alive and aec.has_received_callback:
        resolved: AudioRecorder | EchoCancelledCapture | None = aec
        kind = "aec"
    else:
        resolved = app._runtime_capture.resource_view.mic
        kind = "raw"
    if kind != app._stt_source_kind:
        rec = app._runtime_capture.resource_view.mic
        log.debug(
            "STT mic source -> %s (aec: alive=%s callback=%s | "
            "raw: callback=%s stale=%.2fs)",
            kind,
            None if aec is None else aec.is_alive,
            None if aec is None else aec.has_received_callback,
            None if rec is None else rec.has_received_callback,
            -1.0 if rec is None else rec.seconds_since_last_callback,
        )
        if kind == "aec" and app._stt_source_kind == "raw":
            # PM-3 flush-on-handoff: the raw recorder was just the STT
            # source and may hold un-submitted fallback-window audio
            # (AEC never saw it). Flush it once via
            # _discard_raw_if_aec_alive instead of discarding it.
            app._pending_raw_flush = True
        app._stt_source_kind = kind
    return resolved


def _on_vad_poll(app) -> None:
    """Poll for silence boundaries (parakeet backend)."""
    if app.state is type(app.state).RECORDING and not app._capture_busy:
        # Sys drains before mic (retained ordering: the sys line lands
        # before the mic line for a given window). Mic bleed is cancelled
        # upstream by AEC, so there is no transcript-level echo check.
        app._batch.poll_drain(
            app._stt_mic_source(),
            app._runtime_capture.resource_view.system,
            app._elapsed,
        )
        # PM-3: when AEC is the live STT source, drop the raw recorder's
        # STT buffer each tick so it stays bounded and never
        # double-transcribes. When AEC is dead/rebuilding the raw recorder
        # IS the fallback source — leave its buffer intact.
        app._discard_raw_if_aec_alive()
    # Always update buffer age display (show whichever source has more)
    rec = app._stt_mic_source()
    mic_buf = float(rec.buffer_seconds) if rec else 0.0
    sys_buf = (
        float(app._runtime_capture.resource_view.system.buffer_seconds)
        if app._runtime_capture.resource_view.system
        else 0.0
    )
    app._batch_countdown = int(max(mic_buf, sys_buf))
    app._sync_info_bar()


def _discard_raw_if_aec_alive(app) -> None:
    """Drop the raw recorder's STT buffer when AEC is the live source (PM-3).

    The raw AudioRecorder keeps capturing for the archive + meter (WR-1)
    regardless; only its *STT* buffer (ChunkBuffer) is dropped here, and
    only while AEC is actually the source. Draining the STT buffer does not
    touch the archive file. No-op when AEC is dead/rebuilding so the raw
    recorder stays a complete fallback source, or when mic-muted.

    Liveness must match ``_stt_mic_source`` exactly (``is_alive AND
    has_received_callback``): if this wipes the raw buffer while
    ``_stt_mic_source`` has already fallen back to the raw recorder, the
    fallback source is destroyed every tick and the mic goes silent
    (2026-07-24 bug — see ``_stt_mic_source``). Only wipe the raw buffer
    while the AEC is genuinely delivering audio and therefore genuinely
    the STT source.

    Flush-on-handoff (2026-08-01 bugfix): on the ONE tick right after
    ``_stt_mic_source`` flips raw->aec (``_pending_raw_flush``), the raw
    buffer holds whatever fallback-window audio accumulated while AEC was
    still warming up — AEC never captured it, so a plain discard here was
    genuine data loss (the owner's 2026-08-01 manual test lost ~20s of
    speech this way — see TASKS.md). That one buffer is submitted through
    the normal mic path instead of dropped. Every subsequent tick (flag
    already consumed) goes back to a plain discard: once AEC is the
    settled source, the raw buffer only mirrors what AEC already
    captured, and submitting it too would double-transcribe.
    """
    if app._mic_muted:
        return
    aec = app._runtime_capture.resource_view.aec
    rec = app._runtime_capture.resource_view.mic
    if (
        aec is not None
        and aec.is_alive
        and aec.has_received_callback
        and rec is not None
    ):
        if app._pending_raw_flush:
            app._pending_raw_flush = False
            audio = None
            with contextlib.suppress(Exception):
                audio = rec.drain_buffer()
            if audio is not None and len(audio) > 0:
                log.info(
                    "AEC handoff — flushing %d raw fallback samples "
                    "through mic submit instead of discarding (PM-3)",
                    len(audio),
                )
                app._batch.submit("mic", audio, app._elapsed)
            return
        with contextlib.suppress(Exception):
            rec.drain_buffer()


def _action_pause_impl(app) -> None:
    if app._capture_busy:
        # A teardown worker (device switch, rotation,
        # device-refresh, discard-quit) owns the recorders right now —
        # pausing/resuming here would race its blocking .stop()/rebuild
        # (INV-3). The user can press again once the rotation completes.
        log.info("Pause/resume skipped — teardown in progress")
        app._set_status("Pause skipped — rotation in progress")
        return
    if app.state is type(app.state).RECORDING:
        # Sys drains before mic — mirrors _on_vad_poll's ordering (sys line
        # before mic line for a given window). Mic bleed is cancelled
        # upstream by AEC; no transcript-level echo check remains.
        # Force-flushes any remaining pre-pause audio that VAD couldn't
        # drain (e.g. speech without a silence boundary), preventing
        # stale audio from contaminating post-resume transcription. Sys
        # is flushed+submitted before mic (echo ordering). Each source is
        # gated by its own per-source busy check inside submit() (via
        # the coordinator's internal reap) rather than the shared future
        # set — a busy mic slot can no longer cause the sys buffer to be
        # silently discarded, and vice versa.
        app._batch.pause_drain(
            app._stt_mic_source(),
            app._runtime_capture.resource_view.system,
            app._elapsed,
        )
        app.state = type(app.state).PAUSED
        if app._runtime_capture.resource_view.system is not None:
            try:
                app._runtime_capture.resource_view.system.pause()
            except Exception:
                log.warning("Failed to pause system audio", exc_info=True)
        if app._runtime_capture.resource_view.mic is not None:
            try:
                app._runtime_capture.resource_view.mic.pause()
            except Exception as exc:
                log.exception("Failed to pause audio recorder")
                app._set_status(f"Could not pause recorder: {exc}", error=True)
        if app._runtime_capture.resource_view.aec is not None:
            try:
                app._runtime_capture.resource_view.aec.pause()
            except Exception:
                log.warning("Failed to pause AEC capture", exc_info=True)
        app._set_status("Paused")
        app._write_pause_marker()
        return

    if app.state is type(app.state).PAUSED:
        app.state = type(app.state).RECORDING
        # Only resume sources that aren't muted
        if app._runtime_capture.resource_view.mic is not None and not app._mic_muted:
            try:
                app._runtime_capture.resource_view.mic.resume()
            except Exception as exc:
                log.exception("Failed to resume audio recorder")
                app._set_status(f"Could not resume recorder: {exc}", error=True)
        if app._runtime_capture.resource_view.aec is not None:
            try:
                app._runtime_capture.resource_view.aec.resume(
                    mic=not app._mic_muted,
                    far=not app._sys_muted,
                )
            except Exception:
                log.warning("Failed to resume AEC capture", exc_info=True)
        if app._runtime_capture.resource_view.system is not None and not app._sys_muted:
            try:
                app._runtime_capture.resource_view.system.resume()
            except Exception:
                log.warning("Failed to resume system audio", exc_info=True)
        app._write_resume_marker()
        app._batch_countdown = app._cfg.BATCH_INTERVAL
        app._last_divider_elapsed = -app._cfg.DIVIDER_INTERVAL
        app._set_status("")
        app._sync_info_bar()


def _handle_flush(app) -> None:
    """Force-flush the audio buffer immediately."""
    with contextlib.suppress(Exception):
        app.query_one("#note-input").value = ""
    if app.state is not type(app.state).RECORDING:
        return
    if app._runtime_capture.resource_view.mic is None or app._transcriber is None:
        return
    if app._capture_busy:
        # A teardown worker (device switch, rotation,
        # device-refresh, discard-quit) owns the recorders right now —
        # draining here would race its blocking .stop()/rebuild (INV-3).
        log.info("Flush skipped — teardown in progress")
        app._set_status("Flush skipped — rotation in progress")
        return

    # Submit sys first so its text lands in the echo filter before mic drains.
    # The single-worker FIFO executor preserves sys-before-mic ordering.
    # Check busy BEFORE draining so the buffer is not lost if the slot is taken.
    app._batch.boundary_drain(
        app._stt_mic_source(),
        app._runtime_capture.resource_view.system,
        app._elapsed,
        check_busy=True,
    )


def _check_recorder_warnings(app) -> None:
    """Poll recorder and session for warnings; write to transcript once."""
    if app._runtime_capture.resource_view.mic is not None:
        warning = app._runtime_capture.resource_view.mic._last_warning
        if warning:
            app._runtime_capture.resource_view.mic._last_warning = None
            app._warn_transcript(warning)

        if (
            app._runtime_capture.resource_view.mic.disk_write_failed
            and not app._disk_warn_shown
        ):
            app._disk_warn_shown = True
            app._warn_transcript("Audio file write failed \u2014 disk may be full")

    if (
        app._runtime_capture.resource_view.session is not None
        and app._runtime_capture.resource_view.session.write_failed
        and not app._session_disk_warn_shown
    ):
        app._session_disk_warn_shown = True
        app._warn_transcript("Transcript write failed \u2014 disk may be full")

    if app._runtime_capture.resource_view.system is not None:
        if (
            app._runtime_capture.resource_view.system.disk_write_failed
            and not app._sys_disk_warn_shown
        ):
            app._sys_disk_warn_shown = True
            app._warn_transcript("System-audio write failed \u2014 disk may be full")
        dropped = app._runtime_capture.resource_view.system.frames_dropped
        if dropped > 0 and not app._sys_drop_warn_shown:
            app._sys_drop_warn_shown = True
            app._warn_transcript(
                f"System audio dropped {dropped} frame(s) (writer queue full)"
            )


def _check_segment_boundary(app) -> None:
    """Rotate audio files at segment boundaries."""
    if app.state is type(app.state).PAUSED:
        return
    if app._capture_busy:
        return
    seg_duration = app._cfg.SEGMENT_DURATION_SECONDS
    expected = app._elapsed // seg_duration + 1
    if expected > app._current_segment:
        app._rotate_segment()


def _discard_off_loop(app, discard_fn, *, label: str = "") -> None:
    """Dispatch a resource-discard teardown off the event loop (A.1b).

    Used from a ``_done`` callback's OWN generation-staleness branch
    (which runs ON THE LOOP, via ``call_from_thread``, unlike
    ``_run_teardown_off_loop``'s ``worker.is_cancelled`` branch which is
    already off-loop). ``discard_fn`` does blocking ``.stop()`` work, so
    it must not run inline here — but this is running ON the loop, so it
    also must not block waiting for a marshal-back. ``run_worker(...,
    thread=True)`` fires it in a plain worker thread with no on-complete
    marshal at all, satisfying "MUST NOT use call_from_thread" even
    during quit (when the loop may be torn down before the thread runs).
    """
    app.run_worker(
        discard_fn, thread=True, exit_on_error=False, group=f"discard-{label}"
    )


def _discard_resources(app, *resources) -> None:
    """Best-effort ``.stop()`` on each non-None built-but-not-installed
    resource (A.1b).

    Shared by every dispatch site's ``discard`` closure — an
    ``AudioRecorder``/``SystemAudioCapture``/``EchoCancelledCapture``
    built by a worker but never installed (worker cancelled mid-flight,
    or state moved on before ``_done`` ran) still owns a live PortAudio
    stream and, for the two recorder types, a ``daemon=True`` writer
    thread — left running, an abandoned recorder's WAV is truncated
    (INV-1). Guarded by ``_shutdown_lock`` — the SAME lock
    ``cleanup_after_exit`` holds — so a concurrent discard-quit cleanup
    and a worker discard can't double-free the same recorder (CR-3);
    the lock is an ``RLock`` so nested acquisition (e.g. discard firing
    while ``cleanup_after_exit`` already holds it on this thread) is
    safe. CoreAudio aggregates are intentionally NOT torn down here —
    they're built "private" and OS-reclaimed on process exit.
    """
    with app._shutdown_lock:
        for resource in resources:
            if resource is None:
                continue
            with contextlib.suppress(Exception):
                resource.stop()


def _preflight_check(app) -> bool:
    import sounddevice as sd

    from scarecrow import devices

    try:
        device_list = sd.query_devices()
    except Exception as exc:
        log.exception("Audio device query failed")
        app._show_error(f"Could not query audio devices: {exc}")
        return False

    try:
        has_input = any(d.get("max_input_channels", 0) > 0 for d in device_list)
    except TypeError:
        has_input = device_list.get("max_input_channels", 0) > 0

    if not has_input:
        app._show_error("No audio input devices found.")
        return False

    if app._transcriber is None or not app._transcriber.is_ready:
        app._show_error("Batch transcriber not initialized.")
        return False

    # Bluetooth input warning (non-blocking — never prevents startup)
    is_bt, bt_name = devices.is_bluetooth_input()
    if is_bt:
        log.warning("Bluetooth input detected: %s", bt_name)
        app.notify(
            f"Bluetooth input: {bt_name} — consider switching to built-in mic (Ctrl+V)",
            severity="warning",
            timeout=8,
        )

    return True


def _start_recording_callback(app, _payload: object) -> object:
    """Start callback owned by ``RuntimeCoordinator``."""
    app._start_recording_impl()
    if (
        app._runtime_capture.resource_view.session is None
        or app._runtime_capture.resource_view.mic is None
    ):
        raise RuntimeError("capture startup did not produce an active session")
    return str(app._runtime_capture.resource_view.session.session_dir)


def _pause_recording_impl(app) -> object:
    """Idempotent pause callback for the shared owner."""
    state = app._current_state()
    if state is state.__class__.RECORDING:
        app._action_pause_impl()
    return None


def _resume_recording_impl(app) -> object:
    """Idempotent resume callback for the shared owner."""
    state = app._current_state()
    if state is state.__class__.PAUSED:
        app._action_pause_impl()
    return None


def _stop_recording_impl(app) -> object:
    """Stop callback for the shared owner."""
    app._cleanup_after_exit_impl(include_ui=True)
    return None


def _discard_recording_impl(app) -> object:
    """Discard callback for the shared owner."""
    app._cleanup_after_exit_impl(include_ui=False, discard=True)
    return None


def _aggregate_sample_rate(app) -> int | None:
    """Return the live aggregate rate used by tee archive writers."""
    handles = (
        app._runtime_capture.resource_view.mic_tap,
        getattr(app._runtime_capture.resource_view.aec, "_handle", None),
    )
    for handle in handles:
        sample_rate = getattr(handle, "sample_rate", None)
        if sample_rate is not None:
            return int(sample_rate)
    return app._tee_sample_rate


def _remember_aggregate_sample_rate(app, resource) -> None:
    """Persist the rate selected by a newly installed aggregate handle."""
    handle = getattr(resource, "_handle", resource)
    sample_rate = getattr(handle, "sample_rate", None)
    if sample_rate is not None:
        app._tee_sample_rate = int(sample_rate)
    device_index = getattr(handle, "device_index", None)
    if device_index is not None:
        app._sys_device_id = int(device_index)
