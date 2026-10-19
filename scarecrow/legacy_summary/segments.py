"""
Per-segment summarization: segment-event slicing and single-segment backend-driven
summarization, built on prompts and backends.
"""

from __future__ import annotations

import time
from pathlib import Path

from scarecrow.atomic_io import atomic_write_text
from scarecrow.summarizer.backends import _GgufBackend, _MlxBackend
from scarecrow.summarizer.footer import FOOTER_MARKER, log
from scarecrow.summarizer.prompts import _build_prompt


def _extract_segment_events(events: list[dict], n_segments: int) -> list[list[dict]]:
    """Split *events* into per-segment lists at segment_boundary markers."""
    segments: list[list[dict]] = [[]]
    for ev in events:
        if ev.get("type") == "segment_boundary":
            segments.append([])
        else:
            segments[-1].append(ev)
    # Pad if fewer boundaries than expected
    while len(segments) < n_segments:
        segments.append([])
    return segments[:n_segments]


def _summarize_events(
    session_dir: Path,
    events: list[dict],
    output_name: str,
    be: _GgufBackend | _MlxBackend,
) -> tuple[Path | None, str]:
    """Summarize a list of events and write to *output_name*.

    Returns (path, summary_text).  The backend must already be loaded.
    """
    system_prompt, user_content, _ = _build_prompt(events)
    if not user_content.strip():
        return None, ""

    t0 = time.monotonic()
    summary_text, total_tokens = be.generate(system_prompt, user_content)
    elapsed = time.monotonic() - t0

    transcript_words = len(user_content.split())
    summary_words = len(summary_text.split())
    footer = (
        f"\n\n---\n"
        f"*{FOOTER_MARKER} · "
        f"provenance: unknown legacy · source: original transcript · "
        f"model: {be.name} · "
        f"{transcript_words} words transcribed, "
        f"summarized in {summary_words} words · "
        f"{total_tokens} tokens used · "
        f"{be.footer_info} · "
        f"{elapsed:.1f}s*\n"
    )
    summary_text += footer

    from .pipeline import validate_legacy_output

    out_path = validate_legacy_output(session_dir, output_name)
    atomic_write_text(out_path, summary_text)
    log.info("Segment summary written to %s", out_path)
    return out_path, summary_text
