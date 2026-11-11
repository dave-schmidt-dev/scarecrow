"""Final audio path selection, segment path helpers, rename, and I/O failures.

The Session FLAC compression mixin was deleted (no production caller); the
only permitted WAV deletion is the sample-exact verified one in
``scarecrow.session.audio_compaction`` (see test_wav_unlinking_mixin_is_gone).
"""

import json
from pathlib import Path

import pytest

from scarecrow.session import (
    Session,
)
from tests._session_support import _read_jsonl

# ---------------------------------------------------------------------------
# Final audio path
# ---------------------------------------------------------------------------


def test_final_audio_path_prefers_flac(tmp_path: Path) -> None:
    """final_audio_path must return FLAC path when it exists."""
    session = Session(base_dir=tmp_path)

    import numpy as np
    import soundfile as sf

    audio = np.zeros(16000, dtype=np.float32)
    # Historic recordings may carry a FLAC written by older builds.
    sf.write(session.audio_path.with_suffix(".flac"), audio, 16000, format="FLAC")

    assert session.final_audio_path.suffix == ".flac"
    session.finalize()


def test_final_audio_path_falls_back_to_wav(tmp_path: Path) -> None:
    """final_audio_path must return WAV path when no FLAC exists."""
    session = Session(base_dir=tmp_path)
    assert session.final_audio_path == session.audio_path
    session.finalize()


def test_rename_session(tmp_path: Path) -> None:
    """rename() must rename the session directory and update paths."""
    session = Session(base_dir=tmp_path)
    old_dir = session.session_dir

    session.rename("Huddle with Mike")

    assert not old_dir.exists()
    assert session.session_dir.exists()
    assert "huddle-with-mike" in session.session_dir.name
    assert old_dir.name in session.session_dir.name  # timestamp preserved
    session.finalize()


def test_rename_writes_event(tmp_path: Path) -> None:
    """rename() must write a session_renamed event."""
    session = Session(base_dir=tmp_path)
    session.rename("My Meeting")
    session.finalize()

    events = [
        json.loads(line)
        for line in session.transcript_path.read_text().strip().splitlines()
    ]
    renamed = [e for e in events if e["type"] == "session_renamed"]
    assert len(renamed) == 1
    assert renamed[0]["name"] == "My Meeting"
    assert renamed[0]["slug"] == "my-meeting"


def test_rename_slug_sanitization(tmp_path: Path) -> None:
    """rename() must sanitize special characters in the name."""
    session = Session(base_dir=tmp_path)
    session.rename("Q4 Planning: Budget & Goals!!!")

    assert "q4-planning-budget-goals" in session.session_dir.name
    session.finalize()


def test_rename_empty_name_is_noop(tmp_path: Path) -> None:
    """rename() with empty name must not rename."""
    session = Session(base_dir=tmp_path)
    old_dir = session.session_dir
    session.rename("")
    assert session.session_dir == old_dir
    session.finalize()


def test_rename_twice_replaces_slug(tmp_path: Path) -> None:
    """Calling rename() twice must replace the slug, not append."""
    session = Session(base_dir=tmp_path)
    session.rename("First Name")
    assert "first-name" in session.session_dir.name

    session.rename("Second Name")
    assert "second-name" in session.session_dir.name
    # Must NOT contain the old slug
    assert "first-name" not in session.session_dir.name
    # Timestamp prefix still there
    assert session.session_dir.name[:19].count("-") >= 4
    session.finalize()


# ---------------------------------------------------------------------------
# Segment path helpers
# ---------------------------------------------------------------------------


def test_audio_path_for_segment_1(tmp_path: Path) -> None:
    """Segment 1 returns the standard audio.wav path."""
    session = Session(base_dir=tmp_path)
    assert session.audio_path_for_segment(1) == session.session_dir / "audio.wav"
    session.finalize()


def test_audio_path_for_segment_2(tmp_path: Path) -> None:
    """Segment 2+ returns audio_segN.wav."""
    session = Session(base_dir=tmp_path)
    assert session.audio_path_for_segment(2) == session.session_dir / "audio_seg2.wav"
    assert session.audio_path_for_segment(3) == session.session_dir / "audio_seg3.wav"
    session.finalize()


