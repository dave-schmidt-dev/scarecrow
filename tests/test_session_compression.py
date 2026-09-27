"""
FLAC/atomic compression (INV-6), segment path helpers, rename, and I/O failure handling
(open failures, incomplete segments).
"""

import json
import os
from pathlib import Path

import pytest

from scarecrow.session import (
    Session,
)
from tests._session_support import _read_jsonl

# ---------------------------------------------------------------------------
# Session I/O failure handling
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# FLAC compression
# ---------------------------------------------------------------------------


def test_compress_audio_creates_flac(tmp_path: Path) -> None:
    """compress_audio must create a FLAC file and remove the WAV."""
    session = Session(base_dir=tmp_path)

    import numpy as np
    import soundfile as sf

    audio = np.zeros(16000, dtype=np.float32)  # 1 second of silence
    sf.write(session.audio_path, audio, 16000)
    assert session.audio_path.exists()

    result = session.compress_audio()

    assert result is not None
    assert result.suffix == ".flac"
    assert result.exists()
    assert not session.audio_path.exists()  # WAV deleted
    session.finalize()


def test_compress_audio_returns_none_when_no_wav(tmp_path: Path) -> None:
    """compress_audio must return None when no WAV file exists."""
    session = Session(base_dir=tmp_path)
    # Don't create any audio file
    result = session.compress_audio()
    assert result is None
    session.finalize()


def test_final_audio_path_prefers_flac(tmp_path: Path) -> None:
    """final_audio_path must return FLAC path when it exists."""
    session = Session(base_dir=tmp_path)

    import numpy as np
    import soundfile as sf

    audio = np.zeros(16000, dtype=np.float32)
    sf.write(session.audio_path, audio, 16000)
    session.compress_audio()

    assert session.final_audio_path.suffix == ".flac"
    session.finalize()


def test_final_audio_path_falls_back_to_wav(tmp_path: Path) -> None:
    """final_audio_path must return WAV path when no FLAC exists."""
    session = Session(base_dir=tmp_path)
    assert session.final_audio_path == session.audio_path
    session.finalize()


# ---------------------------------------------------------------------------
# Atomic compression (INV-6): an interrupted/failed compression must never
# leave a partial FLAC that could shadow the original WAV.
# ---------------------------------------------------------------------------


