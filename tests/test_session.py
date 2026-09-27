"""Unit tests for Session."""

import fcntl
import json
import multiprocessing
import os
import re
import stat
import threading
import time
from pathlib import Path

import pytest

from scarecrow.session import (
    PHASE_AWAITING_DECISION,
    Session,
    describe_interruption,
    find_interrupted_sessions,
    resolve_audio_path,
    session_awaits_decision,
    session_is_live,
)


def _race_marker_adoption(
    session_dir: str,
    ready,
    hold_winner,
    results,
) -> None:
    """Child-process target for the cross-process adoption contract."""
    path = Path(session_dir)
    expected = json.loads((path / ".active").read_text(encoding="utf-8"))
    ready.wait()
    session = Session.open_existing(path)
    adopted = session.adopt_stale_active_marker(expected)
    results.put((os.getpid(), adopted, session_is_live(path)))
    if adopted:
        hold_winner.wait(timeout=10.0)


def _hold_claim_until_death(lock_path: str, ready) -> None:
    """Hold the sidecar claim until the parent terminates this process."""
    with Path(lock_path).open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        ready.set()
        while True:
            time.sleep(1.0)


def test_awaiting_decision_is_named_and_surfaces_even_with_live_owner(
    tmp_path: Path,
) -> None:
    session = Session(base_dir=tmp_path)
    session.stamp_active_phase(PHASE_AWAITING_DECISION)
    assert session_awaits_decision(session.session_dir)
    assert find_interrupted_sessions(tmp_path) == [
        (session.session_dir, PHASE_AWAITING_DECISION)
    ]
    assert describe_interruption(PHASE_AWAITING_DECISION) == "while awaiting a decision"


def _read_jsonl(path: Path) -> list[dict]:
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines]


def test_creates_session_directory(tmp_path: Path) -> None:
    """Session creates a subdirectory inside base_dir."""
    session = Session(base_dir=tmp_path)
    assert session.session_dir.exists()
    assert session.session_dir.is_dir()
    assert session.session_dir.parent == tmp_path
    session.finalize()


def test_directory_name_format(tmp_path: Path) -> None:
    """Session directory name follows YYYY-MM-DD_HH-MM-SS format."""
    session = Session(base_dir=tmp_path)
    name = session.session_dir.name
    pattern = r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$"
    assert re.match(pattern, name), (
        f"Directory name {name!r} does not match expected format"
    )
    session.finalize()


def test_explicit_name_is_used_verbatim(tmp_path: Path) -> None:
    """An explicit ``name=`` is the directory basename verbatim.

    Regression (single source of truth): __main__'s startup banner and this
    __init__ used to each call ``datetime.now()`` independently, so the path
    the banner advertised could differ from the directory actually created by
    a whole second when the two reads straddled a second boundary. __main__
    now computes the timestamp ONCE and threads it in as ``name``; this pins
    that Session honors it exactly instead of stamping its own clock read.
    """
    session = Session(base_dir=tmp_path, name="2026-07-19_11-24-40")
    assert session.session_dir.name == "2026-07-19_11-24-40"
    assert session.session_dir == tmp_path / "2026-07-19_11-24-40"
    session.finalize()


def test_name_none_falls_back_to_timestamp(tmp_path: Path) -> None:
    """name=None (the default) preserves the original creation-time stamp."""
    session = Session(base_dir=tmp_path, name=None)
    pattern = r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$"
    assert re.match(pattern, session.session_dir.name)
    session.finalize()


def test_explicit_name_collision_appends_counter(tmp_path: Path) -> None:
    """Two sessions with the same explicit name never clobber each other.

    The pre-existing FileExistsError collision guard must still fire when the
    name is caller-supplied (not just for same-second auto-stamps), so a rare
    same-name second launch gets a ``-N`` suffix instead of failing or reusing
    a live directory.
    """
    s1 = Session(base_dir=tmp_path, name="2026-07-19_11-24-40")
    s2 = Session(base_dir=tmp_path, name="2026-07-19_11-24-40")
    assert s1.session_dir.name == "2026-07-19_11-24-40"
    assert s2.session_dir.name == "2026-07-19_11-24-40-2"
    s1.finalize()
    s2.finalize()


