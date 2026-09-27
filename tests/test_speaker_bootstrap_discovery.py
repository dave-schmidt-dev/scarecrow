"""discover_sessions and is_live_session behavior."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from scarecrow.speaker_bootstrap import (
    discover_sessions,
    is_live_session,
)
from tests._speaker_bootstrap_support import (
    _complete_transcript,
    _touch_audio,
    _write_transcript,
)

# ---------------------------------------------------------------------------
# 1. Empty recordings dir → []
# ---------------------------------------------------------------------------


class TestDiscoverSessionsEmpty:
    def test_empty_recordings_dir_returns_empty(self, tmp_path: Path) -> None:
        assert discover_sessions(tmp_path) == []

    def test_nonexistent_recordings_dir_returns_empty(self, tmp_path: Path) -> None:
        assert discover_sessions(tmp_path / "does_not_exist") == []


# ---------------------------------------------------------------------------
# 2. Eligible session included
# ---------------------------------------------------------------------------


class TestDiscoverSessionsEligible:
    def test_eligible_session_included(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-01_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        _touch_audio(sess)

        result = discover_sessions(tmp_path)
        assert result == [sess]

    def test_audio_sys_flac_qualifies(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-01_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        (sess / "audio_sys.flac").touch()

        result = discover_sessions(tmp_path)
        assert result == [sess]

    def test_segment_audio_qualifies(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-01_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        (sess / "audio_seg2.flac").touch()

        result = discover_sessions(tmp_path)
        assert result == [sess]


# ---------------------------------------------------------------------------
# 3. Live session excluded (no session_end)
# ---------------------------------------------------------------------------


class TestDiscoverSessionsLiveExcluded:
    def test_live_session_excluded(self, tmp_path: Path) -> None:
        """Live session (transcript present but no session_end) must be excluded."""
        sess = tmp_path / "2026-01-02_10-00-00"
        sess.mkdir()
        # No session_end event
        _write_transcript(sess, [{"type": "transcript", "text": "hello"}])
        _touch_audio(sess)

        result = discover_sessions(tmp_path)
        assert result == [], "Live sessions must never be returned by discover_sessions"

    def test_eligible_session_not_excluded(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-02_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        _touch_audio(sess)

        result = discover_sessions(tmp_path)
        assert len(result) == 1


# ---------------------------------------------------------------------------
# 4. Session missing audio → excluded
# ---------------------------------------------------------------------------


class TestDiscoverSessionsMissingAudio:
    def test_missing_audio_excluded(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-03_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        # No audio file created

        assert discover_sessions(tmp_path) == []


# ---------------------------------------------------------------------------
# 5. Session missing transcript → excluded
# ---------------------------------------------------------------------------


class TestDiscoverSessionsMissingTranscript:
    def test_missing_transcript_excluded(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-04_10-00-00"
        sess.mkdir()
        _touch_audio(sess)
        # No transcript.jsonl

        assert discover_sessions(tmp_path) == []


# ---------------------------------------------------------------------------
# 6. --since filters by date
# ---------------------------------------------------------------------------


class TestDiscoverSessionsSince:
    def _make_session(self, parent: Path, name: str) -> Path:
        d = parent / name
        d.mkdir()
        _write_transcript(d, _complete_transcript())
        _touch_audio(d)
        return d

    def test_since_excludes_older(self, tmp_path: Path) -> None:
        from datetime import date

        old = self._make_session(tmp_path, "2025-12-31_10-00-00")  # noqa: F841
        new = self._make_session(tmp_path, "2026-01-15_10-00-00")

        result = discover_sessions(tmp_path, since=date(2026, 1, 1))
        assert result == [new]

    def test_since_includes_exact_date(self, tmp_path: Path) -> None:
        from datetime import date

        exact = self._make_session(tmp_path, "2026-01-01_10-00-00")

        result = discover_sessions(tmp_path, since=date(2026, 1, 1))
        assert result == [exact]

    def test_since_none_includes_all(self, tmp_path: Path) -> None:
        old = self._make_session(tmp_path, "2025-06-01_09-00-00")
        new = self._make_session(tmp_path, "2026-01-01_10-00-00")

        result = discover_sessions(tmp_path)
        assert set(result) == {old, new}


# ---------------------------------------------------------------------------
# 7. Explicit dirs: valid included, invalid warn-and-skipped
# ---------------------------------------------------------------------------


class TestDiscoverSessionsExplicitDirs:
    def test_valid_explicit_dir_included(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-01_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        _touch_audio(sess)

        result = discover_sessions(tmp_path, explicit_dirs=[sess])
        assert result == [sess]

    def test_invalid_explicit_dir_skipped_with_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        bad = tmp_path / "not-a-session"
        bad.mkdir()
        # No transcript, no audio

        with caplog.at_level(logging.WARNING, logger="scarecrow.speaker_bootstrap"):
            result = discover_sessions(tmp_path, explicit_dirs=[bad])

        assert result == []
        assert any("skipping" in r.message.lower() for r in caplog.records)

    def test_live_explicit_dir_skipped(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-01_10-00-00"
        sess.mkdir()
        _write_transcript(sess, [{"type": "transcript", "text": "hi"}])
        _touch_audio(sess)

        result = discover_sessions(tmp_path, explicit_dirs=[sess])
        assert result == []


# ---------------------------------------------------------------------------
# 8. Multiple sessions sorted ascending by name
# ---------------------------------------------------------------------------


class TestDiscoverSessionsSorted:
    def test_sorted_ascending(self, tmp_path: Path) -> None:
        names = [
            "2026-03-10_10-00-00",
            "2026-01-01_09-00-00",
            "2026-06-15_14-30-00",
        ]
        for name in names:
            d = tmp_path / name
            d.mkdir()
            _write_transcript(d, _complete_transcript())
            _touch_audio(d)

        result = discover_sessions(tmp_path)
        assert [p.name for p in result] == sorted(names)


# ---------------------------------------------------------------------------
# 9-12. is_live_session
# ---------------------------------------------------------------------------


class TestIsLiveSession:
    def test_no_session_end_returns_true(self, tmp_path: Path) -> None:
        """Transcript with no session_end → True (live)."""
        _write_transcript(tmp_path, [{"type": "transcript", "text": "hello"}])
        assert is_live_session(tmp_path) is True

    def test_session_end_present_returns_false(self, tmp_path: Path) -> None:
        """Transcript with session_end → False (complete)."""
        _write_transcript(tmp_path, _complete_transcript())
        assert is_live_session(tmp_path) is False

    def test_empty_transcript_returns_true(self, tmp_path: Path) -> None:
        """Empty transcript → True (defensive: no session_end yet)."""
        (tmp_path / "transcript.jsonl").write_text("", encoding="utf-8")
        assert is_live_session(tmp_path) is True

    def test_malformed_lines_tolerated_no_session_end(self, tmp_path: Path) -> None:
        """Malformed JSON lines are skipped; valid lines still checked."""
        lines = [
            "not valid json\n",
            '{"type": "transcript", "text": "hi"}\n',
            "{{broken}}\n",
        ]
        (tmp_path / "transcript.jsonl").write_text("".join(lines), encoding="utf-8")
        assert is_live_session(tmp_path) is True

    def test_malformed_lines_tolerated_with_session_end(self, tmp_path: Path) -> None:
        """Malformed lines before session_end don't prevent detection."""
        lines = [
            "not valid json\n",
            '{"type": "session_end", "elapsed": 30}\n',
        ]
        (tmp_path / "transcript.jsonl").write_text("".join(lines), encoding="utf-8")
        assert is_live_session(tmp_path) is False

    def test_no_transcript_file_returns_true(self, tmp_path: Path) -> None:
        """Missing transcript.jsonl treated as live."""
        assert is_live_session(tmp_path) is True
