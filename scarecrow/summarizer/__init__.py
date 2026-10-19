"""Session summarizer — generates summary.md from transcript.jsonl using a local LLM.

Supports two backends:
- **gguf** (default): llama-cpp-python with GGUF model files.
- **mlx**: mlx-vlm for Apple Silicon native inference with optional TurboQuant
  KV-cache compression.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .backends import (
    _create_backend as _create_backend,
)
from .backends import (
    _generate as _generate,
)
from .backends import (
    _GgufBackend as _GgufBackend,
)
from .backends import (
    _MlxBackend as _MlxBackend,
)
from .backends import (
    _strip_reasoning as _strip_reasoning,
)
from .backends import (
    _write_error_summary as _write_error_summary,
)
from .events import (
    _compute_ctx_size as _compute_ctx_size,
)
from .events import (
    _estimate_tokens as _estimate_tokens,
)
from .footer import (
    FOOTER_MARKER as FOOTER_MARKER,
)
from .footer import (
    _parse_footer_stats as _parse_footer_stats,
)
from .footer import (
    _split_summary_footer as _split_summary_footer,
)
from .footer import (
    log as log,
)
from .generation import GenerationAdmission, generate_summary_version
from .gguf_discovery import (
    _MODEL_PATTERNS as _MODEL_PATTERNS,
)
from .gguf_discovery import (
    _discover_gguf as _discover_gguf,
)
from .gguf_discovery import (
    _model_name_from_gguf as _model_name_from_gguf,
)
from .gguf_discovery import (
    _resolve_configured_gguf as _resolve_configured_gguf,
)
from .incomplete_reasons import (
    clear_unavailable,
    note_unavailable,
)
from .incomplete_reasons import (
    last_unavailable_reason as last_unavailable_reason,
)
from .prompts import (
    _build_prompt as _build_prompt,
)
from .prompts import (
    _fmt_duration as _fmt_duration,
)
from .prompts import (
    _load_permanent_context as _load_permanent_context,
)
from .prompts import (
    _permanent_context_block as _permanent_context_block,
)
from .prompts import (
    _permanent_context_path as _permanent_context_path,
)
from .segments import (
    _extract_segment_events as _extract_segment_events,
)
from .segments import (
    _summarize_events as _summarize_events,
)
from .targeted_edits import apply_targeted_edits as apply_targeted_edits

__all__ = [
    "FOOTER_MARKER",
    "_MODEL_PATTERNS",
    "_GgufBackend",
    "_MlxBackend",
    "_build_prompt",
    "_compute_ctx_size",
    "_create_backend",
    "_discover_gguf",
    "_estimate_tokens",
    "_extract_segment_events",
    "_fmt_duration",
    "_generate",
    "_load_permanent_context",
    "_model_name_from_gguf",
    "_parse_footer_stats",
    "_permanent_context_block",
    "_permanent_context_path",
    "_resolve_configured_gguf",
    "_split_summary_footer",
    "_strip_reasoning",
    "_summarize_events",
    "_write_error_summary",
    "apply_targeted_edits",
    "last_unavailable_reason",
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
    A None result records its reason for ``last_unavailable_reason``.
    """
    from .backends import current_summary_binding

    clear_unavailable()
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
            return note_unavailable("admission_required", progress_callback)
        legacy_address(session_dir, output_name)
        if not (session_dir / "transcript.jsonl").is_file():
            return note_unavailable("transcript_required", progress_callback)
        return _legacy_result(
            run_legacy(
                legacy_summary.summarize_session,
                session_dir,
                obsidian_dir=obsidian_dir,
                model=model,
                output_name=output_name,
                backend=backend,
                progress_callback=progress_callback,
            )
        )

    if store is None or admission is None:
        return note_unavailable("admission_required", progress_callback)
    value = admission.to_dict()
    if store.validate_address(value["recording_id"]) != session_dir.resolve():
        raise ValueError("recording_address_mismatch")
    binding = current_summary_binding()
    if owner is None and binding is not None:
        job, _, owner = binding
        if job.to_payload() != value["job"]:
            raise ValueError("bound_job_mismatch")
    if owner is None:
        return note_unavailable("owner_required", progress_callback)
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
        code = "selection_rejected" if outcome.code == "ok" else outcome.code
        return note_unavailable(code, progress_callback)
    return session_dir / "summary_versions" / outcome.version.version_id / "summary.md"


def _legacy_result(path: Path | None) -> Path | None:
    if path is None:
        note_unavailable("legacy_generation_failed")
    return path


def summarize_session_segments(
    session_dir: Path, n_segments: int, **kwargs
) -> Path | None:
    """Use every admitted segment; a stale caller count cannot truncate input."""
    from .backends import current_summary_binding

    clear_unavailable()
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
            return note_unavailable(
                "transcript_required", kwargs.get("progress_callback")
            )
        options = {
            k: v
            for k, v in kwargs.items()
            if k
            in ("obsidian_dir", "model", "output_name", "backend", "progress_callback")
        }
        return _legacy_result(
            run_legacy(
                lambda root, **opts: legacy_summary.summarize_session_segments(
                    root, n_segments, **opts
                ),
                session_dir,
                **options,
            )
        )
    return summarize_session(session_dir, **kwargs)
