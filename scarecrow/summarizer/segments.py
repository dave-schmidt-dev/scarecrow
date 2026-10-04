"""
Per-segment summarization: segment-event slicing and single-segment backend-driven
summarization, built on prompts and backends.
"""

from __future__ import annotations

from pathlib import Path

from .backends import _GgufBackend, _MlxBackend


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
    return segments


def _summarize_events(
    session_dir: Path,
    events: list[dict],
    output_name: str,
    be: _GgufBackend | _MlxBackend,
) -> tuple[Path | None, str]:
    """Legacy write seam is closed; admitted generation owns segment calls."""
    from scarecrow.legacy_summary.pipeline import legacy_outputs
    from scarecrow.legacy_summary.segments import _summarize_events as legacy_summarize

    with legacy_outputs(session_dir, output_name):
        return legacy_summarize(session_dir, events, output_name, be)
