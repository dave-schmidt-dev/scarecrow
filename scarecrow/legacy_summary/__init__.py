"""Session summarizer — generates summary.md from transcript.jsonl using a local LLM.

Supports two backends:
- **gguf** (default): llama-cpp-python with GGUF model files.
- **mlx**: mlx-vlm for Apple Silicon native inference with optional TurboQuant
  KV-cache compression.
"""

from __future__ import annotations

import contextlib  # noqa: F401
import fnmatch  # noqa: F401
import hashlib  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import os  # noqa: F401
import re  # noqa: F401
import shutil  # noqa: F401
import sys  # noqa: F401
import time
from collections.abc import Callable
from pathlib import Path

from scarecrow import config  # noqa: F401
from scarecrow.annotations import project_annotations
from scarecrow.summarizer.backends import (
    _REASONING_ONLY_PLACEHOLDER as _REASONING_ONLY_PLACEHOLDER,
)
from scarecrow.summarizer.backends import _generate as _generate
from scarecrow.summarizer.backends import _GgufBackend as _GgufBackend
from scarecrow.summarizer.backends import _load_model as _load_model
from scarecrow.summarizer.backends import _MlxBackend as _MlxBackend
from scarecrow.summarizer.backends import _redacted_digest as _redacted_digest
from scarecrow.summarizer.backends import _strip_reasoning as _strip_reasoning
from scarecrow.summarizer.events import _IGNORED_EVENT_TYPES as _IGNORED_EVENT_TYPES
from scarecrow.summarizer.events import _compute_ctx_size as _compute_ctx_size
from scarecrow.summarizer.events import _estimate_tokens as _estimate_tokens
from scarecrow.summarizer.events import _extract_participants as _extract_participants
from scarecrow.summarizer.footer import _FOOTER_STATS_RE as _FOOTER_STATS_RE
from scarecrow.summarizer.footer import FOOTER_MARKER as FOOTER_MARKER
from scarecrow.summarizer.footer import _parse_footer_stats as _parse_footer_stats
from scarecrow.summarizer.footer import _split_summary_footer as _split_summary_footer
from scarecrow.summarizer.footer import log as log
from scarecrow.summarizer.gguf_discovery import _MODEL_PATTERNS as _MODEL_PATTERNS
from scarecrow.summarizer.gguf_discovery import _discover_gguf as _discover_gguf
from scarecrow.summarizer.gguf_discovery import (
    _model_name_from_gguf as _model_name_from_gguf,
)
from scarecrow.summarizer.gguf_discovery import (
    _pick_gguf_candidate as _pick_gguf_candidate,
)
from scarecrow.summarizer.gguf_discovery import (
    _resolve_configured_gguf as _resolve_configured_gguf,
)
from scarecrow.summarizer.gguf_discovery import (
    _resolve_standard_gguf as _resolve_standard_gguf,
)
from scarecrow.summarizer.prompts import (
    _PERMANENT_CONTEXT_FILENAME as _PERMANENT_CONTEXT_FILENAME,
)
from scarecrow.summarizer.prompts import _SYNTHESIS_PROMPT as _SYNTHESIS_PROMPT
from scarecrow.summarizer.prompts import (
    _SYSTEM_PROMPT_TEMPLATE as _SYSTEM_PROMPT_TEMPLATE,
)
from scarecrow.summarizer.prompts import _build_prompt as _build_prompt
from scarecrow.summarizer.prompts import _fmt_duration as _fmt_duration
from scarecrow.summarizer.prompts import (
    _load_permanent_context as _load_permanent_context,
)
from scarecrow.summarizer.prompts import (
    _permanent_context_block as _permanent_context_block,
)
from scarecrow.summarizer.prompts import (
    _permanent_context_path as _permanent_context_path,
)
from scarecrow.summarizer.prompts import _scale_prompt as _scale_prompt
from scarecrow.summarizer.prompts import (
    _strip_speaker_prefixes as _strip_speaker_prefixes,
)
from scarecrow.summarizer.prompts import _targeted_edit_prompt as _targeted_edit_prompt
from scarecrow.summarizer.prompts import (
    _validated_task_guidance as _validated_task_guidance,
)
from scarecrow.task_review import load_task_review  # noqa: F401

