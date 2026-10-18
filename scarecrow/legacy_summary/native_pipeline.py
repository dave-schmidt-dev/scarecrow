"""Deliberate configured legacy native adapter; no qualified fallback or receipt.

Step/control behavior is extracted from the exact 1bdc0cf public capsule. Every
summary/edit/export address is a contained, provenance-unknown derivative.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from scarecrow.pipeline import (
    NativePipelineControlRequestedError,
    NativePipelineIncompleteError,
    PostSessionResult,
    run_post_session_pipeline,
)
from scarecrow.processing_steps import warn_progress

from .pipeline import _read_events, compress_legacy_audio, contained_parent

log = logging.getLogger(__name__)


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
    summary_path = None
    summary_sha256 = None
    transcript = session_dir / "transcript.jsonl"
    source_digest = (
        hashlib.sha256(transcript.read_bytes()).hexdigest()
        if transcript.exists()
        else None
    )
    if checkpoint_path.exists():
        try:
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            if not isinstance(checkpoint, dict) or checkpoint.get("version") != 1:
                raise ValueError("unsupported pipeline checkpoint")
            if (
                checkpoint.get("admission")
                or checkpoint.get("source_digest", source_digest) != source_digest
            ):
                raise ValueError("qualified checkpoint or legacy source drift")
            completed = {str(item) for item in checkpoint.get("completed", [])}
            if not completed <= {
                "compress",
                "diarize",
                "speaker_review",
                "summarize",
                "review",
            }:
                raise ValueError("unknown checkpoint step")
            if checkpoint.get("summary_path") is not None:
                summary_path = contained_parent(
                    session_dir, session_dir / checkpoint["summary_path"]
                )
                summary_sha256 = checkpoint.get("summary_sha256")
                if (
                    hashlib.sha256(summary_path.read_bytes()).hexdigest()
                    != summary_sha256
                ):
                    raise ValueError("legacy summary checkpoint drift")
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise NativePipelineIncompleteError(
                "native pipeline checkpoint is malformed"
            ) from exc

    def write_checkpoint() -> None:
        payload = {
            "version": 1,
            "provenance": "unknown-legacy",
            "canonical_corrections_applied": False,
            "source_digest": source_digest,
            "summary_path": str(summary_path.relative_to(session_dir))
            if summary_path
            else None,
            "summary_sha256": summary_sha256,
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
            elif compress_legacy_audio(session_dir, mic_wav, progress_callback) is None:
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
                elif (
                    compress_legacy_audio(session_dir, sys_wav, progress_callback)
                    is None
                ):
                    partial = sys_wav.with_name(sys_wav.name + ".partial")
                    protected = partial if partial.exists() else sys_wav
                    progress_callback(
                        "System audio compression incomplete; raw recording "
                        f"protected as {protected.name}"
                    )

    diarize_failed = False

    def diarize() -> tuple[bool, list[dict], float]:
        nonlocal diarize_failed
        from scarecrow.diarizer import diarize_session
        from scarecrow.session import PHASE_DIARIZE

        diarize_failed = False
        session.stamp_active_phase(PHASE_DIARIZE)
        started = time.monotonic()
        events: list[dict] = []
        try:
            transcript = session_dir / "transcript.jsonl"
            if transcript.exists():
                events = _read_events(transcript)
                ran = diarize_session(
                    session_dir,
                    n_segments,
                    events,
                    sys_audio_enabled=sys_audio_enabled,
                    progress_callback=progress_callback,
                )
                return ran, events, time.monotonic() - started
        except Exception as exc:
            # Not checkpointed: a resumed or reprocessed run retries it.
            diarize_failed = True
            log.exception("Diarization failed; summarizing without speaker labels")
            warn_progress(
                progress_callback,
                f"Diarization failed; continuing without speaker labels: {exc}",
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
                legacy=True,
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
        from scarecrow.summary_review import review_summary_version_with_decision
        from scarecrow.task_review import review_tasks_with_decision

        session.stamp_active_phase(PHASE_REVIEW)
        current = result

        def regenerate(rounds):
            nonlocal current
            child = apply_targeted_edits(
                session_dir,
                rounds,
                parent_path=current,
                output_name=current.name,
                legacy=True,
                obsidian_dir=cfg.OBSIDIAN_VAULT_DIR,
                progress_callback=progress_callback,
            )
            if child is not None:
                current = child
            return child

        outcome = review_summary_version_with_decision(
            current,
            legacy=True,
            request_decision=controlled_request_decision,
            regenerate_fn=regenerate,
        )
        current = contained_parent(session_dir, outcome.summary_path)
        if not outcome.reviewed:
            raise NativePipelineIncompleteError("legacy summary review incomplete")
        tasks_rewritten = review_tasks_with_decision(
            session_dir, current, request_decision=controlled_request_decision
        )
        exported = render_html_and_pdf_from_disk(
            session_dir,
            summary_path=current,
            legacy=True,
            output_name=current.name,
            progress_callback=progress_callback,
            obsidian_dir=cfg.OBSIDIAN_VAULT_DIR
            if outcome.manually_edited or tasks_rewritten
            else None,
        )
        if not exported:
            raise NativePipelineIncompleteError("legacy export incomplete")
        return contained_parent(session_dir, exported)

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
            transcript = session_dir / "transcript.jsonl"
            cached_events = _read_events(transcript) if transcript.exists() else []
            return True, cached_events, 0.0
        result = diarize()
        check_processing_control()
        cached_events = result[1]
        if not diarize_failed:
            mark_completed("diarize")
        return result

    def resumable_speaker_review(events: list[dict]) -> None:
        check_processing_control()
        if "speaker_review" not in completed:
            speaker_review(events)
            check_processing_control()
            mark_completed("speaker_review")

    def resumable_summarize() -> Path | None:
        nonlocal summary_path, summary_sha256
        check_processing_control()
        if "summarize" in completed:
            if summary_path is None:
                raise NativePipelineIncompleteError(
                    "legacy checkpoint lacks an actual summary address"
                )
            return summary_path
        result = summarize()
        check_processing_control()
        if result is not None:
            summary_path = contained_parent(session_dir, result)
            summary_sha256 = hashlib.sha256(summary_path.read_bytes()).hexdigest()
            mark_completed("summarize")
        else:
            raise NativePipelineIncompleteError("legacy summary generation incomplete")
        return result

    def resumable_review(result: Path) -> Path | None:
        nonlocal summary_path, summary_sha256
        check_processing_control()
        if "review" not in completed:
            result = review(result) or result
            check_processing_control()
            summary_path = contained_parent(session_dir, result)
            summary_sha256 = hashlib.sha256(summary_path.read_bytes()).hexdigest()
            mark_completed("review")
        return summary_path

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
    if result.summary_path is not None:
        progress_callback(f"Summary written to {result.summary_path}")
    return result
