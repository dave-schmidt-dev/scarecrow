"""Shutdown/cleanup step logic — free functions over a ``ShutdownContext``.

Owns the *bodies* of the ten ``ScarecrowApp._cleanup_*`` steps that
``cleanup_after_exit`` drives in a fixed order during TUI teardown: pausing
timers, stopping the mic/sys recorders and destroying the Process Tap,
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
``SystemAudioCapture``/``TapHandle``/Textual's ``Timer`` are imported only
under ``TYPE_CHECKING`` for type hints — this module never touches Textual,
an App, or a reactive. ``scarecrow.audio_tap.destroy_system_tap`` is
imported at call time inside ``stop_recorder`` (matching the original
method's own local import, and letting tests patch
``scarecrow.audio_tap.destroy_system_tap`` unchanged).

Push-per-call DI: every function takes a single ``ShutdownContext`` —
built FRESH per step by ``ScarecrowApp._shutdown_context`` so it always
reflects live state — carrying the read inputs (recorders, session, batch
coordinator, transcriber, timers, elapsed/word-count metrics) and the two
UI callbacks (``show_error``, ``record_transcript``) the step logic needs.
``ShutdownContext`` deliberately has NO field defaults: a missed field must
fail construction loudly rather than silently defaulting (PM-5). Nothing
here reassigns ``self.*`` — the app-level thin delegators apply the trivial
post-step reassignment tail (e.g. ``self._tap_handle = None``,
``self._session = None``) themselves; see each function's docstring for
which app.py assignment(s), if any, the caller must still apply.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from textual.timer import Timer

    from scarecrow.aec_capture import EchoCancelledCapture
    from scarecrow.audio_tap import TapHandle
    from scarecrow.batching import BatchCoordinator
    from scarecrow.recorder import AudioRecorder
    from scarecrow.session import Session
    from scarecrow.sys_audio import SystemAudioCapture
    from scarecrow.transcriber import Transcriber

log = logging.getLogger(__name__)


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
    tap_handle: TapHandle | None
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
    """Stop the mic recorder and sys capture, then destroy the Process Tap.

    app.py origin: ``_cleanup_stop_recorder`` (2658-2678), verbatim except
    the trailing ``self._tap_handle = None`` — the caller (``ScarecrowApp.
    _cleanup_stop_recorder``) applies that reassignment itself after this
    call returns.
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
    if ctx.tap_handle is not None:
        try:
            from scarecrow.audio_tap import destroy_system_tap

            destroy_system_tap(ctx.tap_handle)
        except Exception:
            log.exception("Failed to destroy system audio tap")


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
        ctx.batch.set_ignore_results(True)
        batch_workers_finished, captured = ctx.batch.wait_for_workers()
        for text, source, elapsed in captured:
            ctx.record_transcript(
                text, elapsed, include_ui=ctx.include_ui, source=source
            )
        if batch_workers_finished:
            ctx.batch.flush_final(
                ctx.stt_mic_source, ctx.sys_capture, include_ui=ctx.include_ui
            )
        else:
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