from . import postprocess
from .pipeline import _apply_speaker_labels as _apply_speaker_labels
from .pipeline import _read_events as _read_events
from .pipeline import _write_error_summary as _write_error_summary
from .pipeline import export_directory as export_directory
from .pipeline import validate_legacy_output as validate_legacy_output
from .postprocess import _generate_pdf as _generate_pdf
from .postprocess import _render_html_report as _render_html_report
from .postprocess import _sync_to_obsidian as _sync_to_obsidian
from .postprocess import render_html_and_pdf_from_disk as render_html_and_pdf_from_disk
from .segments import _extract_segment_events as _extract_segment_events
from .segments import _summarize_events as _summarize_events
from .targeted_edits import apply_targeted_edits as apply_targeted_edits

__all__ = [
    "FOOTER_MARKER",
    "_FOOTER_STATS_RE",
    "_IGNORED_EVENT_TYPES",
    "_MODEL_PATTERNS",
    "_PERMANENT_CONTEXT_FILENAME",
    "_REASONING_ONLY_PLACEHOLDER",
    "_SYNTHESIS_PROMPT",
    "_SYSTEM_PROMPT_TEMPLATE",
    "_GgufBackend",
    "_MlxBackend",
    "_apply_speaker_labels",
    "_build_prompt",
    "_compute_ctx_size",
    "_create_backend",
    "_discover_gguf",
    "_estimate_tokens",
    "_extract_participants",
    "_extract_segment_events",
    "_fmt_duration",
    "_generate",
    "_generate_pdf",
    "_load_model",
    "_load_permanent_context",
    "_model_name_from_gguf",
    "_parse_footer_stats",
    "_permanent_context_block",
    "_permanent_context_path",
    "_pick_gguf_candidate",
    "_read_events",
    "_redacted_digest",
    "_render_html_report",
    "_resolve_configured_gguf",
    "_resolve_standard_gguf",
    "_scale_prompt",
    "_split_summary_footer",
    "_strip_reasoning",
    "_strip_speaker_prefixes",
    "_summarize_events",
    "_sync_to_obsidian",
    "_targeted_edit_prompt",
    "_validated_task_guidance",
    "_write_error_summary",
    "apply_targeted_edits",
    "log",
    "render_html_and_pdf_from_disk",
    "summarize_session",
    "summarize_session_segments",
]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def summarize_session(
    session_dir: Path,
    *,
    obsidian_dir: Path | None = None,
    model: str | None = None,
    output_name: str = "summary.md",
    backend: str | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> Path | None:
    """Generate summary.md for a completed session.

    Reads transcript.jsonl from session_dir, builds a prompt from the events,
    loads a local LLM, generates a summary, and writes summary.md.  Returns
    the path to summary.md on success, or a path to an error summary on
    failure.  Returns None only if an unexpected error occurs before any
    output can be written.

    Args:
        model: Key from _MODEL_PATTERNS (e.g. "gemma") or None for default.
               GGUF backend only.
        output_name: Output filename — allows side-by-side benchmarking
                     (e.g. "summary_gemma.md") without overwriting production
                     summaries.
        backend: ``"gguf"`` or ``"mlx"``.  Defaults to config value.
    """

    def _progress(msg: str) -> None:
        log.info(msg)
        if progress_callback:
            progress_callback(msg)

    try:
        transcript_path = session_dir / "transcript.jsonl"
        if not transcript_path.exists():
            return _write_error_summary(
                session_dir, "No transcript.jsonl found", output_name
            )

        events = project_annotations(_read_events(transcript_path))
        if not events:
            return _write_error_summary(session_dir, "Transcript is empty", output_name)

        participants = _extract_participants(events)

        # Apply speaker labels from diarization (if available)
        events = _apply_speaker_labels(events, session_dir, segment=1)

        system_prompt, user_content, elapsed_seconds = _build_prompt(events)
        system_prompt += _validated_task_guidance(session_dir)
        if not user_content.strip():
            return _write_error_summary(
                session_dir, "No transcribed speech found", output_name
            )

        input_tokens = _estimate_tokens(system_prompt + user_content)
        ctx_size = _compute_ctx_size(input_tokens)

        try:
            be = _create_backend(backend, model=model, ctx_size=ctx_size)
        except (ValueError, FileNotFoundError) as exc:
            return _write_error_summary(session_dir, str(exc), output_name)

        model_name = be.name
        _progress(f"Loading summarization model ({model_name})…")

        be.load()
        try:
            _progress("Generating summary…")
            t0 = time.monotonic()
            summary_text, total_tokens = be.generate(system_prompt, user_content)
            summarize_seconds = time.monotonic() - t0
        finally:
            be.close()

        transcript_words = len(user_content.split())
        summary_words = len(summary_text.split())
        participants_line = (
            f"participants: {', '.join(participants)} · " if participants else ""
        )
        footer = (
            f"\n\n---\n"
            f"*{FOOTER_MARKER} · "
            f"provenance: unknown legacy · source: original transcript · "
            f"model: {model_name} · "
            f"{transcript_words} words transcribed, "
            f"summarized in {summary_words} words · "
            f"{total_tokens} tokens used · "
            f"{be.footer_info} · "
            f"{summarize_seconds:.1f}s · "
            f"{participants_line}"
            f"session: {_fmt_duration(elapsed_seconds)}*\n"
        )
        summary_text += footer

        summary_path = validate_legacy_output(session_dir, output_name)
        summary_path.write_text(summary_text, encoding="utf-8")

        _progress(
            f"Summary complete — {summary_words} words, "
            f"{summarize_seconds:.1f}s ({model_name})"
        )

        # Only sync to Obsidian for production summaries
        if output_name == "summary.md":
            postprocess._sync_to_obsidian(summary_path, session_dir.name, obsidian_dir)
            postprocess._render_html_report(
                session_dir,
                summary_text,
                events,
                stats={
                    "model": model_name,
                    "backend_info": be.footer_info,
                    "transcript_words": transcript_words,
                    "summary_words": summary_words,
                    "total_tokens": total_tokens,
                    "summarize_seconds": summarize_seconds,
                    "n_segments": 1,
                },
            )

        return summary_path

    except Exception:
        log.exception("Summarization failed")
        try:
            return _write_error_summary(
                session_dir, "Unexpected error — see logs", output_name
            )
        except Exception:
            return None


def summarize_session_segments(
    session_dir: Path,
    n_segments: int,
    *,
    obsidian_dir: Path | None = None,
    model: str | None = None,
    output_name: str = "summary.md",
    backend: str | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> Path | None:
    """Summarize a multi-segment session.

    For single-segment sessions (n_segments=1) delegates to
    ``summarize_session()`` for backward compatibility.

    For multi-segment sessions: loads the model once, generates one summary
    per segment (``summary_seg1.md``, ``summary_seg2.md``, …), then
    concatenates them into *output_name* (default ``summary.md``) with
    segment headers.

    Args:
        model: Key from ``_MODEL_PATTERNS`` (e.g. "gemma") or None for
               default. GGUF backend only.
        output_name: Output filename for the synthesized overall summary —
                     allows side-by-side benchmarking (e.g. "summary_gemma.md")
                     without overwriting production summaries. Callers that
                     pass ``model`` should pass the matching ``output_name``
                     so downstream review/render steps read the same file.
    """
    if n_segments <= 1:
        return summarize_session(
            session_dir,
            obsidian_dir=obsidian_dir,
            model=model,
            output_name=output_name,
            backend=backend,
            progress_callback=progress_callback,
        )

    def _progress(msg: str) -> None:
        log.info(msg)
        if progress_callback:
            progress_callback(msg)

    try:
        transcript_path = session_dir / "transcript.jsonl"
        if not transcript_path.exists():
            return _write_error_summary(
                session_dir, "No transcript.jsonl found", output_name
            )

        events = project_annotations(_read_events(transcript_path))
        if not events:
            return _write_error_summary(session_dir, "Transcript is empty", output_name)

        participants = _extract_participants(events)

        # Compute segment elapsed offsets for diarization alignment
        seg_offsets = [0]
        for ev in events:
            if ev.get("type") == "segment_boundary":
                seg_offsets.append(int(ev.get("elapsed", 0)))
        while len(seg_offsets) < n_segments:
            seg_offsets.append(seg_offsets[-1] if seg_offsets else 0)

        # Estimate ctx from the largest segment (GGUF needs this at load time)
        segment_events = _extract_segment_events(events, n_segments)

        # Apply speaker labels per segment
        for i, seg_evs in enumerate(segment_events):
            segment_events[i] = _apply_speaker_labels(
                seg_evs,
                session_dir,
                segment=i + 1,
                segment_elapsed_offset=seg_offsets[i],
            )

        # Reconstruct a full labeled event list with boundary markers
        # re-inserted in their original positions, for use by the HTML
        # renderer (the per-segment labeling loop above writes into
        # segment_events copies; the original `events` list still lacks
        # speaker fields).
        _boundaries = [ev for ev in events if ev.get("type") == "segment_boundary"]
        labeled_events: list[dict] = []
        for _i, _seg_evs in enumerate(segment_events):
            labeled_events.extend(_seg_evs)
            if _i < len(_boundaries):
                labeled_events.append(_boundaries[_i])

        max_tokens = 0
        for seg_evs in segment_events:
            sp, uc, _ = _build_prompt(seg_evs)
            max_tokens = max(max_tokens, _estimate_tokens(sp + uc))
        ctx_size = _compute_ctx_size(max_tokens)

        try:
            be = _create_backend(backend, model=model, ctx_size=ctx_size)
        except (ValueError, FileNotFoundError) as exc:
            return _write_error_summary(session_dir, str(exc), output_name)

        _progress(f"Loading summarization model ({be.name})…")
        be.load()
        try:
            seg_summaries: list[str] = []
            for i, seg_evs in enumerate(segment_events, 1):
                seg_name = f"summary_seg{i}.md"
                if not seg_evs:
                    placeholder = "## Summary\n\nNo speech detected in this segment.\n"
                    validate_legacy_output(session_dir, seg_name).write_text(
                        placeholder, encoding="utf-8"
                    )
                    continue
                _progress(f"Summarizing segment {i}/{n_segments}…")
                _, seg_text = _summarize_events(
                    session_dir,
                    seg_evs,
                    seg_name,
                    be,
                )
                if seg_text:
                    seg_summaries.append(seg_text)
                else:
                    placeholder = "## Summary\n\nNo speech detected in this segment.\n"
                    validate_legacy_output(session_dir, seg_name).write_text(
                        placeholder, encoding="utf-8"
                    )

            if not seg_summaries:
                return _write_error_summary(
                    session_dir, "No segments produced output", output_name
                )

            # Synthesis pass: merge segment summaries into one cohesive summary
            _progress(f"Synthesizing {len(seg_summaries)} segments…")
            separator = "\n\n---\n\n"
            synthesis_input = separator.join(
                f"### Segment {i}\n\n{s}" for i, s in enumerate(seg_summaries, 1)
            )
            t0 = time.monotonic()
            synthesis_prompt = (
                _SYNTHESIS_PROMPT
                + _permanent_context_block()
                + _validated_task_guidance(session_dir)
            )
            raw_overall, overall_tokens = be.generate(synthesis_prompt, synthesis_input)
            synthesis_seconds = time.monotonic() - t0
        finally:
            be.close()

        overall_text = _strip_reasoning(raw_overall) or raw_overall
        overall_words = len(overall_text.split())
        # Compute total transcript words across all segments
        total_transcript_words = 0
        for seg_evs in segment_events:
            _, uc, _ = _build_prompt(seg_evs)
            total_transcript_words += len(uc.split())

        participants_line = (
            f"participants: {', '.join(participants)} · " if participants else ""
        )
        footer = (
            f"\n\n---\n"
            f"*{FOOTER_MARKER} · "
            f"provenance: unknown legacy · source: original transcript · "
            f"model: {be.name} · "
            f"{total_transcript_words} words transcribed, "
            f"summarized in {overall_words} words · "
            f"{overall_tokens} tokens used · "
            f"{be.footer_info} · "
            f"{synthesis_seconds:.1f}s · "
            f"{participants_line}"
            f"{n_segments} segments synthesized*\n"
        )
        overall_text += footer

        summary_path = validate_legacy_output(session_dir, output_name)
        summary_path.write_text(overall_text, encoding="utf-8")

        _progress(
            f"Summary complete — {overall_words} words, "
            f"{synthesis_seconds:.1f}s ({be.name})"
        )
        postprocess._sync_to_obsidian(summary_path, session_dir.name, obsidian_dir)
        postprocess._render_html_report(
            session_dir,
            overall_text,
            labeled_events,
            stats={
                "model": be.name,
                "backend_info": be.footer_info,
                "transcript_words": total_transcript_words,
                "summary_words": overall_words,
                "total_tokens": overall_tokens,
                "summarize_seconds": synthesis_seconds,
                "n_segments": n_segments,
            },
        )
        return summary_path

    except Exception:
        log.exception("Multi-segment summarization failed")
        try:
            return _write_error_summary(
                session_dir, "Unexpected error — see logs", output_name
            )
        except Exception:
            return None


# Explicit original-source closure; canonical projections are never inferred.


def _create_backend(*args, **kwargs):
    """Use the configured facade seam, including existing worker bindings."""
    from scarecrow import summarizer

    return summarizer._create_backend(*args, **kwargs)
