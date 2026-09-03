"""Shared post-session processing pipeline.

Two callers run the same post-session sequence after a recording session's
raw audio/transcript exist on disk:

- ``scarecrow.app.ScarecrowApp.post_exit_cleanup`` — the LIVE path, run once
  after the TUI exits (compression always happens here; diarization and
  summarization are skipped on a quick quit).
- ``scarecrow.__main__._cmd_reprocess`` (and its review step,
  ``_review_reprocessed_summary``) — the REPROCESS path, run from the
  ``scarecrow reprocess`` CLI subcommand against an already-recorded session
  (no compression step — the session's audio is already on disk from a
  prior live run, compressed or not).

Both callers perform the identical ORDERED sequence::

    [compress] -> diarize -> [speaker review] -> summarize -> [review+render]

``run_post_session_pipeline`` is that one sequence. Each step is injected as
a hook so callers keep their own step implementations (including their own
error-handling policy — see below) instead of duplicating the sequence
itself. A hook of ``None`` means "this caller doesn't perform this step" —
the step is skipped entirely, not run with a default.

Fork resolution
----------------
Reading both callers' pre-refactor code turned up exactly two points where
the two paths genuinely diverge in what they DO (not just how they're
wired), both called out explicitly here per the task:

(a) Reprocess's accept/re-review loop vs. live's single pass.
    After summarizing, both callers run the same
    (``prompt_for_summary_review``, ``prompt_for_task_review``) pair and
    then render HTML/PDF once. The old reprocess code wrapped that pair in a
    ``while True`` loop, re-running it until the user answered "Happy with
    the reviewed summary/tasks? [Y/e/q]"; the old live code ran it exactly
    once. ``run_summary_task_review`` below implements that pair ONE time,
    plus the shared render-with-conditional-Obsidian-resync tail, and takes
    a ``should_continue_review`` hook to decide whether to loop:

    - Live passes ``should_continue_review=None`` => exactly one pass,
      matching the old single-shot behavior.
    - Reprocess passes a hook that asks the Y/e/q question and returns
      ``True`` on invalid input or 'e' (matching the old loop's fallthrough
      exactly: invalid input reruns the whole review pass, not just the
      question).

(b) Live's post-diarization ``prompt_for_speaker_review`` vs. reprocess's
    total absence of it.
    Live calls ``prompt_for_speaker_review`` immediately after a successful
    diarization pass (``diar_ran`` True), before summarization ever starts.
    Reprocess never called it at all. ``run_post_session_pipeline`` calls
    the optional ``speaker_review_hook`` if (and only if) diarization ran —
    live supplies the hook, reprocess passes ``None`` so the step is a
    no-op, preserving the omission exactly (not "skip on error" — it simply
    never happens for reprocess).

Error-handling policy is intentionally NOT unified here: the old live code
wraps diarization, summarization, and post-summary review each in their own
non-fatal ``try/except`` (log + user-facing warning, keep going); the old
reprocess code catches nothing at those points (an exception crashes the
CLI command). Since that policy lives inside each caller's specific
diarize/summarize/review call — not in the shared ordering — every hook
below is a plain callable that owns its own error handling. This module
does not add its own try/except around any hook call, so each caller's
original error-handling behavior carries over unchanged.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class PostSessionResult:
    """Outcome of one ``run_post_session_pipeline`` call.

    Deliberately does NOT include a formatted "elapsed" message — the two
    callers report timing in different formats/granularities (live prints
    one combined line; reprocess prints diarization and total separately
    and never prints a summarize-specific duration), so each caller builds
    its own final report from these raw fields.
    """

    skipped: bool = False
    diar_ran: bool = False
    diar_elapsed: float = 0.0
    diar_events: list[dict] = field(default_factory=list)
    summary_path: Path | None = None
    summ_elapsed: float = 0.0


class NativePipelineIncompleteError(RuntimeError):
    """Native processing stopped with durable work still requiring attention."""


class NativePipelineControlRequestedError(RuntimeError):
    """A durable owner control should end the pipeline at a safe boundary."""

    def __init__(self, action: str) -> None:
        super().__init__(f"processing {action} requested")
        self.action = action


def run_native_post_session_pipeline(
    session: Any,
    *,
    n_segments: int,
    sys_audio_enabled: bool,
    cfg: Any,
    request_decision: Callable[..., Any],
    progress_callback: Callable[[str], None],
    skip_summary: bool = False,
    processing_control: Callable[[], str | None] | None = None,
) -> PostSessionResult:
    """Run the canonical pipeline without stdin, editors, or bridge blocking.

    This is the native presentation adapter over the same ordered step runner
    used by the TUI. Human choices travel exclusively through
    ``request_decision`` and a missing/expired answer leaves the active marker
    in place by raising :class:`NativePipelineIncompleteError`.
    """
    session_dir = session.session_dir
    checkpoint_path = session_dir / ".native-pipeline.json"
    completed: set[str] = set()
    if checkpoint_path.exists():
        try:
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            if not isinstance(checkpoint, dict) or checkpoint.get("version") != 1:
                raise ValueError("unsupported pipeline checkpoint")
            completed = {str(item) for item in checkpoint.get("completed", [])}
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise NativePipelineIncompleteError(
                "native pipeline checkpoint is malformed"
            ) from exc

    def write_checkpoint() -> None:
        payload = {
            "version": 1,
            "completed": sorted(completed),
            "n_segments": n_segments,
            "sys_audio_enabled": sys_audio_enabled,
            "skip_summary": skip_summary,
        }
        temp = checkpoint_path.with_name(f".{checkpoint_path.name}.{os.getpid()}.tmp")
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, checkpoint_path)

    def mark_completed(step: str) -> None:
        completed.add(step)
        write_checkpoint()

    def check_processing_control() -> None:
        action = processing_control() if processing_control is not None else None
        if action in {"skip", "discard"}:
            raise NativePipelineControlRequestedError(action)

    def controlled_request_decision(*args, **kwargs):
        check_processing_control()
        result = request_decision(*args, **kwargs)
        check_processing_control()
        return result

    if not checkpoint_path.exists():
        write_checkpoint()

    def compress() -> None:
        from scarecrow.session import PHASE_COMPRESS

        session.stamp_active_phase(PHASE_COMPRESS)
        for segment in range(1, n_segments + 1):
            progress_callback(f"Compressing audio segment {segment}/{n_segments}")
            mic_wav = session.audio_path_for_segment(segment)
            mic_flac = mic_wav.with_suffix(".flac")
            if mic_flac.exists():
                progress_callback(f"Audio segment {segment} already compressed")
            elif session.compress_audio_segment(segment) is None:
                partial = mic_wav.with_name(mic_wav.name + ".partial")
                progress_callback(
                    "Audio compression incomplete; raw recording protected as "
                    f"{(partial if partial.exists() else mic_wav).name}"
                )
            if sys_audio_enabled:
                progress_callback(
                    f"Compressing system audio segment {segment}/{n_segments}"
                )
                sys_wav = session.audio_sys_path_for_segment(segment)
                sys_flac = sys_wav.with_suffix(".flac")
                if sys_flac.exists():
                    progress_callback(
                        f"System audio segment {segment} already compressed"
                    )
                elif session.compress_sys_audio_segment(segment) is None:
                    partial = sys_wav.with_name(sys_wav.name + ".partial")
                    protected = partial if partial.exists() else sys_wav
                    progress_callback(
                        "System audio compression incomplete; raw recording "
                        f"protected as {protected.name}"
                    )

    def diarize() -> tuple[bool, list[dict], float]:
        from scarecrow.diarizer import diarize_session, read_events
        from scarecrow.session import PHASE_DIARIZE

        session.stamp_active_phase(PHASE_DIARIZE)
        started = time.monotonic()
        events: list[dict] = []
        try:
            transcript = session_dir / "transcript.jsonl"
            if transcript.exists():
                events = read_events(transcript)
                ran = diarize_session(
                    session_dir,
                    n_segments,
                    events,
                    sys_audio_enabled=sys_audio_enabled,
                    progress_callback=progress_callback,
                )
                return ran, events, time.monotonic() - started
        except Exception as exc:
            progress_callback(
                f"Diarization failed; continuing without speaker labels: {exc}"
            )
        return False, events, time.monotonic() - started

    def speaker_review(events: list[dict]) -> None:
        from scarecrow.speaker_review import review_speakers_with_decisions

        review_speakers_with_decisions(
            session_dir,
            n_segments,
            events,
            request_decision=controlled_request_decision,
        )

    def summarize() -> Path | None:
        from scarecrow.session import PHASE_SUMMARIZE
        from scarecrow.summarizer import summarize_session_segments

        session.stamp_active_phase(PHASE_SUMMARIZE)
        try:
            return summarize_session_segments(
                session_dir,
                n_segments,
                obsidian_dir=cfg.OBSIDIAN_VAULT_DIR,
                progress_callback=progress_callback,
            )
        except Exception as exc:
            progress_callback(
                f"Summary generation failed; session remains protected: {exc}"
            )
            raise NativePipelineIncompleteError("summary generation failed") from exc

    def review(result: Path) -> Path | None:
        from scarecrow.session import PHASE_REVIEW
        from scarecrow.summarizer import (
            apply_targeted_edits,
            render_html_and_pdf_from_disk,
        )
        from scarecrow.summary_review import review_summary_with_decision
        from scarecrow.task_review import review_tasks_with_decision

        session.stamp_active_phase(PHASE_REVIEW)

        def regenerate(rounds: list[str]) -> Path | None:
            return apply_targeted_edits(
                session_dir,
                rounds,
                obsidian_dir=cfg.OBSIDIAN_VAULT_DIR,
                progress_callback=progress_callback,
            )

        edited = review_summary_with_decision(
            result,
            request_decision=controlled_request_decision,
            regenerate_fn=regenerate,
        )
        tasks_rewritten = review_tasks_with_decision(
            session_dir, result, request_decision=controlled_request_decision
        )
        render_html_and_pdf_from_disk(
            session_dir,
            obsidian_dir=(
                cfg.OBSIDIAN_VAULT_DIR if edited or tasks_rewritten else None
            ),
            output_name=result.name,
            progress_callback=progress_callback,
        )
        return result

    cached_events: list[dict] = []

    def resumable_compress() -> None:
        check_processing_control()
        if "compress" not in completed:
            compress()
            check_processing_control()
            mark_completed("compress")

    def resumable_diarize() -> tuple[bool, list[dict], float]:
        nonlocal cached_events
        check_processing_control()
        if "diarize" in completed:
            from scarecrow.diarizer import read_events

            transcript = session_dir / "transcript.jsonl"
            cached_events = read_events(transcript) if transcript.exists() else []
            return True, cached_events, 0.0
        result = diarize()
        check_processing_control()
        cached_events = result[1]
        mark_completed("diarize")
        return result

    def resumable_speaker_review(events: list[dict]) -> None:
        check_processing_control()
        if "speaker_review" not in completed:
            speaker_review(events)
            check_processing_control()
            mark_completed("speaker_review")

    def resumable_summarize() -> Path | None:
        check_processing_control()
        existing = session_dir / "summary.md"
        if "summarize" in completed:
            if not existing.exists():
                raise NativePipelineIncompleteError(
                    "summary checkpoint exists without summary.md"
                )
            return existing
        result = summarize()
        check_processing_control()
        if result is not None:
            mark_completed("summarize")
        return result

    def resumable_review(result: Path) -> Path | None:
        check_processing_control()
        if "review" not in completed:
            result = review(result) or result
            check_processing_control()
            mark_completed("review")
        return result

    check_processing_control()
    result = run_post_session_pipeline(
        session_dir,
        progress_callback=progress_callback,
        summarize_fn=resumable_summarize,
        compress_fn=resumable_compress,
        skip_summary=skip_summary,
        diarize_fn=resumable_diarize,
        speaker_review_hook=resumable_speaker_review,
        review_fn=resumable_review,
    )
    check_processing_control()
    return result


def run_summary_task_review(
    session_dir: Path,
    result: Path,
    *,
    regenerate_fn: Callable[[list[str] | None], Path | None],
    obsidian_dir: Path | None,
    progress_callback: Callable[[str], None] | None = None,
    should_continue_review: Callable[[], bool] | None = None,
) -> tuple[Path, bool, bool]:
    """Run the shared summary/task review pass(es) + render tail.

    Runs (``prompt_for_summary_review``, ``prompt_for_task_review``) at
    least once, then re-runs it while ``should_continue_review()`` (called
    after each pass) returns True. ``should_continue_review=None`` means
    "exactly one pass" — see fork (a) in the module docstring.

    After the loop, renders HTML/PDF exactly once via
    ``render_html_and_pdf_from_disk``, re-syncing Obsidian only if a manual
    summary edit or a task rewrite happened during ANY pass. The render
    reads/writes ``result.name`` (not a hardcoded ``summary.md``) so a
    ``--model``-derived filename (e.g. ``summary_gemma4.md``) stays
    consistent through this render step too.

    Returns ``(result, any_manual_edit, any_tasks_rewritten)``. Imports are
    local (not module-level) so tests can patch
    ``scarecrow.summary_review.prompt_for_summary_review`` /
    ``scarecrow.task_review.prompt_for_task_review`` /
    ``scarecrow.summarizer.render_html_and_pdf_from_disk`` at their source
    modules and have this function pick up the patched callable.
    """
    from scarecrow.summarizer import render_html_and_pdf_from_disk
    from scarecrow.summary_review import prompt_for_summary_review
    from scarecrow.task_review import prompt_for_task_review

    any_manual_edit = False
    any_tasks_rewritten = False

    while True:
        _, manually_edited = prompt_for_summary_review(
            result, regenerate_fn=regenerate_fn
        )
        _tasks, tasks_rewritten = prompt_for_task_review(session_dir, result)
        any_manual_edit = any_manual_edit or manually_edited
        any_tasks_rewritten = any_tasks_rewritten or tasks_rewritten

        if should_continue_review is None or not should_continue_review():
            break

    render_html_and_pdf_from_disk(
        session_dir,
        obsidian_dir=(
            obsidian_dir if (any_manual_edit or any_tasks_rewritten) else None
        ),
        output_name=result.name,
        progress_callback=progress_callback,
    )
    return result, any_manual_edit, any_tasks_rewritten


def run_post_session_pipeline(
    session_dir: Path,
    *,
    progress_callback: Callable[[str], None],
    summarize_fn: Callable[[], Path | None],
    compress_fn: Callable[[], None] | None = None,
    skip_summary: bool = False,
    diarize_fn: Callable[[], tuple[bool, list[dict], float]] | None = None,
    speaker_review_hook: Callable[[list[dict]], None] | None = None,
    review_fn: Callable[[Path], Path | None] | None = None,
) -> PostSessionResult:
    """Run the shared post-session sequence.

    Order: ``compress_fn`` (if given) -> [return early if ``skip_summary``,
    after compression] -> ``diarize_fn`` (if given) -> ``speaker_review_hook``
    (if given AND diarization ran) -> ``summarize_fn`` -> ``review_fn`` (if
    given AND summarization produced a result).

    Every hook is optional except ``summarize_fn``; ``None`` means "this
    caller doesn't perform this step" (e.g. reprocess never compresses, and
    never runs speaker review — see fork (b) in the module docstring).
    Hooks own their own error handling — this function does not catch
    exceptions from any of them, so an uncaught hook exception propagates to
    the caller exactly as the pre-refactor inline code did.

    ``diarize_fn`` returns ``(diar_ran, diar_events, diar_elapsed)`` — each
    caller measures ``diar_elapsed`` itself (the two callers' original code
    started their timers at different points, so this preserves each
    caller's exact timing granularity rather than imposing one here).
    """
    if compress_fn is not None:
        compress_fn()

    if skip_summary:
        progress_callback("Summary skipped (quick quit).")
        return PostSessionResult(skipped=True)

    diar_ran = False
    diar_elapsed = 0.0
    diar_events: list[dict] = []
    if diarize_fn is not None:
        diar_ran, diar_events, diar_elapsed = diarize_fn()

    if diar_ran and speaker_review_hook is not None:
        speaker_review_hook(diar_events)

    summ_t0 = time.monotonic()
    result = summarize_fn()
    if result and review_fn is not None:
        result = review_fn(result) or result
    summ_elapsed = time.monotonic() - summ_t0

    return PostSessionResult(
        diar_ran=diar_ran,
        diar_elapsed=diar_elapsed,
        diar_events=diar_events,
        summary_path=result,
        summ_elapsed=summ_elapsed,
    )