def test_audio_sys_path_for_segment_1(tmp_path: Path) -> None:
    """Segment 1 returns the standard audio_sys.wav path."""
    session = Session(base_dir=tmp_path)
    expected = session.session_dir / "audio_sys.wav"
    assert session.audio_sys_path_for_segment(1) == expected
    session.finalize()


def test_audio_sys_path_for_segment_2(tmp_path: Path) -> None:
    """Segment 2+ returns audio_sys_segN.wav."""
    session = Session(base_dir=tmp_path)
    p = session.audio_sys_path_for_segment(2)
    assert p == session.session_dir / "audio_sys_seg2.wav"
    session.finalize()


def test_write_segment_boundary(tmp_path: Path) -> None:
    """write_segment_boundary writes a segment_boundary event."""
    session = Session(base_dir=tmp_path)
    session.write_segment_boundary(1, 3600)
    session.finalize()
    events = _read_jsonl(session.transcript_path)
    boundaries = [e for e in events if e["type"] == "segment_boundary"]
    assert len(boundaries) == 1
    assert boundaries[0]["segment"] == 1
    assert boundaries[0]["elapsed"] == 3600


# ---------------------------------------------------------------------------
# Session I/O failure handling
# ---------------------------------------------------------------------------


def test_same_second_sessions_get_distinct_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same-second sessions get distinct non-interleaved directories."""
    from datetime import datetime as real_datetime
    from unittest.mock import MagicMock

    import scarecrow.session
    from scarecrow.speaker_recall import _extract_tag

    fixed_dt = real_datetime(2026, 1, 15, 10, 0, 0)
    mock_datetime = MagicMock(spec=real_datetime)
    mock_datetime.now.return_value = fixed_dt
    monkeypatch.setattr(scarecrow.session.audio_layout, "datetime", mock_datetime)

    session1 = Session(base_dir=tmp_path)
    session2 = Session(base_dir=tmp_path)

    # (a) directories differ
    assert session1.session_dir != session2.session_dir

    # (b) second dir name ends with "-2"
    assert session2.session_dir.name.endswith("-2")

    # (c) writing distinct events leaves each transcript with only its own events
    session1.append_event({"type": "test", "owner": "session1"})
    session2.append_event({"type": "test", "owner": "session2"})
    session1.finalize()
    session2.finalize()

    events1 = _read_jsonl(session1.transcript_path)
    events2 = _read_jsonl(session2.transcript_path)

    assert all(e.get("owner") != "session2" for e in events1 if e.get("type") == "test")
    assert all(e.get("owner") != "session1" for e in events2 if e.get("type") == "test")

    # (d) _extract_tag on the collision-suffixed dir returns None (guards hyphen choice)
    assert _extract_tag(session2.session_dir) is None


def test_append_event_handles_open_failure(tmp_path: Path) -> None:
    """append_event must catch OSError from open() and set write_failed."""
    from unittest.mock import patch

    session = Session(base_dir=tmp_path)
    # Close the transcript file so the internal handle is None.
    session.finalize()
    # Reset internal state so the next append_event call tries to open again.
    session._finalized = False
    session._transcript_file = None

    # Patch the builtin open used inside pathlib so that Path.open raises.
    original_open = Path.open

    def failing_open(self, *args, **kwargs):
        if self == session.transcript_path:
            raise OSError("permission denied")
        return original_open(self, *args, **kwargs)

    with patch.object(Path, "open", failing_open):
        session.append_event(
            {"type": "transcript", "text": "this should fail silently"}
        )

    assert session.write_failed is True, (
        "write_failed must be True after open() raises OSError"
    )


def test_wav_unlinking_mixin_is_gone() -> None:
    """AUDIT-20261018-DATA-SAFETY: no Session path deletes a WAV after compressing.

    The only permitted WAV deletion is the verified one in
    ``scarecrow.session.audio_compaction``; no Session path may delete a WAV.
    """
    import importlib.util

    assert importlib.util.find_spec("scarecrow.session.audio_compression") is None
    for name in (
        "_compress_wav_to_flac",
        "compress_audio",
        "compress_sys_audio",
        "compress_audio_segment",
        "compress_sys_audio_segment",
    ):
        assert not hasattr(Session, name), name
