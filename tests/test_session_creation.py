"""
Session directory creation/naming, path helpers, and transcript file writing
(append/finalize durability, header/event format).
"""

import re
import threading
import time
from pathlib import Path

import pytest

from scarecrow.session import (
    PHASE_AWAITING_DECISION,
    Session,
    describe_interruption,
    find_interrupted_sessions,
    session_awaits_decision,
)
from tests._session_support import _read_jsonl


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
