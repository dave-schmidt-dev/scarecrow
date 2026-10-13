"""Shared ordered post-session runner and immutable summary review adapter.

The native producer supplies a frozen canonical document admission and qualified
existing owner. Its worker publishes digest-bound versions, carries verified
checkpoint references, and reviews summary/tasks through preserved child versions.
Compression, diarization and speaker review retain the shared ordered hooks.

CLI/TUI and truly empty native defaults deliberately use the configured legacy
producer. Legacy results carry unknown provenance and contained derivative paths;
explicit qualified selections and checkpoints retain the admission guard.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scarecrow.processing_steps import NOT_NEEDED, SUMMARY_SKIPPED, ProcessingSteps
from scarecrow.runtime_protocol import ProcessingStepName as Step
from scarecrow.session import (
    PHASE_AWAITING_DECISION,
    describe_interruption,
    find_interrupted_sessions,
)

log = logging.getLogger(__name__)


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
    review_timed_out: bool = False


@dataclass(frozen=True, slots=True)
class FinalizedArtifact:
    """Capture output whose writers are already durably closed.

    The post-session pipeline accepts this value rather than a capture owner;
    that keeps compression, diarization, and summary work downstream of the
    capture lifecycle and makes it impossible for processing to stop or
    mutate live writers through this interface.
    """

    session: Any
    n_segments: int
    sys_audio_enabled: bool
    skip_summary: bool
    obsidian_dir: Path | None = None


def run_finalized_artifact_pipeline(
    artifact: FinalizedArtifact,
    *,
    summary_sink: Callable[[Path], object] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> PostSessionResult:
    """Process one finalized session and release its marker exactly once.

    This is the live post-exit adapter.  All capture teardown has completed
    before it is called; the marker remains live until the final downstream
    stage returns (or fails), then is released in the one owner-controlled
    ``finally`` block.
    """
    session = artifact.session
    progress = progress_callback or (lambda message: print(f"  {message}", flush=True))
    pipeline_t0 = time.monotonic()

    def compress() -> None:
        from scarecrow.legacy_summary.pipeline import compress_legacy_audio
        from scarecrow.session import PHASE_COMPRESS

        session.stamp_active_phase(PHASE_COMPRESS)
        for segment in range(1, artifact.n_segments + 1):
            progress(f"Compressing audio segment {segment}/{artifact.n_segments}")
            try:
                mic_wav = session.audio_path_for_segment(segment)
                mic_flac = mic_wav.with_suffix(".flac")
                if mic_flac.exists():
                    progress(f"Audio segment {segment} already compressed")
                elif (
                    compress_legacy_audio(session.session_dir, mic_wav, progress)
                    is None
                ):
                    partial = mic_wav.with_name(mic_wav.name + ".partial")
                    protected = partial if partial.exists() else mic_wav
                    progress(
                        f"⚠ Audio compression failed — raw recording preserved as "
                        f"{protected.name}"
                    )
            except Exception:
                log.exception("Failed to compress audio segment %d", segment)
            if artifact.sys_audio_enabled:
                progress(
                    f"Compressing system audio segment {segment}/{artifact.n_segments}"
                )
                try:
                    sys_wav = session.audio_sys_path_for_segment(segment)
                    sys_flac = sys_wav.with_suffix(".flac")
                    if sys_flac.exists():
                        progress(f"System audio segment {segment} already compressed")
                    elif (
                        compress_legacy_audio(session.session_dir, sys_wav, progress)
                        is None
                    ):
                        partial = sys_wav.with_name(sys_wav.name + ".partial")
                        protected = partial if partial.exists() else sys_wav
                        progress(
                            f"⚠ System-audio compression failed — raw recording "
                            f"preserved as {protected.name}"
                        )
                except Exception:
                    log.exception("Failed to compress sys audio segment %d", segment)

    def diarize() -> tuple[bool, list[dict], float]:
        from scarecrow.diarizer import diarize_session
        from scarecrow.legacy_summary.pipeline import _read_events as read_events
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
                    artifact.n_segments,
                    events,
                    sys_audio_enabled=artifact.sys_audio_enabled,
                    progress_callback=progress,
                )
                return ran, events, time.monotonic() - started
        except Exception:
            log.exception("Diarization failed; summarizing without speaker labels")
            progress("Diarization failed; continuing without speaker labels")
        return False, events, time.monotonic() - started

    def speaker_review(events: list[dict]) -> None:
        from scarecrow.speaker_review import prompt_for_speaker_review

        try:
            prompt_for_speaker_review(session_dir, artifact.n_segments, events)
        except Exception:
            log.exception("Speaker review prompt failed; continuing")

    def summarize() -> Path | None:
        from scarecrow.session import PHASE_SUMMARIZE
        from scarecrow.summarizer import summarize_session_segments

        session.stamp_active_phase(PHASE_SUMMARIZE)
        try:
            return summarize_session_segments(
                session_dir,
                artifact.n_segments,
                legacy=True,
                obsidian_dir=artifact.obsidian_dir,
                progress_callback=progress,
            )
        except Exception:
            log.exception("Failed to generate summary")
            progress(
                "⚠ Summary generation failed (details in .logs/scarecrow.log) — "
                "transcript and audio are intact."
            )
            return None

    def review(result: Path) -> Path | None:
        from scarecrow.session import PHASE_REVIEW

        session.stamp_active_phase(PHASE_REVIEW)

        def regenerate(rounds: list[str] | None = None) -> Path | None:
            from scarecrow.summarizer import apply_targeted_edits

            progress("Applying targeted edits…")
            return apply_targeted_edits(
                session_dir,
                rounds or [],
                obsidian_dir=artifact.obsidian_dir,
                progress_callback=progress,
            )

        try:
            updated, _manual_edit, _tasks_rewritten = run_summary_task_review(
                session_dir,
                result,
                legacy=True,
                regenerate_fn=regenerate,
                obsidian_dir=artifact.obsidian_dir,
                progress_callback=progress,
                should_continue_review=None,
            )
            return updated
        except Exception:
            log.exception("Post-summary review failed; keeping generated summary")
            return None

    try:
        session.finalize_rename()
        session_dir = session.session_dir
        result = run_post_session_pipeline(
            session_dir,
            progress_callback=progress,
            compress_fn=compress,
            skip_summary=artifact.skip_summary,
            diarize_fn=diarize,
            speaker_review_hook=speaker_review,
            summarize_fn=summarize,
            review_fn=review,
        )
        if result.summary_path is not None and summary_sink is not None:
            summary_sink(result.summary_path)
        elapsed = time.monotonic() - pipeline_t0
        progress(
            "Post-processing complete — "
            f"diarize: {result.diar_elapsed:.1f}s, "
            f"summarize: {result.summ_elapsed:.1f}s, "
            f"total: {elapsed:.1f}s"
        )
        return result
    finally:
        session.release_active_marker()
        from scarecrow.recording_voice_assignments import (
            publish_live_speakers_after_release,
        )

        # The helper skips publication unless the marker release is proven.
        publish_live_speakers_after_release(session.session_dir)


class NativePipelineIncompleteError(RuntimeError):
    """Native processing stopped with durable work still requiring attention."""


class NativePipelineControlRequestedError(RuntimeError):
    """A durable owner control should end the pipeline at a safe boundary."""

    def __init__(self, action: str) -> None:
        super().__init__(f"processing {action} requested")
        self.action = action


def run_native_post_session_pipeline(session, **kwargs):
    """Use the immutable native adapter over the shared ordered step runner."""
    from scarecrow.legacy_summary.pipeline import deliberate_legacy_default
    from scarecrow.native_runtime.summary_versions import run_native_pipeline
    from scarecrow.recording_summary_selection import processing_summary_lease

    requested = kwargs.pop("legacy_default", None)
    empty_default = deliberate_legacy_default(
        session,
        **{
            key: kwargs.get(key)
            for key in (
                "summary_job",
                "summary_admission",
                "admission_error",
                "component_processing_owner",
            )
        },
    )
    with processing_summary_lease(session):
        if empty_default and requested is not False:
            from scarecrow.legacy_summary.native_pipeline import (
                run_native_post_session_pipeline as legacy_run,
            )

            return legacy_run(
                session,
                **{
                    key: kwargs[key]
                    for key in (
                        "n_segments",
                        "sys_audio_enabled",
                        "cfg",
                        "request_decision",
                        "progress_callback",
                        "skip_summary",
                        "processing_control",
                    )
                    if key in kwargs
                },
            )
        return run_native_pipeline(session, **kwargs)


def review_version(
    store,
    admission,
    owner,
    path,
    *,
    request_decision=None,
    progress=lambda _: None,
    html_renderer=None,
    pdf_adapter=None,
):
    """Review one generated version and publish the reviewed tasks as a child.

    With ``request_decision`` (native) one ``summary`` decision per round
    reviews the summary and its tasks together under request ids
    ``review-v2-<digest>-<round>``, after superseding any pending pre-A1
    review request of the session. Without it the CLI prompts for the summary
    and then the tasks. Returns the reviewed version's ``summary.md``.
    """
    import tempfile

    from scarecrow.native_runtime.summary_versions import (
        persist_admission,
        select_path,
    )
    from scarecrow.review_rows import (
        review_name_sources,
        supersede_legacy_review_requests,
        task_line,
    )
    from scarecrow.summarizer.backends import SummaryJob
    from scarecrow.summarizer.generation import freeze_parent, generate_summary_version
    from scarecrow.summarizer.requests import canonical, digest
    from scarecrow.summarizer.targeted_edits import (
        admit_targeted_edit,
        publish_nonmodel_revision,
    )
    from scarecrow.summarizer.versions import (
        _read_regular,
        _write_exclusive,
        read_summary_version,
    )
    from scarecrow.summary_review import (
        prompt_for_summary_version_review,
        review_summary_and_tasks,
    )
    from scarecrow.task_review import (
        prompt_for_task_review,
        write_reviewed_tasks,
    )

    value = admission.to_dict()
    recording_id = value["recording_id"]
    session = store.validate_address(recording_id)
    revision = store.load_document(recording_id).revision
    current = path
    review_key = digest(path.parent.name.encode())

    def decision(*args, **kwargs):
        kwargs["request_id"] = f"review-v2-{review_key}-{kwargs['request_id']}"
        return request_decision(*args, **kwargs)

    def regenerate(rounds, attempt=None, parent=None):
        nonlocal current
        suffix = f"-round-{len(rounds)}" if attempt is None else f"-edit-{attempt}"
        child = admit_targeted_edit(
            store,
            recording_id,
            revision,
            SummaryJob.from_payload(value["job"]),
            rounds,
            parent_path=parent or current,
            admission_id=value["admission_id"] + suffix,
            context_budget=value["context_budget"],
            context=value["context"],
            task_guidance=value["task_guidance"],
            live_draft=value.get("live_draft", ""),
        )
        persist_admission(store, child)
        outcome = generate_summary_version(
            store,
            child,
            owner=owner,
            html_renderer=html_renderer,
            pdf_adapter=pdf_adapter,
            progress=progress,
        )
        if outcome.code != "ok" or outcome.version is None:
            return None
        current = (
            session / "summary_versions" / outcome.version.version_id / "summary.md"
        )
        return current

    def warn(message):
        log.warning(message)
        progress(message)

    def transcript(root, source):
        events = json.loads(_read_regular(source.parent / "input.json"))["events"]
        _write_exclusive(
            root / "transcript.jsonl",
            b"".join(canonical(e) + b"\n" for e in events),
        )
        return events

    kwargs = dict(
        store=store,
        recording_id=recording_id,
        expected_revision=revision,
        admission_id=value["admission_id"] + "-human",
        html_renderer=html_renderer,
        pdf_adapter=pdf_adapter,
    )
    from scarecrow.review_receipts import publish_task_review_receipt

    rows = substitutions = None
    review_timed_out = False
    if request_decision is None:
        outcome = prompt_for_summary_version_review(
            path, regenerate_fn=regenerate, **kwargs
        )
        if not outcome.reviewed:
            raise NativePipelineIncompleteError("summary review incomplete")
        reviewed = outcome.summary_path
    else:
        supersede_legacy_review_requests(session, f"review-v2-{review_key}-0")
        with tempfile.TemporaryDirectory(prefix="scarecrow-review-") as directory:
            task_root = Path(directory)
            roster, notes = review_name_sources(session, transcript(task_root, path))
            unified = review_summary_and_tasks(
                path,
                request_decision=decision,
                regenerate_fn=regenerate,
                task_root=task_root,
                roster=roster,
                notes=notes,
                warn=warn,
                **kwargs,
            )
        reviewed, rows = unified.summary_path, unified.tasks
        substitutions = unified.substitutions
        review_timed_out = unified.review_timed_out
    current = select_path(store, recording_id, reviewed, revision)
    snapshot = store.snapshot_for_job(
        recording_id, store.load_document(recording_id).revision
    )
    parent_version = read_summary_version(session, current.parent.name)
    if snapshot.input_digest != parent_version.manifest["input_digest"]:
        raise NativePipelineIncompleteError("task review input is stale")
    _, parent = freeze_parent(session, current)
    with tempfile.TemporaryDirectory(prefix="scarecrow-task-review-") as directory:
        draft_root = Path(directory)
        draft = draft_root / "summary.md"
        _write_exclusive(draft, parent_version.summary_bytes)
        transcript(draft_root, current)
        if rows is None:
            changed = prompt_for_task_review(draft_root, draft)[1]
        else:
            write_reviewed_tasks(
                draft_root,
                draft,
                [task_line(row) for row in rows],
                [row["source"] for row in rows],
                preserve_generated=review_timed_out,
            )
            changed = True
        if changed and _read_regular(draft) != parent_version.summary_bytes:
            child = publish_nonmodel_revision(
                store,
                recording_id,
                _read_regular(draft).decode(),
                parent=parent,
                expected_revision=snapshot["revision"],
                admission_id=value["admission_id"] + "-tasks",
                origin="human",
                select=True,
                html_renderer=html_renderer,
                pdf_adapter=pdf_adapter,
            )
            if (
                child.version is None
                or child.code != "ok"
                or child.selection != "selected"
            ):
                raise NativePipelineIncompleteError(
                    "task revision publication incomplete"
                )
            current = (
                session / "summary_versions" / child.version.version_id / "summary.md"
            )
        publish_task_review_receipt(
            draft_root,
            session,
            current,
            parent_version.manifest["input_digest"],
            substitutions=substitutions,
            review_timed_out=review_timed_out,
        )
    return current


def run_summary_task_review(
    session_dir: Path,
    result: Path,
    *,
    regenerate_fn: Callable[[list[str] | None], Path | None],
    obsidian_dir: Path | None,
    progress_callback: Callable[[str], None] | None = None,
    should_continue_review: Callable[[], bool] | None = None,
    legacy: bool = False,
) -> tuple[Path, bool, bool]:
    """Review new legacy derivatives and carry their actual address to callers."""
    from scarecrow.legacy_summary.pipeline import (
        contained_parent,
        legacy_parent,
        review_derivative,
    )
    from scarecrow.summarizer import render_html_and_pdf_from_disk
    from scarecrow.summary_review import prompt_for_summary_version_review
    from scarecrow.task_review import prompt_for_task_review

    if not legacy:
        return result, False, False

    current = review_derivative(contained_parent(session_dir, result))
    any_manual, any_tasks = False, False

    def regenerate(rounds):
        nonlocal current
        with legacy_parent(current):
            child = regenerate_fn(rounds)
        if child is not None:
            current = contained_parent(session_dir, child)
        return child

    while True:
        outcome = prompt_for_summary_version_review(
            current, legacy=True, regenerate_fn=regenerate
        )
        current = contained_parent(session_dir, outcome.summary_path)
        any_manual |= outcome.manually_edited
        _, rewritten = prompt_for_task_review(session_dir, current)
        any_tasks |= rewritten
        if should_continue_review is None or not should_continue_review():
            break
    exported = render_html_and_pdf_from_disk(
        session_dir,
        summary_path=current,
        output_name=current.name,
        legacy=True,
        progress_callback=progress_callback,
        obsidian_dir=obsidian_dir if any_manual or any_tasks else None,
    )
    return (
        (contained_parent(session_dir, exported) if exported else current),
        any_manual,
        any_tasks,
    )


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
    step_callback: ProcessingSteps | None = None,
) -> PostSessionResult:
    """Run the shared post-session sequence.

    Order: ``compress_fn`` (if given) -> [return early if ``skip_summary``,
    after compression] -> ``diarize_fn`` (if given) -> ``speaker_review_hook``
    (if given AND diarization ran) -> ``summarize_fn`` -> ``review_fn`` (if
    given AND summarization produced a result).

    Every hook is optional except ``summarize_fn``; ``None`` means "this
    caller doesn't perform this step" (e.g. reprocess never compresses, and
    never runs speaker review — see fork (b) in the module docstring).
    Hooks own their own error handling — an uncaught hook exception
    propagates to the caller unchanged, exactly as the pre-refactor inline
    code did.

    ``step_callback`` is the run's ``ProcessingSteps`` tracker (wire shape in
    :mod:`scarecrow.processing_steps`; ``None`` reports nothing).  Each step
    reports ``running`` then ``done`` (compress, diarize, speaker_review,
    generate, review); a step this call does not run is ``skipped``.  On the
    way out, an escaping hook exception marks its step failed (or skipped for
    an owner stop) and every unfinished step skipped.

    ``diarize_fn`` returns ``(diar_ran, diar_events, diar_elapsed)`` — each
    caller measures ``diar_elapsed`` itself (the two callers' original code
    started their timers at different points, so this preserves each
    caller's exact timing granularity rather than imposing one here).
    """
    steps = step_callback if step_callback is not None else ProcessingSteps()
    if compress_fn is not None:
        with steps.step(Step.COMPRESS):
            compress_fn()
    else:
        steps.skip(Step.COMPRESS, detail=NOT_NEEDED)

    if skip_summary:
        progress_callback("Summary skipped (quick quit).")
        steps.skip(
            Step.DIARIZE,
            Step.SPEAKER_REVIEW,
            Step.GENERATE,
            Step.REVIEW,
            detail=SUMMARY_SKIPPED,
        )
        return PostSessionResult(skipped=True)

    diar_ran = False
    diar_elapsed = 0.0
    diar_events: list[dict] = []
    if diarize_fn is not None:
        with steps.step(Step.DIARIZE):
            diar_ran, diar_events, diar_elapsed = diarize_fn()
    else:
        steps.skip(Step.DIARIZE, detail=NOT_NEEDED)

    if diar_ran and speaker_review_hook is not None:
        with steps.step(Step.SPEAKER_REVIEW):
            speaker_review_hook(diar_events)
    else:
        steps.skip(Step.SPEAKER_REVIEW, detail=NOT_NEEDED)

    summ_t0 = time.monotonic()
    with steps.step(Step.GENERATE):
        result = summarize_fn()
    if result and review_fn is not None:
        with steps.step(Step.REVIEW):
            result = review_fn(result) or result
    else:
        steps.skip(Step.REVIEW, detail=NOT_NEEDED)
    summ_elapsed = time.monotonic() - summ_t0

    return PostSessionResult(
        diar_ran=diar_ran,
        diar_elapsed=diar_elapsed,
        diar_events=diar_events,
        summary_path=result,
        summ_elapsed=summ_elapsed,
    )


def legacy_interruption_warning(
    recordings_dir: Path, session_name: str | None = None
) -> str | None:
    """Describe legacy evidence without adopting or rewriting its ownership.

    Native capture/import markers retain their own recovery protocols. Legacy
    stages require an explicit maintenance command after their owner exits.
    """
    from scarecrow.session import read_active_marker, session_is_live

    if session_name is not None:
        directory = recordings_dir / session_name
        if not (directory / ".active").exists():
            return None
        marker = read_active_marker(directory)
        if marker is not None and marker.get("owner") in {
            "local-capture",
            "native-import-supervisor",
        }:
            return None
        if marker is None:
            return (
                f"Legacy session {directory.name} has an unreadable or malformed "
                "ownership marker; manual recovery required before reprocessing"
            )
        if session_is_live(directory):
            return (
                f"Legacy session {directory.name} is still owned by a live process; "
                "wait for its owner to exit before maintenance recovery"
            )
        phase = marker.get("phase")
        candidates = [(directory, phase if isinstance(phase, str) else None)]
    else:
        candidates = [
            (directory, phase)
            for directory, phase in find_interrupted_sessions(recordings_dir)
            if (read_active_marker(directory) or {}).get("owner")
            not in {"local-capture", "native-import-supervisor"}
        ]
    if not candidates:
        return None
    directory, phase = candidates[-1]
    state = (
        "Decision pending"
        if phase == PHASE_AWAITING_DECISION
        else f"Legacy processing was interrupted {describe_interruption(phase)}"
    )
    scope = (
        directory.name
        if len(candidates) == 1
        else f"{len(candidates)} sessions (latest: {directory.name})"
    )
    return (
        f"{state} for {scope}; explicit maintenance recovery required: "
        "run 'scarecrow reprocess <session-dir>' for each session. "
        "Original ownership markers are preserved; no old processing was started."
    )


def _check_interrupted_sessions(app) -> None:
    """Surface sessions whose post-exit processing never finished.

    Complements ``_check_pending_batch_marker``: that covers in-flight
    *transcription* futures at a clean quit, which is the only thing
    ``on_unmount`` can still write a sentinel for. This covers the phase-2
    pipeline (``PHASE_COMPRESS`` -> ``PHASE_DIARIZE`` -> ``PHASE_SUMMARIZE``
    -> ``PHASE_REVIEW``), where the process can die outright — ``kill -9``,
    power loss — and never run any cleanup code at all. Detection therefore
    reads state stamped on the normal path (``Session.stamp_active_phase``)
    rather than a sentinel written at interrupt time, which by definition
    wouldn't get written.

    Runs before ``_start_recording()`` creates this run's session, so this
    run's own (live) marker is never in the scan. The scan is a stat/read
    per session directory against a local recordings root — bounded and
    sub-millisecond in practice, so it does not need INV-3's off-loop
    dispatch; revisit if the recordings root ever moves to network storage.
    """
    interrupted = find_interrupted_sessions(app._cfg.DEFAULT_RECORDINGS_DIR)
    if not interrupted:
        return

    awaiting = [item for item in interrupted if item[1] == PHASE_AWAITING_DECISION]
    damaged = [item for item in interrupted if item[1] != PHASE_AWAITING_DECISION]
    if awaiting:
        names = ", ".join(path.name for path, _phase in awaiting[-3:])
        suffix = "" if len(awaiting) <= 3 else f" and {len(awaiting) - 3} more"
        app.notify(
            f"Decision pending for {names}{suffix} — "
            "Scarecrow Mac must resolve it before archival",
            severity="information",
            timeout=10,
        )
    if not damaged:
        return

    newest_dir, newest_phase = damaged[-1]
    where = describe_interruption(newest_phase)
    for session_dir, phase in damaged:
        log.warning(
            "Session %s has unfinished post-processing (interrupted %s)",
            session_dir.name,
            describe_interruption(phase),
        )

    if len(damaged) == 1:
        message = (
            f"{newest_dir.name} was interrupted {where} — "
            f"run 'scarecrow reprocess --latest' to finish it"
        )
    else:
        message = (
            f"{len(damaged)} sessions have unfinished post-processing "
            f"(latest: {newest_dir.name}, interrupted {where}) — "
            f"run 'scarecrow reprocess <session-dir>' on each"
        )
    app.notify(message, severity="warning", timeout=10)
