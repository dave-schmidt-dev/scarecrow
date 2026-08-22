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
``ScarecrowApp.cleanup_after_exit`` untouched.

Phase 7.4 added the *phase 2* (post-TUI-exit) half: ``collect_metrics``,
``run_post_exit`` and its ``_run_pipeline`` body, ported from app.py's
``_collect_shutdown_metrics`` / ``post_exit_cleanup`` /
``_run_post_exit_pipeline``. These are not cleanup steps and are not driven
by that orchestrator — they run after the app has exited, with the terminal
free, which is why they report progress with plain ``print``.

``cleanup_after_exit`` itself deliberately did NOT move with them. It is not
a body but a policy holder: it takes ``_shutdown_lock``, decides
``needs_cleanup`` from live app state, captures ``_completed_session``, and
binds the ten ``self._cleanup_*`` methods — which reassign app slots
(``_audio_recorder``, ``_sys_capture``, ``_session``) as their tails. Moving
it would mean either handing this module a mutable app reference or having
app.py build the step list and pass it back down, and neither is worth the
risk on the data-loss path. Its two policies are pinned from the outside
instead, by ``tests/test_app_shutdown.py`` (continue-on-step-failure, and
the discard skip set + early ``ignore_results``), so they stay checked
wherever that orchestrator eventually lives.

Textual-free (pipeline.py-style free-function module, NOT a stateful
class): ``BatchCoordinator``/``Transcriber``/``Session``/``AudioRecorder``/
``SystemAudioCapture``/Textual's ``Timer`` are imported only
under ``TYPE_CHECKING`` for type hints — this module never touches Textual,
an App, or a reactive. The writer lifecycle remains owned by
``SystemAudioCapture`` and is stopped through its bounded drain path.

Push-per-call DI: every function takes a single ``ShutdownContext`` —
built FRESH per step by ``ScarecrowApp._shutdown_context`` so it always
reflects live state — carrying the read inputs (recorders, session, batch
coordinator, transcriber, timers, elapsed/word-count/segment metrics) and
the callbacks (``show_error``, ``record_transcript``, ``format_elapsed``)
the step logic needs. ``format_elapsed`` is injected rather than imported
because app.py owns that helper and also uses it for the live TUI clock;
importing it here would invert the app.py -> shutdown.py dependency.
``ShutdownContext`` deliberately has NO field defaults: a missed field must
fail construction loudly rather than silently defaulting (PM-5). Nothing
here reassigns ``self.*``; the app-level thin delegators apply any
post-step reassignment tails themselves.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from scarecrow.session import (
    PHASE_COMPRESS,
    PHASE_DIARIZE,
    PHASE_REVIEW,
    PHASE_SUMMARIZE,
    resolve_audio_path,
)

if TYPE_CHECKING:
    from pathlib import Path

    from textual.timer import Timer

    from scarecrow.aec_capture import EchoCancelledCapture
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


