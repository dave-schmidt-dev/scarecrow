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

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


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
