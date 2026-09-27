"""Tests for ``scarecrow.segments`` — the stdlib-only segment-counting leaf.

Covers (Cluster 3, Phase C):

* Normal behaviour of ``_max_ondisk_segment`` and ``_count_segments``.
* The canonical strict error semantics: the leaf catches only
  :class:`json.JSONDecodeError` per line and lets an ``open()`` OSError
  **propagate** (it must NOT swallow it — that guard was intentionally moved
  out of the shared leaf and into the ``precompute_session`` call site).
* A companion test proving the C.2 wrap at ``precompute_session`` actually
  catches that propagated OSError and degrades gracefully.
* A leaf-purity guard run in a FRESH SUBPROCESS: importing ``scarecrow.segments``
  must not pull in any other ``scarecrow.*`` module.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from scarecrow import segments
from scarecrow.speaker_bootstrap import PrecomputeOutcome

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _write_transcript(session_dir: Path, events: list[dict]) -> Path:
    transcript = session_dir / "transcript.jsonl"
    with transcript.open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")
    return transcript


# ---------------------------------------------------------------------------
# _max_ondisk_segment — normal behaviour
# ---------------------------------------------------------------------------


def test_max_ondisk_segment_empty_dir_returns_one(tmp_path: Path) -> None:
    """A session with no audio files floors at segment 1."""
    assert segments._max_ondisk_segment(tmp_path) == 1


def test_max_ondisk_segment_picks_highest_across_mic_and_sys(tmp_path: Path) -> None:
    """The highest ``_seg{N}`` across both mic and sys files (wav or flac) wins."""
    (tmp_path / "audio_seg1.wav").write_bytes(b"RIFF")
    (tmp_path / "audio_seg3.wav").write_bytes(b"RIFF")  # highest mic
    (tmp_path / "audio_sys_seg2.flac").write_bytes(b"fLaC")
    assert segments._max_ondisk_segment(tmp_path) == 3


def test_max_ondisk_segment_reads_sys_flac_only(tmp_path: Path) -> None:
    """A sys-only ``.flac`` segment is counted (pattern covers both codecs)."""
    (tmp_path / "audio_sys_seg4.flac").write_bytes(b"fLaC")
    assert segments._max_ondisk_segment(tmp_path) == 4


# ---------------------------------------------------------------------------
# _count_segments — normal behaviour
# ---------------------------------------------------------------------------


def test_count_segments_tallies_boundaries(tmp_path: Path) -> None:
    """Two ``segment_boundary`` events → 3 segments (starts at 1)."""
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "transcript", "text": "a"},
            {"type": "segment_boundary"},
            {"type": "transcript", "text": "b"},
            {"type": "segment_boundary"},
        ],
    )
    assert segments._count_segments(transcript) == 3


def test_count_segments_reconciles_against_ondisk_audio(tmp_path: Path) -> None:
    """A silent bump writes no ``segment_boundary`` but does write
    ``audio_seg{N}.wav``; reconciliation against the on-disk tally recovers the
    true count that a boundary-only tally would miss."""
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "transcript", "text": "a"},
            {"type": "sys_source_changed", "source": "user"},  # bump, no boundary
        ],
    )
    (tmp_path / "audio_seg2.wav").write_bytes(b"RIFF")  # the bumped segment
    assert segments._count_segments(transcript) == 2


def test_count_segments_skips_malformed_json_line(tmp_path: Path) -> None:
    """A malformed transcript line is skipped (only JSONDecodeError caught),
    never fatal, and does not perturb the tally."""
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        '{"type": "segment_boundary"}\n'
        "this is not json{{{\n"
        '{"type": "transcript", "text": "b"}\n',
        encoding="utf-8",
    )
    assert segments._count_segments(transcript) == 2


# ---------------------------------------------------------------------------
# Strict error semantics — OSError from the leaf PROPAGATES (not swallowed)
# ---------------------------------------------------------------------------


def test_count_segments_propagates_open_oserror(tmp_path: Path) -> None:
    """The leaf must NOT swallow an ``open()`` OSError. Pointing the transcript
    path at a directory makes ``Path.open()`` raise ``IsADirectoryError`` (an
    OSError subclass); it must propagate out of the leaf unchanged, pinning the
    canonical strict semantics chosen in C.1."""
    bogus = tmp_path / "transcript.jsonl"
    bogus.mkdir()  # a directory, not a file → open() raises IsADirectoryError
    with pytest.raises(OSError):
        segments._count_segments(bogus)


# ---------------------------------------------------------------------------
# Companion: the C.2 wrap at precompute_session catches the propagated OSError
# ---------------------------------------------------------------------------


def test_precompute_session_degrades_on_transcript_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With the leaf now letting OSError propagate, ``precompute_session`` must
    still degrade gracefully rather than crash. Simulate a transient read
    failure from ``_count_segments`` and assert the C.2 wrap catches it: the
    call returns (a normal ``PrecomputeResult``, here FAILED because diarization
    is stubbed out), surfaces a warning, and does not raise OSError."""
    from scarecrow import speaker_bootstrap

    # A readable transcript so downstream _read_events is unaffected; the only
    # OSError source is the monkeypatched _count_segments below.
    _write_transcript(tmp_path, [{"type": "note", "tag": "SPEAKERS", "text": "x"}])
    # On-disk audio so the fallback tally (_max_ondisk_segment) yields > 1.
    (tmp_path / "audio_seg2.wav").write_bytes(b"RIFF")

    def _raise_oserror(_transcript: Path) -> int:
        raise OSError("simulated transient transcript read failure")

    monkeypatch.setattr(speaker_bootstrap.precompute, "_count_segments", _raise_oserror)
    # Stub diarization so the run terminates deterministically without models.
    monkeypatch.setattr(
        speaker_bootstrap.precompute, "diarize_session", lambda *a, **k: False
    )

    with caplog.at_level(logging.WARNING, logger="scarecrow.speaker_bootstrap"):
        # force=True bypasses skip-if-done so the _count_segments call is reached.
        result = speaker_bootstrap.precompute_session(tmp_path, force=True)

    # The wrap caught the OSError — we got a result object, not an exception.
    assert result.outcome == PrecomputeOutcome.FAILED
    assert any(
        "Could not read transcript" in rec.getMessage() for rec in caplog.records
    ), "precompute_session should surface the swallowed transcript read failure"


# ---------------------------------------------------------------------------
# Leaf-purity guard — fresh subprocess, no sibling scarecrow modules loaded
# ---------------------------------------------------------------------------


def test_segments_is_a_pure_stdlib_leaf() -> None:
    """Importing ``scarecrow.segments`` in a FRESH interpreter must not import
    any other ``scarecrow.*`` module. Checked in a subprocess (not in-process
    introspection) because sibling modules are already loaded in the test
    interpreter. This pins the leaf-purity contract that lets both call sites
    import it without triggering ``__main__``'s ``configure_runtime_environment``
    import-time side effects."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, scarecrow.segments; "
            "print([m for m in sys.modules "
            "if m.startswith('scarecrow.') and m != 'scarecrow.segments'])",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    leaked = proc.stdout.strip()
    assert leaked == "[]", (
        f"scarecrow.segments pulled in sibling scarecrow modules: {leaked}\n"
        f"stderr: {proc.stderr}"
    )