@dataclass(frozen=True, slots=True)
class CaptureHealth:
    """The two INV-6 counters, detached from the capture object.

    ``_cleanup_clear_recorder`` drops the live ``SystemAudioCapture`` during
    phase 1, but the shutdown summary is collected *again* afterwards (see
    ``__main__.py``, after phase 2, "so FLAC sizes are shown") and INV-6
    requires that reprint still surface dropped frames. A real
    ``SystemAudioCapture`` conforms to this shape structurally, so the live
    object is used as-is while it exists and only the teardown path has to
    snapshot.
    """

    frames_dropped: int
    disk_write_failed: bool

    @classmethod
    def of(cls, capture: SystemAudioCapture | None) -> CaptureHealth | None:
        """Snapshot ``capture``'s counters, or ``None`` if there is none."""
        if capture is None:
            return None
        return cls(
            frames_dropped=capture.frames_dropped,
            disk_write_failed=capture.disk_write_failed,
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
    capture_health: CaptureHealth | None
    stt_mic_source: AudioRecorder | EchoCancelledCapture | None
    tick_timer: Timer | None
    batch_timer: Timer | None
    elapsed: int
    word_count: int
    current_segment: int
    include_ui: bool
    show_error: Callable[[str], None]
    record_transcript: Callable[..., None]
    format_elapsed: Callable[[int], str]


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


# ---------------------------------------------------------------------------
# Phase 2 (post-exit): metrics, and the compress/diarize/summarize pipeline.
#
# These run AFTER the TUI has exited, so the terminal is free and progress is
# reported with plain ``print``. They are not ``cleanup_after_exit`` steps —
# that orchestrator, its lock and its discard bookkeeping stay in app.py (see
# the module docstring).
# ---------------------------------------------------------------------------


def collect_metrics(ctx: ShutdownContext) -> str:
    """Build the multi-line session summary printed after the TUI exits.

    app.py origin: ``_collect_shutdown_metrics`` (3922-3968), verbatim apart
    from reading its inputs off ``ctx`` instead of ``self``. Pure read — it
    stats files and formats strings, and reassigns nothing.

    ``format_elapsed`` arrives as a ``ctx`` callback rather than an import
    because the same ``HH:MM:SS`` helper also backs the live TUI clock in
    app.py, and this module stays Textual-free: importing it directly would
    make shutdown.py depend on app.py, which already imports shutdown.

    The ``except (OSError, TypeError)`` around the per-segment stat loop is
    deliberately broad and silent: a missing or half-renamed audio file must
    cost the summary a line, never abort the summary (and with it the
    dropped-frame warnings below, which INV-6 requires be surfaced).
    """
    lines = [
        f"  Duration:    {ctx.format_elapsed(ctx.elapsed)}",
        f"  Words:       {ctx.word_count}",
    ]

    if ctx.session is not None:
        session_dir = ctx.session.session_dir
        lines.append(f"  Session:     {session_dir}")

        n_seg = ctx.current_segment
        if n_seg > 1:
            lines.append(f"  Segments:    {n_seg}")

        try:
            for seg in range(1, n_seg + 1):
                label = f" (seg {seg})" if n_seg > 1 else ""
                # Show FLAC if it exists (post-compression), otherwise WAV
                for tag, channel in [("Mic audio", "mic"), ("Sys audio", "sys")]:
                    path = resolve_audio_path(session_dir, channel, seg)
                    if path is not None and path.exists():
                        sz = path.stat().st_size / (1024 * 1024)
                        lines.append(f"  {tag}{label}:  {path.name} ({sz:.1f} MB)")
        except (OSError, TypeError):
            pass

        transcript_path = ctx.session.transcript_path
        if transcript_path.exists():
            size_kb = transcript_path.stat().st_size / 1024
            lines.append(f"  Transcript:  {transcript_path} ({size_kb:.1f} KB)")

    if ctx.capture_health is not None:
        if ctx.capture_health.disk_write_failed:
            lines.append(
                "  ⚠ System audio: writer reported a write failure — "
                "check the .wav/.flac for this session."
            )
        elif ctx.capture_health.frames_dropped > 0:
            lines.append(
                f"  ⚠ System audio: {ctx.capture_health.frames_dropped} "
                "frame(s) were dropped during recording."
            )

    return "\n".join(lines)


def run_post_exit(
    session: Session,
    *,
    n_segments: int,
    sys_audio_enabled: bool,
    skip_summary: bool,
    obsidian_dir: Path | None,
    set_summary_path: Callable[[Path], None],
) -> None:
    """Phase 2 cleanup: compression and summarization. Runs after TUI exit.

    app.py origin: ``post_exit_cleanup`` (4044-4077). The caller supplies an
    already-non-``None`` session — the ``_completed_session is None`` early
    return stays in the app, since that slot is app state.

    INV-5: this is the single point that releases the session's ``.active``
    liveness marker (via ``session.release_active_marker()`` in the
    ``finally``) — phase-1 ``finalize()`` deliberately leaves it in place so
    ``scripts/cleanup.py`` / ``scripts/report.py`` keep treating the session
    as live for the whole duration of this call, success or failure. The
    ``finally`` and the body it guards moved together and stay in the same
    function, so no exception path can return without releasing.

    Also applies any pending ``/mn`` rename (``session.finalize_rename()``)
    before the pipeline runs — writers are durably closed by now (phase-1
    ``stop_recorder`` already ran), so the directory move is safe, and it
    happens before ``release_active_marker()`` so external tools still see a
    live ``.active`` marker for the whole move (INV-5). Doing this first
    means compress/diarize/summarize/Obsidian all see the final, renamed
    directory.
    """
    try:
        session.finalize_rename()
        _run_pipeline(
            session,
            n_segments=n_segments,
            sys_audio_enabled=sys_audio_enabled,
            skip_summary=skip_summary,
            obsidian_dir=obsidian_dir,
            set_summary_path=set_summary_path,
        )
    finally:
        session.release_active_marker()


def _run_pipeline(
    session: Session,
    *,
    n_segments: int,
    sys_audio_enabled: bool,
    skip_summary: bool,
    obsidian_dir: Path | None,
    set_summary_path: Callable[[Path], None],
) -> None:
    """Body of ``run_post_exit`` — see that function for the marker contract
    this relies on.

    app.py origin: ``_run_post_exit_pipeline`` (4079-4260), verbatim apart
    from reading config off parameters instead of ``self``. The one write it
    performed (``self._summary_path``) is now the ``set_summary_path``
    callback, called at exactly the two points the original assigned, so the
    app-visible timing is unchanged: once inside ``_regenerate_summary``
    during review, and once after the pipeline returns a summary path.
    """
    session_dir = session.session_dir
    pipeline_t0 = time.monotonic()

    def _print_progress(msg: str) -> None:
        print(f"  {msg}", flush=True)

    def _compress() -> None:
        session.stamp_active_phase(PHASE_COMPRESS)
        for seg in range(1, n_segments + 1):
            label = f" (seg {seg})" if n_segments > 1 else ""
            print(f"  Compressing audio{label}…", flush=True)
            try:
                mic_wav = session.audio_path_for_segment(seg)
                result = session.compress_audio_segment(seg)
                if result is None:
                    # compress_audio_segment() renames an incomplete WAV
                    # to .partial before returning None, so the original
                    # mic_wav path no longer exists in that case — check
                    # for .partial too, or the warning silently vanishes
                    # (the Bug 1 failure mode: a cleanly-renamed session
                    # loses its raw-audio warning because the wav named
                    # here got moved out from under the .exists() check).
                    mic_partial = mic_wav.with_name(mic_wav.name + ".partial")
                    raw_name = (
                        mic_partial.name if mic_partial.exists() else mic_wav.name
                    )
                    print(
                        f"  ⚠ Audio compression failed{label} — raw recording "
                        f"preserved as {raw_name}",
                        flush=True,
                    )
            except Exception:
                log.exception("Failed to compress audio segment %d", seg)

            if sys_audio_enabled:
                print(f"  Compressing system audio{label}…", flush=True)
                try:
                    sys_wav = session.audio_sys_path_for_segment(seg)
                    sys_result = session.compress_sys_audio_segment(seg)
                    if sys_result is None:
                        sys_partial = sys_wav.with_name(sys_wav.name + ".partial")
                        raw_name = (
                            sys_partial.name if sys_partial.exists() else sys_wav.name
                        )
                        print(
                            f"  ⚠ System-audio compression failed{label} — raw "
                            f"recording preserved as {raw_name}",
                            flush=True,
                        )
                except Exception:
                    log.exception("Failed to compress sys audio segment %d", seg)

    def _diarize() -> tuple[bool, list[dict], float]:
        session.stamp_active_phase(PHASE_DIARIZE)
        diar_t0 = time.monotonic()
        diar_events: list[dict] = []
        diar_ran = False
        try:
            from scarecrow.diarizer import (
                diarize_session,
            )
            from scarecrow.diarizer import (
                read_events as _diar_read_events,
            )

            transcript_path = session_dir / "transcript.jsonl"
            if transcript_path.exists():
                diar_events = _diar_read_events(transcript_path)
                diar_ran = diarize_session(
                    session_dir,
                    n_segments,
                    diar_events,
                    sys_audio_enabled=sys_audio_enabled,
                    progress_callback=_print_progress,
                )
        except Exception:
            log.exception("Diarization failed; summarizing without speaker labels")
            print(
                "  ⚠ Diarization failed — summary will lack speaker labels "
                "(details in debug.log).",
                flush=True,
            )
        return diar_ran, diar_events, time.monotonic() - diar_t0

    def _speaker_review(diar_events: list[dict]) -> None:
        try:
            from scarecrow.speaker_review import prompt_for_speaker_review

            prompt_for_speaker_review(session_dir, n_segments, diar_events)
        except Exception:
            log.exception("Speaker review prompt failed; continuing")

    def _summarize() -> Path | None:
        session.stamp_active_phase(PHASE_SUMMARIZE)
        try:
            from scarecrow.summarizer import summarize_session_segments

            return summarize_session_segments(
                session_dir,
                n_segments,
                obsidian_dir=obsidian_dir,
                progress_callback=_print_progress,
            )
        except Exception:
            log.exception("Failed to generate summary")
            print(
                "  ⚠ Summary generation failed (details in debug.log) — "
                "transcript and audio are intact.",
                flush=True,
            )
            return None

    def _regenerate_summary(rounds: list[str] | None = None) -> Path | None:
        _print_progress("Applying targeted edits…")
        from scarecrow.summarizer import apply_targeted_edits

        regenerated = apply_targeted_edits(
            session_dir,
            rounds or [],
            obsidian_dir=obsidian_dir,
            progress_callback=_print_progress,
        )
        if regenerated:
            set_summary_path(regenerated)
        return regenerated

    def _review(result: Path) -> Path | None:
        session.stamp_active_phase(PHASE_REVIEW)
        # Mirrors the old inline nested try/except: a failure here keeps
        # the already-generated summary (log only — no terminal print,
        # matching the pre-refactor "keeping generated summary" comment).
        try:
            from scarecrow.pipeline import run_summary_task_review

            updated, _manual_edit, _tasks_rewritten = run_summary_task_review(
                session_dir,
                result,
                regenerate_fn=_regenerate_summary,
                obsidian_dir=obsidian_dir,
                progress_callback=_print_progress,
                should_continue_review=None,  # single pass — fork (a)
            )
            return updated
        except Exception:
            log.exception("Post-summary review failed; keeping generated summary")
            return None

    from scarecrow.pipeline import run_post_session_pipeline

    post_result = run_post_session_pipeline(
        session_dir,
        progress_callback=_print_progress,
        compress_fn=_compress,
        skip_summary=skip_summary,
        diarize_fn=_diarize,
        speaker_review_hook=_speaker_review,
        summarize_fn=_summarize,
        review_fn=_review,
    )

    if post_result.skipped:
        return

    if post_result.summary_path:
        log.info("Summary: %s", post_result.summary_path)
        set_summary_path(post_result.summary_path)

    pipeline_elapsed = time.monotonic() - pipeline_t0
    _print_progress(
        f"Post-processing complete — "
        f"diarize: {post_result.diar_elapsed:.1f}s, "
        f"summarize: {post_result.summ_elapsed:.1f}s, "
        f"total: {pipeline_elapsed:.1f}s"
    )