def test_audio_path(tmp_path: Path) -> None:
    """audio_path returns audio.wav inside the session directory."""
    session = Session(base_dir=tmp_path)
    assert session.audio_path == session.session_dir / "audio.wav"
    assert session.audio_path.name == "audio.wav"
    session.finalize()


def test_transcript_path(tmp_path: Path) -> None:
    """transcript_path returns transcript.jsonl inside the session directory."""
    session = Session(base_dir=tmp_path)
    assert session.transcript_path == session.session_dir / "transcript.jsonl"
    assert session.transcript_path.name == "transcript.jsonl"
    session.finalize()


def test_append_event_creates_file(tmp_path: Path) -> None:
    """append_event creates transcript.jsonl; session_start event at init creates it."""
    session = Session(base_dir=tmp_path)
    # File is created at init time when the session_start event is written
    assert session.transcript_path.exists()
    session.append_event({"type": "transcript", "text": "Hello world"})
    assert session.transcript_path.exists()
    session.finalize()


def test_append_event_content(tmp_path: Path) -> None:
    """append_event writes a JSON line after the session_start event."""
    session = Session(base_dir=tmp_path)
    session.append_event({"type": "transcript", "text": "Hello world"})
    events = _read_jsonl(session.transcript_path)
    # First event is session_start; second is the appended event
    assert events[1] == {"type": "transcript", "text": "Hello world"}
    session.finalize()


def test_multiple_appends_one_per_line(tmp_path: Path) -> None:
    """Multiple appends produce one JSON object per line, after the session_start."""
    session = Session(base_dir=tmp_path)
    payloads = [
        {"type": "transcript", "text": "First sentence."},
        {"type": "transcript", "text": "Second sentence."},
        {"type": "transcript", "text": "Third sentence."},
    ]
    for p in payloads:
        session.append_event(p)
    events = _read_jsonl(session.transcript_path)
    # First event is session_start; remaining events are the appended ones
    assert events[1:] == payloads
    session.finalize()


def test_append_flushes_immediately(tmp_path: Path) -> None:
    """append_event flushes so content is readable without closing."""
    session = Session(base_dir=tmp_path)
    session.append_event({"type": "transcript", "text": "Flushed line"})
    # Read file while it's still open (file handle not yet closed)
    content = session.transcript_path.read_text(encoding="utf-8")
    assert "Flushed line" in content
    session.finalize()


def test_finalize_closes_cleanly(tmp_path: Path) -> None:
    """finalize closes the file handle without error."""
    session = Session(base_dir=tmp_path)
    session.append_event({"type": "transcript", "text": "Some text"})
    session.finalize()
    # Calling finalize again should not raise
    session.finalize()


def test_finalize_without_appending(tmp_path: Path) -> None:
    """finalize works cleanly even if no events were appended beyond session_start."""
    session = Session(base_dir=tmp_path)
    session.finalize()  # Should not raise


