"""
Save and compare replay results against a persisted .baseline JSON file: segment count,
word-count tolerance, and per-segment Jaccard similarity.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from scarecrow.config import Config

from .segment_types import BaselineFile, SegmentResult

# ---------------------------------------------------------------------------
# Baseline save / compare
# ---------------------------------------------------------------------------


def baseline_path(wav_path: Path) -> Path:
    return wav_path.with_suffix(".baseline")


def save_baseline(
    wav_path: Path,
    source: str,
    cfg: Config,
    segments: list[SegmentResult],
) -> None:
    """Write results to a .baseline JSON file."""
    silence_threshold = (
        cfg.SYS_VAD_SILENCE_THRESHOLD if source == "sys" else cfg.VAD_SILENCE_THRESHOLD
    )
    min_silence_ms = (
        cfg.SYS_VAD_MIN_SILENCE_MS if source == "sys" else cfg.VAD_MIN_SILENCE_MS
    )

    baseline: BaselineFile = {
        "source": source,
        "wav_file": str(wav_path),
        "silence_threshold": silence_threshold,
        "min_silence_ms": min_silence_ms,
        "segments": segments,
        "total_words": sum(s["words"] for s in segments),
    }
    out = baseline_path(wav_path)
    out.write_text(json.dumps(baseline, indent=2))
    print(f"\nBaseline saved: {out}")


def _jaccard(a: str, b: str) -> float:
    """Word-level Jaccard similarity between two strings."""
    wa = set(a.lower().split())
    wb = set(b.lower().split())
    if not wa and not wb:
        return 1.0
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def check_baseline(
    wav_path: Path,
    segments: list[SegmentResult],
) -> bool:
    """Compare segments against a saved baseline. Returns True if pass."""
    bp = baseline_path(wav_path)
    if not bp.exists():
        print(
            f"\nNo baseline found at {bp}. Run --save-baseline first.",
            file=sys.stderr,
        )
        return False

    baseline: BaselineFile = json.loads(bp.read_text())
    expected = baseline["segments"]
    expected_words = baseline["total_words"]

    print(f"\nBaseline: {bp}")
    passed = True
    fail_reasons = []

    # Segment count must match exactly
    if len(segments) != len(expected):
        fail_reasons.append(
            f"  Segment count mismatch: got {len(segments)}, expected {len(expected)}"
        )
        passed = False

    # Total word count within 10%
    got_words = sum(s["words"] for s in segments)
    if expected_words > 0:
        word_diff = abs(got_words - expected_words) / expected_words
        if word_diff > 0.10:
            fail_reasons.append(
                f"  Word count out of tolerance: got {got_words}, "
                f"expected {expected_words} (diff {word_diff:.1%} > 10%)"
            )
            passed = False

    # Per-segment text similarity (only when both have text)
    n_compare = min(len(segments), len(expected))
    low_sim_segs = []
    for i in range(n_compare):
        got_text = segments[i].get("text", "")
        exp_text = expected[i].get("text", "")
        if not got_text and not exp_text:
            continue
        sim = _jaccard(got_text, exp_text)
        if sim < 0.8:
            low_sim_segs.append((i + 1, sim, got_text[:60], exp_text[:60]))

    if low_sim_segs:
        passed = False
        for seg_i, sim, got, exp in low_sim_segs:
            fail_reasons.append(
                f"  Segment {seg_i} Jaccard similarity {sim:.2f} < 0.80\n"
                f"    Got:      {got!r}\n"
                f"    Expected: {exp!r}"
            )

    # Print result
    if passed:
        print("PASS — results match baseline within tolerance.")
        print(f"  Segments: {len(segments)}/{len(expected)}")
        if expected_words > 0:
            print(f"  Words: {got_words}/{expected_words}")
    else:
        print("FAIL — baseline mismatch:")
        for r in fail_reasons:
            print(r)

    return passed
