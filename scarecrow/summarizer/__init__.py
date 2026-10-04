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
from collections.abc import Callable
from pathlib import Path

from scarecrow import config  # noqa: F401
from scarecrow.task_review import load_task_review  # noqa: F401

from .backends import _REASONING_ONLY_PLACEHOLDER as _REASONING_ONLY_PLACEHOLDER
from .backends import _create_backend as _create_backend
from .backends import _generate as _generate
from .backends import _GgufBackend as _GgufBackend
from .backends import _load_model as _load_model
from .backends import _MlxBackend as _MlxBackend
from .backends import _redacted_digest as _redacted_digest
from .backends import _strip_reasoning as _strip_reasoning
from .backends import _write_error_summary as _write_error_summary
from .events import _IGNORED_EVENT_TYPES as _IGNORED_EVENT_TYPES
from .events import _apply_speaker_labels as _apply_speaker_labels
from .events import _compute_ctx_size as _compute_ctx_size
from .events import _estimate_tokens as _estimate_tokens
from .events import _extract_participants as _extract_participants
from .events import _read_events as _read_events
from .footer import _FOOTER_STATS_RE as _FOOTER_STATS_RE
from .footer import FOOTER_MARKER as FOOTER_MARKER
from .footer import _parse_footer_stats as _parse_footer_stats
from .footer import _split_summary_footer as _split_summary_footer
from .footer import log as log
from .generation import GenerationAdmission as GenerationAdmission
from .generation import GenerationOutcome as GenerationOutcome
from .generation import admit_generation as admit_generation
from .generation import generate_summary_version as generate_summary_version
from .generation import publish_human_revision as publish_human_revision
from .generation import reexport_summary_version as reexport_summary_version
from .gguf_discovery import _MODEL_PATTERNS as _MODEL_PATTERNS
from .gguf_discovery import _discover_gguf as _discover_gguf
from .gguf_discovery import _model_name_from_gguf as _model_name_from_gguf
from .gguf_discovery import _pick_gguf_candidate as _pick_gguf_candidate
from .gguf_discovery import _resolve_configured_gguf as _resolve_configured_gguf
from .gguf_discovery import _resolve_standard_gguf as _resolve_standard_gguf
from .postprocess import _generate_pdf as _generate_pdf
from .postprocess import _render_html_report as _render_html_report
from .postprocess import _sync_to_obsidian as _sync_to_obsidian
from .prompts import _PERMANENT_CONTEXT_FILENAME as _PERMANENT_CONTEXT_FILENAME
from .prompts import _SYNTHESIS_PROMPT as _SYNTHESIS_PROMPT
from .prompts import _SYSTEM_PROMPT_TEMPLATE as _SYSTEM_PROMPT_TEMPLATE
from .prompts import _build_prompt as _build_prompt
from .prompts import _fmt_duration as _fmt_duration
from .prompts import _load_permanent_context as _load_permanent_context
from .prompts import _permanent_context_block as _permanent_context_block
from .prompts import _permanent_context_path as _permanent_context_path
from .prompts import _scale_prompt as _scale_prompt
from .prompts import _strip_speaker_prefixes as _strip_speaker_prefixes
from .prompts import _targeted_edit_prompt as _targeted_edit_prompt
from .prompts import _validated_task_guidance as _validated_task_guidance
from .segments import _extract_segment_events as _extract_segment_events
from .segments import _summarize_events as _summarize_events
from .targeted_edits import admit_targeted_edit as admit_targeted_edit
from .targeted_edits import apply_targeted_edits as apply_targeted_edits
from .versions import list_summary_versions as list_summary_versions
from .versions import read_summary_version as read_summary_version

__all__ = [
    "FOOTER_MARKER",
    "_FOOTER_STATS_RE",
    "_IGNORED_EVENT_TYPES",
    "_MODEL_PATTERNS",
    "_PERMANENT_CONTEXT_FILENAME",
    "_REASONING_ONLY_PLACEHOLDER",
    "_SYNTHESIS_PROMPT",
    "_SYSTEM_PROMPT_TEMPLATE",
    "GenerationAdmission",
    "GenerationOutcome",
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
    "admit_generation",
    "admit_targeted_edit",
    "apply_targeted_edits",
    "generate_summary_version",
    "list_summary_versions",
    "log",
    "publish_human_revision",
    "read_summary_version",
    "reexport_summary_version",
    "render_html_and_pdf_from_disk",
    "summarize_session",
    "summarize_session_segments",
]


