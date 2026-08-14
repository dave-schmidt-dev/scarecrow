"""Tests for the device-switch triage analyzer (scripts/analyze_device_switch.py).

The overlap metric decides whether the owner concludes "duplicate speech on
both channels still happens after the capture unification" — a wrong run length
would either manufacture that bug or hide it, and neither shows up as a crash.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from analyze_device_switch import (  # noqa: E402
    _is_filler,
    _words,
    analyze,
    jaccard,
    load_session,
    longest_common_run,
)


def _transcript(tmp_path: Path, events: list[dict]) -> Path:
    path = tmp_path / "transcript.jsonl"
    path.write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# Overlap metrics
# ---------------------------------------------------------------------------


def test_longest_common_run_requires_contiguity() -> None:
    """Scattered shared words are not bleed. This is exactly the bug fixed in
    F10 (2026-06-30): matching against an unordered word bag let common words
    trip the run counter."""
    mic = _words("the cat sat on the mat")
    sysx = _words("the dog and the bird on a mat")

    assert longest_common_run(mic, sysx) == 1


def test_longest_common_run_finds_a_real_bleed_span() -> None:
    mic = _words("okay so we're looking at the last")
    sysx = _words("okay so we're looking at the last thirty days snapshot")

    # 8, not 7: the apostrophe in "we're" is a non-alnum separator, so _words
    # yields "we" + "re". Both sides tokenize identically, so the metric is
    # consistent — but any hand-counted expectation here must account for it.
    assert longest_common_run(mic, sysx) == 8


def test_longest_common_run_handles_empty() -> None:
    assert longest_common_run([], _words("anything")) == 0
    assert longest_common_run(_words("anything"), []) == 0


def test_jaccard_is_order_independent() -> None:
    assert jaccard(_words("a b c"), _words("c b a")) == 1.0
    assert jaccard(_words("a b"), _words("c d")) == 0.0


# ---------------------------------------------------------------------------
# Filler detection
# ---------------------------------------------------------------------------


def test_filler_matches_the_known_hallucination_fragments() -> None:
    for text in ("mm", "Mhm", "mmhmm", "yup", "okay"):
        assert _is_filler(text), text


def test_real_speech_is_not_filler() -> None:
    assert not _is_filler("okay so we're looking at the last thirty days")
    assert not _is_filler("")


# ---------------------------------------------------------------------------
# Session parsing
# ---------------------------------------------------------------------------


def test_load_session_pairs_switch_gap_start_and_end(tmp_path: Path) -> None:
    path = _transcript(
        tmp_path,
        [
            {"type": "session_start", "timestamp": "2026-08-14T10:00:00"},
            {
                "type": "device_switch_gap",
                "phase": "start",
                "gap_id": "g1",
                "timestamp": "2026-08-14T10:00:10",
            },
            {
                "type": "device_switch_gap",
                "phase": "end",
                "gap_id": "g1",
                "outcome": "completed",
                "timestamp": "2026-08-14T10:00:12",
            },
            {
                "type": "transcript",
                "source": "mic",
                "text": "mhm",
                "elapsed": 11,
                "timestamp": "2026-08-14T10:00:11",
            },
        ],
    )

    entries, switches = load_session(path)

    assert [e.source for e in entries] == ["mic"]
    assert len(switches) == 1
    assert switches[0].outcome == "completed"
    assert (switches[0].end - switches[0].start).total_seconds() == 2  # type: ignore[operator]


def test_load_session_survives_malformed_lines(tmp_path: Path) -> None:
    path = tmp_path / "transcript.jsonl"
    path.write_text(
        "not json\n"
        + json.dumps([1, 2, 3])  # valid JSON, wrong shape
        + "\n"
        + json.dumps(
            {
                "type": "transcript",
                "source": "sys",
                "text": "hello",
                "timestamp": "2026-08-14T10:00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    entries, switches = load_session(path)

    assert len(entries) == 1
    assert switches == []


def test_unended_switch_still_reported(tmp_path: Path) -> None:
    """A session killed mid-switch has a start with no end — that is precisely
    the window under investigation, so it must not be dropped."""
    path = _transcript(
        tmp_path,
        [
            {
                "type": "device_switch_gap",
                "phase": "start",
                "gap_id": "g1",
                "timestamp": "2026-08-14T10:00:10",
            }
        ],
    )

    _entries, switches = load_session(path)

    assert len(switches) == 1
    assert switches[0].end is None


# ---------------------------------------------------------------------------
# analyze() — top-level orchestration, malformed/missing-input handling.
# ---------------------------------------------------------------------------


def test_analyze_missing_transcript_reports_error(tmp_path: Path, capsys) -> None:
    """A session directory with no transcript.jsonl at all (wrong path, or a
    session that never got that far) must fail loudly on stderr with a
    non-zero exit, not crash or silently print nothing."""
    session_dir = tmp_path / "2026-08-14_10-00-00"
    session_dir.mkdir()

    rc = analyze(session_dir, window=15.0)

    assert rc == 1
    assert "No transcript.jsonl" in capsys.readouterr().err


def test_analyze_session_without_switches_is_reported_not_silent(
    tmp_path: Path, capsys
) -> None:
    """A session that never exercised a device switch answers neither triage
    question — it must say so plainly rather than exiting with no output."""
    session_dir = tmp_path / "2026-08-14_10-00-00"
    session_dir.mkdir()
    _transcript(
        session_dir,
        [
            {
                "type": "transcript",
                "source": "mic",
                "text": "hello there",
                "elapsed": 1,
                "timestamp": "2026-08-14T10:00:01",
            }
        ],
    )

    rc = analyze(session_dir, window=15.0)

    out = capsys.readouterr().out
    assert rc == 0
    assert "No device_switch_gap events" in out