def test_append_and_finalize_rename_are_serialized_exactly_once(tmp_path: Path) -> None:
    session = Session(base_dir=tmp_path)
    session.set_pending_name("Concurrent Meeting")
    barrier = threading.Barrier(3)
    failures: list[BaseException] = []

    def append_events() -> None:
        try:
            barrier.wait()
            for index in range(100):
                session.append_event({"type": "transcript", "index": index})
        except BaseException as exc:
            failures.append(exc)

    def rename() -> None:
        try:
            barrier.wait()
            session.finalize_rename()
        except BaseException as exc:
            failures.append(exc)

    threads = [threading.Thread(target=append_events), threading.Thread(target=rename)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()
    session.finalize()

    assert failures == []
    events = _read_jsonl(session.transcript_path)
    assert [event.get("index") for event in events if "index" in event] == list(
        range(100)
    )
    assert sum(event["type"] == "session_renamed" for event in events) == 1


def test_default_base_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Default base_dir is ./recordings relative to cwd."""
    monkeypatch.chdir(tmp_path)
    session = Session()
    assert session.session_dir.resolve().parent == tmp_path / "recordings"
    session.finalize()


def test_unique_directories_for_different_sessions(tmp_path: Path) -> None:
    """Two sessions created at different times get different directories."""
    session1 = Session(base_dir=tmp_path)
    time.sleep(1.1)  # Ensure the timestamp differs by at least one second
    session2 = Session(base_dir=tmp_path)
    assert session1.session_dir != session2.session_dir
    session1.finalize()
    session2.finalize()


def test_session_header_format(tmp_path: Path) -> None:
    """The session_start event has a timestamp in ISO 8601 format and session_dir."""
    session = Session(base_dir=tmp_path)
    session.finalize()
    events = _read_jsonl(session.transcript_path)
    first = events[0]
    assert first["type"] == "session_start"
    pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
    assert re.match(pattern, first["timestamp"]), (
        f"session_start timestamp {first['timestamp']!r} does not match ISO 8601"
    )
    assert "session_dir" in first


# ---------------------------------------------------------------------------
# New tests: transcript file integrity (disk I/O)
# ---------------------------------------------------------------------------


def test_transcript_file_contains_all_appended_events(tmp_path: Path) -> None:
    """All events appended to a session must appear in the file on disk."""
    session = Session(base_dir=tmp_path)
    texts = [
        "First sentence here.",
        "Second sentence here.",
        "Third sentence here.",
    ]
    for t in texts:
        session.append_event({"type": "transcript", "text": t})
    session.finalize()

    content = session.transcript_path.read_text(encoding="utf-8")
    for t in texts:
        assert t in content, f"Expected text {t!r} not found in transcript"


def test_transcript_file_has_session_start_event(tmp_path: Path) -> None:
    """The transcript file must start with a session_start event."""
    session = Session(base_dir=tmp_path)
    session.append_event({"type": "transcript", "text": "Some content."})
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    assert events[0]["type"] == "session_start", (
        f"First event must be session_start; got: {events[0]!r}"
    )


def test_transcript_session_end_event_format(tmp_path: Path) -> None:
    """session_end event must have an ISO 8601 timestamp."""
    session = Session(base_dir=tmp_path)
    session.write_end_header()
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    end_events = [e for e in events if e.get("type") == "session_end"]
    assert end_events, "No session_end event found in transcript"
    pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
    assert re.match(pattern, end_events[0]["timestamp"]), (
        f"session_end timestamp {end_events[0]['timestamp']!r} does not match ISO 8601"
    )


def test_transcript_content_order(tmp_path: Path) -> None:
    """Events must appear in the file in the order they were appended."""
    session = Session(base_dir=tmp_path)
    session.append_event({"type": "transcript", "text": "Alpha."})
    session.append_event({"type": "transcript", "text": "Beta."})
    session.append_event({"type": "transcript", "text": "Gamma."})
    session.finalize()

    content = session.transcript_path.read_text(encoding="utf-8")
    alpha_pos = content.index("Alpha.")
    beta_pos = content.index("Beta.")
    gamma_pos = content.index("Gamma.")
    assert alpha_pos < beta_pos < gamma_pos, (
        "Events must appear in the file in the order they were appended"
    )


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


# ---------------------------------------------------------------------------
# .active liveness marker (INV-5)
# ---------------------------------------------------------------------------


def test_active_marker_created_on_start(tmp_path: Path) -> None:
    """Constructing a Session creates .active with the current PID."""
    session = Session(base_dir=tmp_path)
    assert session.active_marker_path.exists(), (
        ".active marker must exist after __init__"
    )
    data = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    assert data["pid"] == os.getpid(), "marker pid must match current process"
    session.finalize()


def test_active_marker_survives_finalize(tmp_path: Path) -> None:
    """finalize() (phase-1 / TUI shutdown) must NOT remove the .active marker.

    INV-5: phase-2 post-processing (compress/diarize/summarize, run by
    ``ScarecrowApp.post_exit_cleanup`` after ``finalize()`` returns) can still
    be writing to the session directory. If ``finalize()`` removed the marker,
    ``scripts/cleanup.py`` / ``scripts/report.py`` would treat the session as
    reclaimable while phase-2 is still running, and could move it mid-write.
    The marker is only released by ``release_active_marker()``, called once
    phase-2 actually finishes.
    """
    session = Session(base_dir=tmp_path)
    assert session.active_marker_path.exists()
    session.finalize()
    assert session.active_marker_path.exists(), (
        ".active marker must survive finalize() — phase-2 may still be running"
    )
    session.release_active_marker()


def test_active_marker_removed_on_release_active_marker(tmp_path: Path) -> None:
    """release_active_marker() removes the .active marker.

    This is the call ``ScarecrowApp.post_exit_cleanup`` makes once phase-2
    (compress/diarize/summarize) has actually finished (see INV-5).
    """
    session = Session(base_dir=tmp_path)
    assert session.active_marker_path.exists()
    session.finalize()
    session.release_active_marker()
    assert not session.active_marker_path.exists(), (
        ".active marker must be removed after release_active_marker()"
    )


def test_release_active_marker_is_idempotent(tmp_path: Path) -> None:
    """release_active_marker() is safe to call more than once."""
    session = Session(base_dir=tmp_path)
    session.finalize()
    session.release_active_marker()
    session.release_active_marker()  # must not raise
    assert not session.active_marker_path.exists()


def test_adopt_stale_active_marker_replaces_only_process_identity(
    tmp_path: Path,
) -> None:
    """Recovery adopts a stale marker without losing pipeline metadata."""
    session = Session(base_dir=tmp_path)
    stale = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    stale.update(
        {
            "pid": 2_000_000_000,
            "create_time": 1.0,
            "phase": PHASE_AWAITING_DECISION,
            "checkpoint": {"completed": ["compress"]},
        }
    )
    session.active_marker_path.write_text(json.dumps(stale), encoding="utf-8")

    recovered = Session.open_existing(session.session_dir)
    assert recovered.adopt_stale_active_marker(stale)

    adopted = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    assert adopted["pid"] == os.getpid()
    assert adopted["create_time"] != stale["create_time"]
    assert adopted["phase"] == stale["phase"]
    assert adopted["checkpoint"] == stale["checkpoint"]
    assert session_is_live(session.session_dir)
    recovered.release_active_marker()


def test_adopt_stale_active_marker_rejects_changed_or_malformed_marker(
    tmp_path: Path,
) -> None:
    """Recovery never overwrites marker evidence it did not inspect."""
    session = Session(base_dir=tmp_path)
    expected = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    expected.update({"pid": 2_000_000_000, "create_time": 1.0})
    changed = dict(expected, phase="summarize")
    session.active_marker_path.write_text(json.dumps(changed), encoding="utf-8")
    recovered = Session.open_existing(session.session_dir)

    assert not recovered.adopt_stale_active_marker(expected)
    assert json.loads(session.active_marker_path.read_text(encoding="utf-8")) == changed

    session.active_marker_path.write_text("not-json", encoding="utf-8")
    assert not recovered.adopt_stale_active_marker(changed)
    assert session.active_marker_path.read_text(encoding="utf-8") == "not-json"


def test_adopt_stale_active_marker_serializes_processes_and_recovers_lock(
    tmp_path: Path,
) -> None:
    """Exactly one process adopts, and a dead claimant cannot strand the lock."""
    session = Session(base_dir=tmp_path)
    stale = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    stale.update(
        {
            "pid": 2_000_000_000,
            "create_time": 1.0,
            "phase": "summarize",
            "unknown-key": {"preserve": True},
        }
    )
    session.active_marker_path.write_text(json.dumps(stale), encoding="utf-8")

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    hold_winner = ctx.Event()
    results = ctx.Queue()
    contenders = [
        ctx.Process(
            target=_race_marker_adoption,
            args=(str(session.session_dir), barrier, hold_winner, results),
        )
        for _ in range(2)
    ]
    try:
        for contender in contenders:
            contender.start()
        observations = [results.get(timeout=10.0) for _ in contenders]

        winners = [item for item in observations if item[1]]
        losers = [item for item in observations if not item[1]]
        assert len(winners) == 1
        assert len(losers) == 1
        assert losers[0][2], "loser must observe the winning owner as live"

        final_marker = json.loads(
            session.active_marker_path.read_text(encoding="utf-8")
        )
        assert final_marker["pid"] == winners[0][0]
        assert final_marker["unknown-key"] == stale["unknown-key"]
    finally:
        hold_winner.set()
        for contender in contenders:
            contender.join(timeout=10.0)
            if contender.is_alive():
                contender.terminate()
                contender.join(timeout=5.0)

    claim_path = session.active_marker_path.with_name(".active.claim.lock")
    claim_ready = ctx.Event()
    doomed_claimant = ctx.Process(
        target=_hold_claim_until_death,
        args=(str(claim_path), claim_ready),
    )
    doomed_claimant.start()
    assert claim_ready.wait(timeout=10.0)
    doomed_claimant.terminate()
    doomed_claimant.join(timeout=10.0)
    assert not doomed_claimant.is_alive()

    stale_after_winner_exit = json.loads(
        session.active_marker_path.read_text(encoding="utf-8")
    )
    recovered = Session.open_existing(session.session_dir)
    assert recovered.adopt_stale_active_marker(stale_after_winner_exit)
    assert session_is_live(session.session_dir)
    recovered.release_active_marker()


# ---------------------------------------------------------------------------
# resolve_audio_path — canonical FLAC-preference resolver (INV-6)
# ---------------------------------------------------------------------------


def test_resolve_audio_path_prefers_flac(tmp_path: Path) -> None:
    """Returns the .flac when a complete .flac exists."""
    (tmp_path / "audio.flac").write_bytes(b"flac-data")
    (tmp_path / "audio.wav").write_bytes(b"wav-data")
    result = resolve_audio_path(tmp_path, "mic", 1)
    assert result == tmp_path / "audio.flac"


def test_resolve_audio_path_falls_back_to_wav(tmp_path: Path) -> None:
    """Returns the .wav when only a .wav exists."""
    (tmp_path / "audio.wav").write_bytes(b"wav-data")
    result = resolve_audio_path(tmp_path, "mic", 1)
    assert result == tmp_path / "audio.wav"


def test_resolve_audio_path_ignores_stray_tmp(tmp_path: Path) -> None:
    """Returns the .wav (not the in-progress .tmp) when both audio.wav and a
    stray audio.flac.tmp exist — the resolver must never mistake an
    in-progress compression artifact for a complete FLAC (INV-6).
    """
    (tmp_path / "audio.wav").write_bytes(b"wav-data")
    (tmp_path / "audio.flac.tmp").write_bytes(b"partial-flac-data")
    result = resolve_audio_path(tmp_path, "mic", 1)
    assert result == tmp_path / "audio.wav"


def test_resolve_audio_path_none_when_neither_exists(tmp_path: Path) -> None:
    """Returns None when neither .flac nor .wav exists."""
    assert resolve_audio_path(tmp_path, "mic", 1) is None


def test_resolve_audio_path_sys_channel_segment_names(tmp_path: Path) -> None:
    """Segment > 1 and channel='sys' resolve to the correctly-suffixed names."""
    (tmp_path / "audio_sys_seg3.wav").write_bytes(b"wav-data")
    result = resolve_audio_path(tmp_path, "sys", 3)
    assert result == tmp_path / "audio_sys_seg3.wav"

    (tmp_path / "audio_sys_seg3.flac").write_bytes(b"flac-data")
    result = resolve_audio_path(tmp_path, "sys", 3)
    assert result == tmp_path / "audio_sys_seg3.flac"


def test_resolve_audio_path_mic_segment_names(tmp_path: Path) -> None:
    """Segment > 1 for the mic channel resolves to audio_seg<N>.*."""
    (tmp_path / "audio_seg2.flac").write_bytes(b"flac-data")
    result = resolve_audio_path(tmp_path, "mic", 2)
    assert result == tmp_path / "audio_seg2.flac"


def test_resolve_audio_path_unknown_channel_raises(tmp_path: Path) -> None:
    """An unrecognized channel raises ValueError."""
    with pytest.raises(ValueError):
        resolve_audio_path(tmp_path, "bogus", 1)


def test_session_directory_is_chmod_0o700(tmp_path: Path) -> None:
    """A freshly created session directory must be restricted to 0o700.

    mkdir's default mode is subject to umask, which can leave the directory
    (holding raw audio + transcripts) group/world-readable. Session must
    chmod it explicitly after creation.
    """
    session = Session(base_dir=tmp_path)
    mode = stat.S_IMODE(session.session_dir.stat().st_mode)
    assert mode == 0o700
    session.finalize()


def test_recordings_root_is_chmod_0o700_on_session_creation(tmp_path: Path) -> None:
    """The recordings root (base_dir) is also restricted to 0o700.

    mkdir(parents=True) can implicitly create base_dir alongside the session
    directory; both must end up explicitly chmod'd, not left at whatever
    umask-derived mode mkdir happened to produce.
    """
    base_dir = tmp_path / "recordings-root"
    assert not base_dir.exists()
    session = Session(base_dir=base_dir)
    mode = stat.S_IMODE(base_dir.stat().st_mode)
    assert mode == 0o700
    session.finalize()
