"""
Quit/discard-quit actions, deferred-quit timer, and the cleanup-after-exit/post-exit-
pipeline shutdown path.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow import (
    shutdown,
)
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import (
    CommandName,
    RuntimeCommand,
    RuntimeState,
)
from scarecrow.session import (
    PHASE_COMPRESS,
    PHASE_DIARIZE,
    PHASE_REVIEW,
    PHASE_SUMMARIZE,
)

from . import state

if TYPE_CHECKING:
    from scarecrow.session import Session


class ExitFlowMixin:
    """
    Quit/discard-quit actions, deferred-quit timer, and the cleanup-after-exit/post-
    exit-pipeline shutdown path.
    """

    def action_quit(self) -> None:
        state.log.info("action_quit triggered (ctrl+q)")
        self._shutdown_summary = shutdown._collect_shutdown_metrics(self)
        self._set_status("Shutting down…")
        # A.1a: bump generation at quit INTENT — the instant the 0.3s
        # teardown timer is armed, not inside _deferred_quit after the
        # delay — so an in-flight rebuild worker whose _done fires during
        # that window is neutralized (its snapshot no longer matches).
        self._lifecycle_epoch += 1
        self.set_timer(0.3, self._deferred_quit)

    def action_quick_quit(self) -> None:
        state.log.info("action_quick_quit triggered (ctrl+shift+q)")
        self._skip_summary = True
        self._shutdown_summary = shutdown._collect_shutdown_metrics(self)
        self._set_status("Shutting down (no summary)…")
        # A.1a: bump at quit intent (see action_quit).
        self._lifecycle_epoch += 1
        self.set_timer(0.3, self._deferred_quit)

    def action_discard_quit(self) -> None:
        if not self._awaiting_discard_confirm:
            self._awaiting_discard_confirm = True
            self._set_status(
                "Discard? Ctrl+Shift+D again to confirm",
                error=True,
            )
            self._discard_confirm_timer = self.set_timer(
                3.0, self._cancel_discard_confirm
            )
            return
        # Confirmed — execute discard
        self._awaiting_discard_confirm = False
        self._discard_confirm_timer.stop()
        shutdown.execute_discard_quit(self)

    def _cancel_discard_confirm(self) -> None:
        self._awaiting_discard_confirm = False
        self._set_status("")

    def _deferred_quit(self) -> None:
        if hasattr(self, "_discard_confirm_timer"):
            self._discard_confirm_timer.stop()
        # Exit TUI immediately — Phase 1 cleanup (flush audio, shutdown
        # executor, finalize session) runs in __main__.py's finally block
        # where the terminal is available for progress output.  The old code
        # called _stop_recording() here, which blocked the Textual event loop
        # and left the TUI painted on screen with "Shutting down…" forever
        # when a batch worker was slow to finish.
        self.exit()

    def _stop_recording(self) -> None:
        """Route explicit TUI stop through the shared runtime owner."""
        if self._runtime_owner.state not in {
            RuntimeState.RECORDING,
            RuntimeState.PAUSED,
        }:
            self.cleanup_after_exit(include_ui=True)
            return
        response = self._runtime_owner.dispatch(RuntimeCommand(CommandName.STOP))
        if not response.ok:
            self._show_error(response.error or "Could not stop recording.")

    def cleanup_after_exit(
        self, *, include_ui: bool = False, discard: bool = False
    ) -> None:
        """Close capture through the shared terminal lifecycle operation."""
        if getattr(self, "_cleanup_in_progress", False):
            self._cleanup_after_exit_impl(include_ui=include_ui, discard=discard)
            return
        self._cleanup_in_progress = True
        try:
            handle = self._runtime_owner.dispatch_capture_operation(
                OperationKind.CLEANUP_AFTER_EXIT,
                lambda _token: self._cleanup_after_exit_impl(
                    include_ui=include_ui, discard=discard
                ),
                operation_id="tui-cleanup-after-exit",
                deadline=30.0,
            )
            outcome = handle.wait(35.0)
            if not outcome.ok:
                raise RuntimeError(outcome.error or "capture cleanup failed")
        finally:
            self._cleanup_in_progress = False

    def _cleanup_after_exit_impl(
        self, *, include_ui: bool = False, discard: bool = False
    ) -> None:
        return shutdown._cleanup_after_exit_impl(
            self, include_ui=include_ui, discard=discard
        )

    def dispatch_terminal_shutdown(self) -> None:
        """Submit normal process-exit cleanup through the lifecycle owner."""
        self.cleanup_after_exit()

    def post_exit_cleanup(self) -> None:
        """Phase 2 cleanup: compression and summarization. Runs after TUI exit.

        Delegates the shared compress -> diarize -> speaker review ->
        summarize -> review sequence to
        ``scarecrow.pipeline.run_post_session_pipeline``. The live-only
        pieces (audio compression, and the post-diarization
        ``prompt_for_speaker_review`` prompt) are passed as hooks — see
        ``scarecrow/pipeline.py``'s module docstring for the full fork
        rationale (this is fork (b): reprocess never runs speaker review).

        INV-5: this is the single point that releases the session's
        ``.active`` liveness marker (via ``session.release_active_marker()``
        in the ``finally``) — phase-1 ``finalize()`` deliberately leaves it
        in place so ``scripts/cleanup.py`` / ``scripts/report.py`` keep
        treating the session as live for the whole duration of this method,
        success or failure.

        Also applies any pending ``/mn`` rename (``session.finalize_rename()``)
        before the pipeline runs — writers are durably closed by now (phase-1
        ``_cleanup_stop_recorder`` already ran), so the directory move is
        safe, and it happens before ``release_active_marker()`` so external
        tools still see a live ``.active`` marker for the whole move (INV-5).
        Doing this first means compress/diarize/summarize/Obsidian all see
        the final, renamed directory.
        """
        session = self._completed_session
        if session is None:
            return
        try:
            session.finalize_rename()
            self._run_post_exit_pipeline(session)
        finally:
            session.release_active_marker()

    def _run_post_exit_pipeline(self, session: Session) -> None:
        """Body of ``post_exit_cleanup`` — see that method for the marker
        contract this relies on.
        """
        session_dir = session.session_dir
        n_segments = self._current_segment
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
                    state.log.exception("Failed to compress audio segment %d", seg)

                if self._sys_audio_enabled:
                    print(f"  Compressing system audio{label}…", flush=True)
                    try:
                        sys_wav = session.audio_sys_path_for_segment(seg)
                        sys_result = session.compress_sys_audio_segment(seg)
                        if sys_result is None:
                            sys_partial = sys_wav.with_name(sys_wav.name + ".partial")
                            raw_name = (
                                sys_partial.name
                                if sys_partial.exists()
                                else sys_wav.name
                            )
                            print(
                                f"  ⚠ System-audio compression failed{label} — raw "
                                f"recording preserved as {raw_name}",
                                flush=True,
                            )
                    except Exception:
                        state.log.exception(
                            "Failed to compress sys audio segment %d", seg
                        )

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
                        sys_audio_enabled=self._sys_audio_enabled,
                        progress_callback=_print_progress,
                    )
            except Exception:
                state.log.exception(
                    "Diarization failed; summarizing without speaker labels"
                )
                print(
                    "  ⚠ Diarization failed — summary will lack speaker labels "
                    "(details in .logs/scarecrow.log).",
                    flush=True,
                )
            return diar_ran, diar_events, time.monotonic() - diar_t0

        def _speaker_review(diar_events: list[dict]) -> None:
            try:
                from scarecrow.speaker_review import prompt_for_speaker_review

                prompt_for_speaker_review(session_dir, n_segments, diar_events)
            except Exception:
                state.log.exception("Speaker review prompt failed; continuing")

        def _summarize() -> Path | None:
            session.stamp_active_phase(PHASE_SUMMARIZE)
            try:
                from scarecrow.summarizer import summarize_session_segments

                return summarize_session_segments(
                    session_dir,
                    n_segments,
                    obsidian_dir=self._cfg.OBSIDIAN_VAULT_DIR,
                    progress_callback=_print_progress,
                )
            except Exception:
                state.log.exception("Failed to generate summary")
                print(
                    "  ⚠ Summary generation failed (details in .logs/scarecrow.log) — "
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
                obsidian_dir=self._cfg.OBSIDIAN_VAULT_DIR,
                progress_callback=_print_progress,
            )
            if regenerated:
                self._summary_path = regenerated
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
                    obsidian_dir=self._cfg.OBSIDIAN_VAULT_DIR,
                    progress_callback=_print_progress,
                    should_continue_review=None,  # single pass — fork (a)
                )
                return updated
            except Exception:
                state.log.exception(
                    "Post-summary review failed; keeping generated summary"
                )
                return None

        from scarecrow.pipeline import run_post_session_pipeline

        post_result = run_post_session_pipeline(
            session_dir,
            progress_callback=_print_progress,
            compress_fn=_compress,
            skip_summary=self._skip_summary,
            diarize_fn=_diarize,
            speaker_review_hook=_speaker_review,
            summarize_fn=_summarize,
            review_fn=_review,
        )

        if post_result.skipped:
            return

        if post_result.summary_path:
            state.log.info("Summary: %s", post_result.summary_path)
            self._summary_path = post_result.summary_path

        pipeline_elapsed = time.monotonic() - pipeline_t0
        _print_progress(
            f"Post-processing complete — "
            f"diarize: {post_result.diar_elapsed:.1f}s, "
            f"summarize: {post_result.summ_elapsed:.1f}s, "
            f"total: {pipeline_elapsed:.1f}s"
        )