def render_html_and_pdf_from_disk(
    session_dir: Path,
    *,
    obsidian_dir: Path | None = None,
    output_name: str = "summary.md",
    progress_callback: Callable | None = None,
    store=None,
    version_id: str | None = None,
    admission_id: str | None = None,
    expected_revision: int | None = None,
    select: bool = False,
    legacy: bool = False,
    summary_path: Path | None = None,
    html_renderer=None,
    pdf_adapter=None,
) -> bool:
    """Explicit re-export publishes a child; raw filenames never imply identity."""
    if (
        store is None
        and all(v is None for v in (version_id, admission_id, expected_revision))
        and not select
    ):
        from scarecrow import legacy_summary
        from scarecrow.legacy_summary.pipeline import (
            has_qualified_summary,
            run_legacy_export,
        )

        if has_qualified_summary(session_dir) and not legacy:
            if progress_callback:
                progress_callback(
                    "Export unavailable: explicit version admission required"
                )
            return False
        return run_legacy_export(
            legacy_summary.render_html_and_pdf_from_disk,
            session_dir,
            obsidian_dir=obsidian_dir,
            output_name=output_name,
            progress_callback=progress_callback,
            summary_path=summary_path,
        )

    from .generation import reexport_summary_version

    if (
        store is None
        or version_id is None
        or admission_id is None
        or expected_revision is None
    ):
        if progress_callback:
            progress_callback("Export unavailable: explicit version admission required")
        return False
    outcome = reexport_summary_version(
        store,
        session_dir.name,
        version_id,
        expected_revision=expected_revision,
        admission_id=admission_id,
        select=select,
        html_renderer=html_renderer,
        pdf_adapter=pdf_adapter,
    )
    return outcome.version is not None and outcome.code == "ok"


def summarize_session(
    session_dir: Path,
    *,
    obsidian_dir: Path | None = None,
    model: str | None = None,
    output_name: str = "summary.md",
    backend: str | None = None,
    progress_callback: Callable | None = None,
    store=None,
    admission: GenerationAdmission | None = None,
    owner=None,
    select: bool = False,
    legacy: bool = False,
    html_renderer=None,
    pdf_adapter=None,
) -> Path | None:
    """Consume an explicit frozen admission on the existing processing owner.

    Explicit qualified calls consume a frozen admission. Deliberate legacy
    callers use configured inference and contained, provenance-unknown derivatives.
    """
    from .backends import current_summary_binding

    if (
        store is None
        and admission is None
        and owner is None
        and not select
        and current_summary_binding() is None
    ):
        from scarecrow import legacy_summary
        from scarecrow.legacy_summary.pipeline import (
            has_qualified_summary,
            legacy_address,
            run_legacy,
        )

        if has_qualified_summary(session_dir) and not legacy:
            if progress_callback:
                progress_callback(
                    "Generation unavailable: qualified admission required"
                )
            return None
        legacy_address(session_dir, output_name)
        if not (session_dir / "transcript.jsonl").is_file():
            if progress_callback:
                progress_callback(
                    "Generation unavailable: original transcript required"
                )
            return None
        return run_legacy(
            legacy_summary.summarize_session,
            session_dir,
            obsidian_dir=obsidian_dir,
            model=model,
            output_name=output_name,
            backend=backend,
            progress_callback=progress_callback,
        )

    if store is None or admission is None:
        if progress_callback:
            progress_callback("Generation unavailable: qualified admission required")
        log.warning("Summary generation unavailable: admission_required")
        return None
    value = admission.to_dict()
    if store.validate_address(value["recording_id"]) != session_dir.resolve():
        raise ValueError("recording_address_mismatch")
    binding = current_summary_binding()
    if owner is None and binding is not None:
        job, _, owner = binding
        if job.to_payload() != value["job"]:
            raise ValueError("bound_job_mismatch")
    if owner is None:
        if progress_callback:
            progress_callback("Generation unavailable: existing owner required")
        return None
    outcome = generate_summary_version(
        store,
        admission,
        owner=owner,
        select=select,
        html_renderer=html_renderer,
        pdf_adapter=pdf_adapter,
        progress=progress_callback or (lambda _: None),
    )
    if outcome.version is None or outcome.code != "ok":
        return None
    return session_dir / "summary_versions" / outcome.version.version_id / "summary.md"


def summarize_session_segments(
    session_dir: Path, n_segments: int, **kwargs
) -> Path | None:
    """Use every admitted segment; a stale caller count cannot truncate input."""
    from .backends import current_summary_binding

    if n_segments <= 1:
        options = {
            "obsidian_dir": None,
            "model": None,
            "output_name": "summary.md",
            "backend": None,
            "progress_callback": None,
        }
        options.update(kwargs)
        return summarize_session(session_dir, **options)
    if current_summary_binding() is not None:
        return summarize_session(session_dir, **kwargs)
    if all(
        kwargs.get(k) is None for k in ("store", "admission", "owner")
    ) and not kwargs.get("select", False):
        from scarecrow import legacy_summary
        from scarecrow.legacy_summary.pipeline import (
            has_qualified_summary,
            legacy_address,
            run_legacy,
        )

        if has_qualified_summary(session_dir) and not kwargs.get("legacy", False):
            return summarize_session(session_dir, **kwargs)
        legacy_address(session_dir, kwargs.get("output_name", "summary.md"))
        if not (session_dir / "transcript.jsonl").is_file():
            if kwargs.get("progress_callback"):
                kwargs["progress_callback"](
                    "Generation unavailable: original transcript required"
                )
            return None
        options = {
            k: v
            for k, v in kwargs.items()
            if k
            in ("obsidian_dir", "model", "output_name", "backend", "progress_callback")
        }
        return run_legacy(
            lambda root, **opts: legacy_summary.summarize_session_segments(
                root, n_segments, **opts
            ),
            session_dir,
            **options,
        )
    return summarize_session(session_dir, **kwargs)
