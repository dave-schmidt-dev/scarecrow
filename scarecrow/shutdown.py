"""Shutdown/cleanup step logic — free functions over a ``ShutdownContext``.

Owns the *bodies* of the ten ``ScarecrowApp._cleanup_*`` steps that
``cleanup_after_exit`` drives in a fixed order during TUI teardown: pausing
timers, and stopping the mic/sys recorders,
flushing any in-flight/final batch transcription, shutting down the batch
executor and the transcriber, and writing the session's closing metrics/
end-header/finalize.

Extracted from ``scarecrow/app.py`` (Phase 5 of the ScarecrowApp
decomposition — see
``~/Documents/Projects/.plans/scarecrow/scarecrowapp-decomposition-2026-07-18.md``
and ``scarecrowapp-decomposition-2026-07-18-tasks.md`` Task 5.2). Behavior-
preserving over Phase 5.1 (``capture.py``, commit ``e2e40e3``): every
function body is a verbatim port of the app.py method it replaces — see each
docstring for the exact origin line ranges. This is the highest-risk
extraction in the decomposition (it is the data-loss/shutdown path), so
nothing here changes ``cleanup_after_exit``'s own orchestration — lock,
idempotency check, discard bookkeeping, the per-step ``try/except
log.exception`` policy, and the step order all stay in
``ScarecrowApp.cleanup_after_exit`` untouched. This module supplies only the
step bodies.

Textual-free (pipeline.py-style free-function module, NOT a stateful
class): ``BatchCoordinator``/``Transcriber``/``Session``/``AudioRecorder``/
``SystemAudioCapture``/Textual's ``Timer`` are imported only
under ``TYPE_CHECKING`` for type hints — this module never touches Textual,
an App, or a reactive. The writer lifecycle remains owned by
``SystemAudioCapture`` and is stopped through its bounded drain path.

Push-per-call DI: every function takes a single ``ShutdownContext`` —
built FRESH per step by ``ScarecrowApp._shutdown_context`` so it always
reflects live state — carrying the read inputs (recorders, session, batch
coordinator, transcriber, timers, elapsed/word-count metrics) and the two
UI callbacks (``show_error``, ``record_transcript``) the step logic needs.
``ShutdownContext`` deliberately has NO field defaults: a missed field must
fail construction loudly rather than silently defaulting (PM-5). Nothing
here reassigns ``self.*``; the app-level thin delegators apply any
post-step reassignment tails themselves.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow.session import resolve_audio_path

if TYPE_CHECKING:
    from textual.timer import Timer

    from scarecrow.aec_capture import EchoCancelledCapture
    from scarecrow.batching import BatchCoordinator
    from scarecrow.recorder import AudioRecorder
    from scarecrow.session import Session
    from scarecrow.sys_audio import SystemAudioCapture
    from scarecrow.transcriber import Transcriber

log = logging.getLogger(__name__)


def _format_elapsed(elapsed: int) -> str:
    """Format elapsed seconds for the terminal shutdown summary."""
    h, remainder = divmod(int(elapsed), 3600)
    m, s = divmod(remainder, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


# Canonical step order (reference only — cleanup_after_exit's own `steps`
# list in app.py, which binds live `self._cleanup_*` methods, remains the
# executable source of truth; this constant is not consumed by it).
CLEANUP_STEP_NAMES: tuple[str, ...] = (
    "pause_timers",
    "stop_recorder",
    "flush_audio",
    "clear_recorder",
    "shutdown_executor",
    "shutdown_transcriber",
    "session_metrics",
    "session_end_header",
    "session_finalize",
    "reset_state",
)


@dataclass(slots=True)
class ShutdownContext:
    """Read inputs + callbacks a single shutdown step needs.

    No field has a default — a missed field must fail construction loudly
    (PM-5) rather than silently defaulting into a half-built context.
    Built fresh per step call by ``ScarecrowApp._shutdown_context`` so it
    always reflects live app state (a step earlier in the same
    ``cleanup_after_exit`` pass may have mutated ``self._audio_recorder``,
    etc.).
    """

    batch: BatchCoordinator
    transcriber: Transcriber | None
    session: Session | None
    audio_recorder: AudioRecorder | None
    sys_capture: SystemAudioCapture | None
    stt_mic_source: AudioRecorder | EchoCancelledCapture | None
    tick_timer: Timer | None
    batch_timer: Timer | None
    elapsed: int
    word_count: int
    include_ui: bool
    show_error: Callable[[str], None]
    record_transcript: Callable[..., None]


def pause_timers(ctx: ShutdownContext) -> None:
    """Pause the tick and batch-countdown timers, if present.

    app.py origin: ``_cleanup_pause_timers`` (2652-2656), behavior-equivalent
    transform of its ``hasattr(self, "_tick_timer")``/``hasattr(self,
    "_batch_timer")`` guards: a timer field that's absent pre-``on_mount``
    (tests that never call ``run_test()``) is supplied as ``None`` by
    ``ScarecrowApp._shutdown_context`` (``getattr(self, "_tick_timer",
    None)``), and a ``None``/absent timer is equally a no-op here.
    """
    if ctx.tick_timer:
        ctx.tick_timer.pause()
    if ctx.batch_timer:
        ctx.batch_timer.pause()


def stop_recorder(ctx: ShutdownContext) -> None:
    """Stop the mic recorder and aggregate-fed sys capture.

    app.py origin: ``_cleanup_stop_recorder``; the caller applies any
    ordinary app-state cleanup after this call returns.
    """
    if ctx.audio_recorder is not None:
        try:
            ctx.audio_recorder.stop()
        except Exception as exc:
            log.exception("Failed to stop audio recorder")
            if ctx.include_ui:
                ctx.show_error(f"Could not stop audio recorder: {exc}")
    if ctx.sys_capture is not None:
        try:
            ctx.sys_capture.stop()
        except Exception:
            log.exception("Failed to stop system audio capture")


def flush_audio(ctx: ShutdownContext) -> None:
    """Wait for in-flight batch workers and flush the final audio buffer.

    app.py origin: ``_cleanup_flush_audio`` (2680-2716), verbatim, including
    the ``except BaseException`` / ``KeyboardInterrupt``-continues handling
    that guards data-loss on Ctrl-C: the caller's ``cleanup_after_exit`` loop
    still runs ``clear_recorder`` regardless, and the per-step
    ``try/except`` there would otherwise let a KeyboardInterrupt escape and
    abort every remaining cleanup step.
    """
    try:
        batch_workers_finished = ctx.batch.shutdown_flush(
            ctx.stt_mic_source, ctx.sys_capture, include_ui=ctx.include_ui
        )
        if not batch_workers_finished:
            log.warning(
                "Skipping final batch flush because a batch worker "
                "is still running after shutdown timeout"
            )
            if ctx.include_ui:
                ctx.show_error(
                    "Batch worker timed out during shutdown; "
                    "skipping final transcript flush."
                )
    except BaseException as exc:
        if isinstance(exc, KeyboardInterrupt):
            log.warning("KeyboardInterrupt during batch flush; continuing cleanup")
        else:
            log.exception("Failed while flushing batch transcription during shutdown")
        if ctx.include_ui and isinstance(exc, Exception):
            ctx.show_error(f"Could not flush final transcript batch: {exc}")


def shutdown_executor(ctx: ShutdownContext) -> None:
    """Shut down the batch executor with a bounded grace period.

    app.py origin: ``_cleanup_shutdown_executor`` (2722-2726), verbatim.
    Cancels queued futures immediately, then gives the running worker a
    bounded grace period to finish. During final shutdown no new executor is
    created, so ``wait=False`` after the grace period is safe.
    """
    ctx.batch.shutdown(wait=True, grace_seconds=10.0)


def shutdown_transcriber(ctx: ShutdownContext) -> None:
    """Shut down the transcriber daemon with a finite timeout.

    app.py origin: ``_cleanup_shutdown_transcriber`` (2728-2736), verbatim.
    """
    if ctx.transcriber is None or not ctx.transcriber.is_ready:
        return
    try:
        ctx.transcriber.shutdown(timeout=5)
    except Exception as exc:
        log.exception("Failed to shut down transcriber")
        if ctx.include_ui:
            ctx.show_error(f"Could not shut down transcriber: {exc}")


def session_metrics(ctx: ShutdownContext) -> None:
    """Append a closing ``session_metrics`` event to the transcript.

    app.py origin: ``_cleanup_session_metrics`` (2738-2748), verbatim.
    """
    if ctx.session is None:
        return
    ctx.session.append_event(
        {
            "type": "session_metrics",
            "elapsed": ctx.elapsed,
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "word_count": ctx.word_count,
        }
    )


def session_end_header(ctx: ShutdownContext) -> None:
    """Write the session's end header.

    app.py origin: ``_cleanup_session_end_header`` (2750-2753), verbatim.
    """
    if ctx.session is None:
        return
    ctx.session.write_end_header()


def finalize_session(ctx: ShutdownContext) -> None:
    """Finalize (close) the session's writers.

    app.py origin: ``_cleanup_session_finalize`` (2755-2765), verbatim minus
    the trailing ``finally: self._session = None`` — the caller
    (``ScarecrowApp._cleanup_session_finalize``) applies that reassignment
    itself, in its own ``finally``, so it runs even if this raises.
    """
    if ctx.session is None:
        return
    try:
        ctx.session.finalize()
    except Exception as exc:
        log.exception("Failed to finalize session")
        if ctx.include_ui:
            ctx.show_error(f"Could not finalize session: {exc}")


def _collect_shutdown_metrics(app) -> str:
    duration = _format_elapsed(app._elapsed)

    lines = [
        f"  Duration:    {duration}",
        f"  Words:       {app._word_count}",
    ]

    if app._runtime_capture.resource_view.session is not None:
        session_dir = app._runtime_capture.resource_view.session.session_dir
        lines.append(f"  Session:     {session_dir}")

        n_seg = app._current_segment
        if n_seg > 1:
            lines.append(f"  Segments:    {n_seg}")

        try:
            for seg in range(1, n_seg + 1):
                label = f" (seg {seg})" if n_seg > 1 else ""
                # Show FLAC if it exists (post-compression), otherwise WAV
                for tag, channel in [
                    ("Mic audio", "mic"),
                    ("Sys audio", "sys"),
                ]:
                    path = resolve_audio_path(session_dir, channel, seg)
                    if path is not None and path.exists():
                        sz = path.stat().st_size / (1024 * 1024)
                        lines.append(f"  {tag}{label}:  {path.name} ({sz:.1f} MB)")
        except (OSError, TypeError):
            pass

        transcript_path = app._runtime_capture.resource_view.session.transcript_path
        if transcript_path.exists():
            size_kb = transcript_path.stat().st_size / 1024
            lines.append(f"  Transcript:  {transcript_path} ({size_kb:.1f} KB)")

    if app._runtime_capture.resource_view.system is not None:
        if app._runtime_capture.resource_view.system.disk_write_failed:
            lines.append(
                "  ⚠ System audio: writer reported a write failure — "
                "check the .wav/.flac for this session."
            )
        elif app._runtime_capture.resource_view.system.frames_dropped > 0:
            lines.append(
                f"  ⚠ System audio: "
                f"{app._runtime_capture.resource_view.system.frames_dropped} "
                "frame(s) were dropped during recording."
            )

    return "\n".join(lines)


def execute_discard_quit(app) -> None:
    """Admit discard teardown, then relocate the closed session on-loop."""
    from scarecrow.capture_lifecycle import OperationKind

    session_dir = (
        app._runtime_capture.resource_view.session.session_dir
        if app._runtime_capture.resource_view.session
        else None
    )
    app._shutdown_summary = _collect_shutdown_metrics(app)
    app._capture_busy = True

    def finish(success: bool, error: BaseException | None = None) -> None:
        if error is not None:
            log.exception("Discard-quit teardown failed", exc_info=error)
        discarded_ok = success
        if success and session_dir is not None and session_dir.exists():
            try:
                discarded_dir = session_dir.parent / ".discarded"
                discarded_dir.mkdir(exist_ok=True)
                dest = discarded_dir / session_dir.name
                session_dir.rename(dest)
                with contextlib.suppress(OSError):
                    (dest / ".active").unlink(missing_ok=True)
            except Exception as exc:
                discarded_ok = False
                log.exception("Failed to move session to .discarded/", exc_info=exc)
                app._set_status(
                    f"Discard failed — session preserved at {session_dir}", error=True
                )
        app._capture_busy = False
        if discarded_ok:
            app._discard_mode = True
            app._completed_session = None
        app.exit()

    def complete(outcome) -> None:
        if outcome.ok:
            app.call_from_thread(finish, True)
        else:
            app.call_from_thread(
                finish,
                False,
                RuntimeError(outcome.error or "discard teardown failed"),
            )

    try:
        app._runtime_owner.dispatch_capture_operation(
            OperationKind.DISCARD_QUIT,
            lambda _token: app._cleanup_after_exit_impl(include_ui=False, discard=True),
            operation_id=f"discard-quit-{time.monotonic_ns()}",
            deadline=30.0,
            on_complete=complete,
        )
    except Exception as exc:
        finish(False, exc)


def _cleanup_after_exit_impl(
    app, *, include_ui: bool = False, discard: bool = False
) -> None:
    with app._shutdown_lock:
        state_type = app._current_state().__class__
        has_recording_state = app._current_state() in (
            state_type.RECORDING,
            state_type.PAUSED,
        )
        has_open_resources = (
            has_recording_state
            or app._runtime_capture.resource_view.mic is not None
            or app._runtime_capture.resource_view.session is not None
            or app._batch.snapshot.pending_count
        )
        has_active_transcriber = (
            app._transcriber is not None and app._transcriber.is_ready
        )
        needs_cleanup = has_open_resources or has_active_transcriber
        if not needs_cleanup:
            return

        # Capture session reference before any step can clear _session.
        if app._runtime_capture.resource_view.session is not None:
            app._completed_session = app._runtime_capture.resource_view.session

        # When discarding, prevent in-flight batch callbacks from
        # writing to a session we're about to move.
        if discard:
            app._batch.set_ignore_results(True)

        # Steps skipped when discarding (data we're about to throw away).
        skip_on_discard = frozenset(
            {"flush_audio", "session_metrics", "session_end_header"}
        )

        steps = [
            ("pause_timers", lambda: cleanup_pause_timers(app)),
            ("stop_recorder", lambda: cleanup_stop_recorder(app, include_ui)),
            ("flush_audio", lambda: cleanup_flush_audio(app, include_ui)),
            ("clear_recorder", lambda: cleanup_clear_recorder(app)),
            ("shutdown_executor", lambda: cleanup_shutdown_executor(app)),
            (
                "shutdown_transcriber",
                lambda: cleanup_shutdown_transcriber(app, include_ui),
            ),
            ("session_metrics", lambda: cleanup_session_metrics(app)),
            ("session_end_header", lambda: cleanup_session_end_header(app)),
            (
                "session_finalize",
                lambda: cleanup_session_finalize(app, include_ui),
            ),
            ("reset_state", lambda: cleanup_reset_state(app)),
        ]
        for name, step in steps:
            if discard and name in skip_on_discard:
                continue
            try:
                step()
            except Exception:
                log.exception("Cleanup step %s failed", name)


def _cleanup_pause_timers(app) -> None:
    pause_timers(_shutdown_context(app, include_ui=False))


def cleanup_stop_recorder(app, include_ui: bool) -> None:
    stop_recorder(_shutdown_context(app, include_ui))


def cleanup_flush_audio(app, include_ui: bool) -> None:
    """Wait for in-flight batch workers and flush the final audio buffer.

    Catches BaseException so that KeyboardInterrupt during flush does not
    abort the remaining cleanup steps — the finally clause in the caller's
    loop still clears _audio_recorder via _cleanup_clear_recorder.
    """
    flush_audio(_shutdown_context(app, include_ui))


def _cleanup_clear_recorder(app) -> None:
    view = app._runtime_capture.resource_view
    if view.aec is not None:
        with contextlib.suppress(Exception):
            view.aec.stop()
    app._runtime_capture.update_resources(aec=None, mic=None, system=None)


def _cleanup_shutdown_executor(app) -> None:
    # Cancel queued futures immediately, then give the running worker a
    # bounded grace period to finish. During final shutdown no new
    # executor is created, so wait=False after the grace period is safe.
    shutdown_executor(_shutdown_context(app, include_ui=False))


def cleanup_shutdown_transcriber(app, include_ui: bool) -> None:
    shutdown_transcriber(_shutdown_context(app, include_ui))


def _cleanup_session_metrics(app) -> None:
    session_metrics(_shutdown_context(app, include_ui=False))


def _cleanup_session_end_header(app) -> None:
    session_end_header(_shutdown_context(app, include_ui=False))


def cleanup_session_finalize(app, include_ui: bool) -> None:
    try:
        finalize_session(_shutdown_context(app, include_ui))
    finally:
        app._runtime_capture.update_resources(session=None)


def _cleanup_reset_state(app) -> None:
    try:
        app.state = app._current_state().__class__.IDLE
    except Exception:
        app._reactive_state = app._current_state().__class__.IDLE


# Public adapter names used by ScarecrowApp.  The implementation functions
# retain their private names because they are lifecycle steps, while this
# explicit export keeps the shutdown seam discoverable and avoids attaching
# methods to the app dynamically.
collect_shutdown_metrics = _collect_shutdown_metrics
cleanup_after_exit_impl = _cleanup_after_exit_impl
cleanup_pause_timers = _cleanup_pause_timers
cleanup_stop_recorder = cleanup_stop_recorder
cleanup_flush_audio = cleanup_flush_audio
cleanup_clear_recorder = _cleanup_clear_recorder
cleanup_shutdown_executor = _cleanup_shutdown_executor
cleanup_shutdown_transcriber = cleanup_shutdown_transcriber
cleanup_session_metrics = _cleanup_session_metrics
cleanup_session_end_header = _cleanup_session_end_header
cleanup_session_finalize = cleanup_session_finalize
cleanup_reset_state = _cleanup_reset_state


def post_exit_cleanup(app) -> None:
    """Phase 2 cleanup: compression and summarization. Runs after TUI exit.

    Compatibility façade for the extracted finalized-artifact pipeline.

    Capture teardown has already durably closed the writers. The pipeline
    owns the pending rename, compression/diarization/summary sequence, and
    final ``.active`` release; this method only supplies the app's current
    session/configuration and receives the resulting summary path.
    """
    session = app._completed_session
    if session is None:
        return
    from scarecrow.pipeline import (
        FinalizedArtifact,
        run_finalized_artifact_pipeline,
    )

    run_finalized_artifact_pipeline(
        FinalizedArtifact(
            session=session,
            n_segments=app._current_segment,
            sys_audio_enabled=app._sys_audio_enabled,
            skip_summary=app._skip_summary,
            obsidian_dir=app._cfg.OBSIDIAN_VAULT_DIR,
        ),
        summary_sink=app._set_summary_path,
    )


def _shutdown_context(app, include_ui: bool) -> ShutdownContext:
    """Build a fresh ``ShutdownContext`` snapshot of live state.

    Built fresh on every call (rather than cached) so each cleanup step
    sees whatever an earlier step in the same ``cleanup_after_exit`` pass
    already mutated (e.g. ``stop_recorder`` runs before ``flush_audio``
    but doesn't clear ``_audio_recorder`` itself — ``clear_recorder``
    does, later in the same pass).
    """
    return ShutdownContext(
        batch=app._batch,
        transcriber=app._transcriber,
        session=app._runtime_capture.resource_view.session,
        audio_recorder=app._runtime_capture.resource_view.mic,
        sys_capture=app._runtime_capture.resource_view.system,
        stt_mic_source=app._stt_mic_source(),
        tick_timer=getattr(app, "_tick_timer", None),
        batch_timer=getattr(app, "_batch_timer", None),
        elapsed=app._elapsed,
        word_count=app._word_count,
        include_ui=include_ui,
        show_error=app._show_error,
        record_transcript=app._record_transcript,
    )


def _pending_batch_marker_path(app) -> Path:
    """Path to the app-level ``.pending_batch`` sentinel.

    See ``_PENDING_BATCH_MARKER_NAME`` for why this lives at
    ``DEFAULT_RECORDINGS_DIR`` rather than inside a session directory.
    """
    return app._cfg.DEFAULT_RECORDINGS_DIR / app._PENDING_BATCH_MARKER_NAME


def _count_pending_batch_futures(app) -> int:
    """Count still-in-flight batch transcription futures.

    Uses the immutable ``BatchCoordinator.snapshot`` rather than reaping:
    ``reap()`` calls ``app._bindings.on_warning(...)`` for any future
    that raised, and at ``on_unmount`` time the UI it would try to reach
    is already torn down (see ``on_unmount`` below) — an unguarded
    ``on_warning()`` call there is a real crash risk mid-teardown, not a
    theoretical one.
    """
    return app._batch.snapshot.active_count


def _check_pending_batch_marker(app) -> None:
    """Read and clear a ``.pending_batch`` sentinel left by a prior
    run's ``on_unmount()`` (see ``_PENDING_BATCH_MARKER_NAME``), and
    surface it via a toast notification — the tier-1 UI path that
    on_unmount itself can't reach because the widget tree is already
    torn down by the time it runs.
    """
    marker_path = app._pending_batch_marker_path()
    try:
        raw = marker_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    except OSError:
        log.exception("Failed to read pending-batch marker %s", marker_path)
        return
    with contextlib.suppress(OSError):
        marker_path.unlink()
    try:
        pending_count = int(json.loads(raw)["pending_count"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        log.warning("Malformed pending-batch marker %s: %r", marker_path, raw)
        return
    noun = "recording" if pending_count == 1 else "recordings"
    verb = "was" if pending_count == 1 else "were"
    app.notify(
        f"{pending_count} {noun} {verb} pending when you last quit",
        severity="warning",
        timeout=8,
    )