def test_compress_interrupt_leaves_no_flac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If os.replace is interrupted mid-commit, no FLAC survives, the WAV is
    untouched, and the .tmp file is cleaned up (mic full-read path).
    """
    import numpy as np
    import soundfile as sf

    session = Session(base_dir=tmp_path)
    audio = np.zeros(16000, dtype=np.float32)
    sf.write(session.audio_path, audio, 16000)
    original_bytes = session.audio_path.read_bytes()

    def raising_replace(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", raising_replace)

    with pytest.raises(KeyboardInterrupt):
        session.compress_audio()

    flac_path = session.audio_path.with_suffix(".flac")
    tmp_file = flac_path.with_name(flac_path.name + ".tmp")
    assert not flac_path.exists(), "No FLAC must survive an interrupted compression"
    assert session.audio_path.exists(), "Original WAV must still exist"
    assert session.audio_path.read_bytes() == original_bytes, "WAV must be unchanged"
    assert not tmp_file.exists(), "Stray .tmp file must be cleaned up"
    session.finalize()


def test_compress_sys_audio_interrupt_leaves_no_flac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If os.replace is interrupted mid-commit, no FLAC survives, the WAV is
    untouched, and the .tmp file is cleaned up (sys streaming path).
    """
    import numpy as np
    import soundfile as sf

    session = Session(base_dir=tmp_path)
    audio = np.zeros((48000, 2), dtype=np.float32)
    sf.write(session.audio_sys_path, audio, 48000)
    original_bytes = session.audio_sys_path.read_bytes()

    def raising_replace(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", raising_replace)

    with pytest.raises(KeyboardInterrupt):
        session.compress_sys_audio()

    sys_flac = session.audio_sys_path.with_suffix(".flac")
    tmp_file = sys_flac.with_name(sys_flac.name + ".tmp")
    assert not sys_flac.exists(), "No FLAC must survive an interrupted compression"
    assert session.audio_sys_path.exists(), "Original WAV must still exist"
    assert session.audio_sys_path.read_bytes() == original_bytes, (
        "WAV must be unchanged"
    )
    assert not tmp_file.exists(), "Stray .tmp file must be cleaned up"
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


def test_compress_audio_segment_1(tmp_path: Path) -> None:
    """compress_audio_segment(1) compresses audio.wav."""
    import numpy as np
    import soundfile as sf

    session = Session(base_dir=tmp_path)
    audio = np.zeros(16000, dtype=np.float32)
    sf.write(session.audio_path_for_segment(1), audio, 16000)
    result = session.compress_audio_segment(1)
    assert result is not None
    assert result.suffix == ".flac"
    assert not session.audio_path_for_segment(1).exists()
    session.finalize()


def test_compress_audio_segment_2(tmp_path: Path) -> None:
    """compress_audio_segment(2) compresses audio_seg2.wav."""
    import numpy as np
    import soundfile as sf

    session = Session(base_dir=tmp_path)
    audio = np.zeros(16000, dtype=np.float32)
    sf.write(session.audio_path_for_segment(2), audio, 16000)
    result = session.compress_audio_segment(2)
    assert result is not None
    assert result.name == "audio_seg2.flac"
    session.finalize()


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


# ---------------------------------------------------------------------------
# Durable-close gate in compress_audio_segment / compress_sys_audio_segment
# ---------------------------------------------------------------------------


def test_compress_refuses_incomplete_segment(tmp_path: Path) -> None:
    """compress_audio_segment and compress_sys_audio_segment must return None
    and move the WAV to .partial when a .incomplete marker is present (INV-1).
    """
    import numpy as np
    import soundfile as sf

    from scarecrow.session import Session, segment_wav_is_incomplete

    session = Session(base_dir=tmp_path)

    # --- mic segment ---
    wav_mic = session.audio_path_for_segment(1)
    audio = np.zeros(16000, dtype=np.float32)
    sf.write(wav_mic, audio, 16000)
    # Simulate writer that never durably closed
    marker_mic = wav_mic.with_name(wav_mic.name + ".incomplete")
    marker_mic.write_text("pid=99999\n")

    assert segment_wav_is_incomplete(wav_mic) is True

    result = session.compress_audio_segment(1)

    assert result is None, "compress_audio_segment must return None for incomplete WAV"
    partial_mic = wav_mic.with_name(wav_mic.name + ".partial")
    assert partial_mic.exists(), "WAV must be moved to .partial to preserve raw bytes"
    assert not wav_mic.exists(), "Original WAV must not remain after moving to .partial"
    flac_mic = wav_mic.with_suffix(".flac")
    assert not flac_mic.exists(), "No FLAC must be written for an incomplete segment"

    # --- sys segment ---
    wav_sys = session.audio_sys_path_for_segment(1)
    sf.write(wav_sys, np.zeros((16000, 2), dtype=np.float32), 48000)
    marker_sys = wav_sys.with_name(wav_sys.name + ".incomplete")
    marker_sys.write_text("pid=99999\n")

    assert segment_wav_is_incomplete(wav_sys) is True

    result_sys = session.compress_sys_audio_segment(1)

    assert result_sys is None, (
        "compress_sys_audio_segment must return None for incomplete WAV"
    )
    partial_sys = wav_sys.with_name(wav_sys.name + ".partial")
    assert partial_sys.exists(), "Sys WAV must be moved to .partial"
    assert not wav_sys.exists()
    flac_sys = wav_sys.with_suffix(".flac")
    assert not flac_sys.exists()

    session.finalize()
