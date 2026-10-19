"""Tests for interrupted post-exit-pipeline detection and surfacing (INV-6).

The gap this closes: ``.pending_batch`` (see ``test_app_pending_batch_marker``)
only covers in-flight *transcription* futures at a clean quit, because
``on_unmount`` is the last thing that runs and can still write a sentinel. The
phase-2 pipeline (compress -> diarize -> summarize -> render) runs *after* the
TUI exits, and a ``kill -9`` / power loss there executes no cleanup code at all
— so nothing recorded that the session was left half-processed and nothing told
the user on the next launch.

Detection therefore infers from the ``.active`` marker, which is written at
session start and stamped with each phase on the normal path, ahead of the work
it names. Covers:

- ``Session.stamp_active_phase`` records the phase *without* breaking INV-5's
  liveness claim (the pid must survive the rewrite).
- ``find_interrupted_sessions`` distinguishes live / clean / interrupted, and
  reports which phase was in flight.
- The actual native runtime surfaces legacy maintenance warnings at launch.
- A successful ``reprocess`` clears the marker, so recovery actually silences
  the warning instead of nagging forever.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.config import Config
from scarecrow.native_runtime import EventName, RuntimeCoordinator
from scarecrow.session import (
    PHASE_AWAITING_DECISION,
    PHASE_COMPRESS,
    PHASE_DIARIZE,
    PHASE_REVIEW,
    PHASE_SUMMARIZE,
    Session,
    describe_interruption,
    find_interrupted_sessions,
    read_active_marker,
    session_is_live,
)

_DEAD_PID = 2**22  # far above any live PID on macOS/Linux


def _session_dir(recordings_dir: Path, name: str) -> Path:
    sess = recordings_dir / name
    sess.mkdir(parents=True)
    return sess


def _write_marker(sess: Path, *, pid: int, phase: str | None = None) -> None:
    data: dict = {"pid": pid, "start": "2026-08-14T10:00:00"}
    if phase is not None:
        data["phase"] = phase
    (sess / ".active").write_text(json.dumps(data), encoding="utf-8")


def _app_with_recordings_dir(tmp_path: Path) -> RuntimeCoordinator:
    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path)
    owner = HeadlessCaptureExecutor(cfg=cfg)
    return RuntimeCoordinator(capture=owner, recordings_root=tmp_path)


def _notifications(runtime):
    try:
        runtime.recover_postprocessing()
        return [event for event in runtime.drain_events() if "message" in event.payload]
    finally:
        runtime.shutdown()


# ---------------------------------------------------------------------------
# Session.stamp_active_phase — must not break INV-5
# ---------------------------------------------------------------------------


def test_stamp_active_phase_records_phase(tmp_path: Path) -> None:
    session = Session(cfg=Config(DEFAULT_RECORDINGS_DIR=tmp_path))

    session.stamp_active_phase(PHASE_SUMMARIZE)

    data = read_active_marker(session.session_dir)
    assert data is not None
    assert data["phase"] == PHASE_SUMMARIZE
    assert "phase_start" in data


def test_stamp_active_phase_preserves_liveness(tmp_path: Path) -> None:
    """INV-5 REGRESSION: stamping rewrites the whole marker, so a dropped
    ``pid`` would make a live session look cleanable to cleanup.py/report.py
    for the entire duration of phase-2 — exactly the window INV-5 exists to
    protect."""
    session = Session(cfg=Config(DEFAULT_RECORDINGS_DIR=tmp_path))
    assert session_is_live(session.session_dir) is True

    for phase in (PHASE_COMPRESS, PHASE_DIARIZE, PHASE_SUMMARIZE):
        session.stamp_active_phase(phase)
        assert session_is_live(session.session_dir) is True, (
            f"stamping {phase} must not drop the owner pid from .active"
        )
        assert read_active_marker(session.session_dir)["pid"] == os.getpid()  # type: ignore[index]


def test_stamp_active_phase_is_best_effort(tmp_path: Path) -> None:
    """A stamp failure must never take down the pipeline stage it describes."""
    session = Session(cfg=Config(DEFAULT_RECORDINGS_DIR=tmp_path))
    session.active_marker_path.unlink()
    session._session_dir = tmp_path / "does-not-exist"  # type: ignore[attr-defined]

    session.stamp_active_phase(PHASE_DIARIZE)  # must not raise


# ---------------------------------------------------------------------------
# read_active_marker / session_is_live — malformed input and INV-5 edges.
#
# A false "not live" here would let recovery (or cleanup.py/report.py) act on
# a session a live process still owns — the exact breach INV-5 exists to
# prevent. Each case is chosen to pin one branch of session_is_live's PID
# check, not to restate what find_interrupted_sessions already exercises
# above.
# ---------------------------------------------------------------------------


def test_read_active_marker_returns_none_for_invalid_utf8(tmp_path: Path) -> None:
    """A binary-garbage marker (plausible artifact of a write torn mid-flush)
    must read as "no trustworthy claim", not raise. This is what the
    ``ValueError`` half of ``read_active_marker``'s except clause exists for
    — ``str.read_text(encoding="utf-8")`` raises ``UnicodeDecodeError``, a
    ``ValueError`` subclass, and nothing else in this file's JSON-truncation
    case reaches that branch."""
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    (sess / ".active").write_bytes(b"\xff\xfe\x00\x01garbage")

    assert read_active_marker(sess) is None
    assert session_is_live(sess) is False
    # And the composition: still surfaced as interrupted, not silently
    # skipped, per the "keyed on existence" contract.
    assert find_interrupted_sessions(tmp_path) == [(sess, None)]


def test_session_is_live_false_when_pid_key_missing(tmp_path: Path) -> None:
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    (sess / ".active").write_text(
        json.dumps({"start": "2026-08-14T10:00:00"}), encoding="utf-8"
    )

    assert session_is_live(sess) is False


def test_session_is_live_false_for_non_numeric_pid(tmp_path: Path) -> None:
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    (sess / ".active").write_text(json.dumps({"pid": "not-a-pid"}), encoding="utf-8")

    assert session_is_live(sess) is False


def test_session_is_live_false_for_non_positive_pid(tmp_path: Path) -> None:
    """pid 0 / negative are never a real owner PID (0 means "this process
    group" to os.kill, which would make an empty/blank marker read as
    live)."""
    for bad_pid in (0, -1):
        sess = _session_dir(tmp_path, f"2026-08-14_10-00-0{bad_pid}")
        _write_marker(sess, pid=bad_pid)

        assert session_is_live(sess) is False, bad_pid


def test_session_is_live_true_when_pid_owned_by_another_user(tmp_path: Path) -> None:
    """``os.kill(pid, 0)`` raises PermissionError for a PID that exists but is
    owned by someone else — that is still proof the process is alive, so it
    must read as live, not dead. Composed through find_interrupted_sessions
    too: this is the actual INV-5 breach the lead flagged — the app offering
    recovery on what looks like a stale marker but is really a running
    (other-user) process."""
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    _write_marker(sess, pid=_DEAD_PID, phase=PHASE_SUMMARIZE)

    with patch("scarecrow.session.audio_layout.os.kill", side_effect=PermissionError):
        assert session_is_live(sess) is True
        assert find_interrupted_sessions(tmp_path) == []


# ---------------------------------------------------------------------------
# describe_interruption
# ---------------------------------------------------------------------------


def test_describe_interruption_covers_every_known_phase() -> None:
    assert describe_interruption(PHASE_COMPRESS) == "while compressing audio"
    assert describe_interruption(PHASE_DIARIZE) == "while identifying speakers"
    assert describe_interruption(PHASE_SUMMARIZE) == "while summarizing"
    assert describe_interruption(PHASE_REVIEW) == "while rendering the summary"
    assert describe_interruption(PHASE_AWAITING_DECISION) == "while awaiting a decision"


def test_awaiting_decision_restores_pending_copy_not_damage_copy(
    tmp_path: Path,
) -> None:
    app = _app_with_recordings_dir(tmp_path)
    sess = _session_dir(tmp_path, "2026-08-24_01-02-03_phone")
    _write_marker(sess, pid=_DEAD_PID, phase=PHASE_AWAITING_DECISION)
    notifications = _notifications(app)
    assert len(notifications) == 1
    message = notifications[0].payload["message"]
    assert "Decision pending" in message
    assert "interrupted" not in message
    assert "reprocess" in message  # Legacy decisions have no native journal to answer.


def test_describe_interruption_falls_back_to_raw_phase_for_unknown_value() -> None:
    """A marker from a future version naming a phase this build doesn't know
    must still produce readable (if unpolished) text, not crash the startup
    notification."""
    assert describe_interruption("some_future_phase") == "while some_future_phase"


# ---------------------------------------------------------------------------
# find_interrupted_sessions
# ---------------------------------------------------------------------------


def test_non_string_phase_in_marker_is_treated_as_none(tmp_path: Path) -> None:
    """A marker whose ``phase`` field is present but not a string (hand-edited
    or corrupted) must not be threaded through as if it were a valid phase
    name — treat it the same as "no phase" rather than surfacing garbage in
    the recovery message."""
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    (sess / ".active").write_text(
        json.dumps({"pid": _DEAD_PID, "phase": 12345}), encoding="utf-8"
    )

    assert find_interrupted_sessions(tmp_path) == [(sess, None)]


def test_finds_session_interrupted_during_post_processing(tmp_path: Path) -> None:
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    _write_marker(sess, pid=_DEAD_PID, phase=PHASE_SUMMARIZE)

    assert find_interrupted_sessions(tmp_path) == [(sess, PHASE_SUMMARIZE)]


def test_interrupted_during_recording_has_no_phase(tmp_path: Path) -> None:
    """No phase stamp means the owner died before phase-2 started — a
    different remedy from a half-finished summarize, so it must not be
    reported as one."""
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    _write_marker(sess, pid=_DEAD_PID)

    assert find_interrupted_sessions(tmp_path) == [(sess, None)]
    assert describe_interruption(None) == "while recording"


def test_live_session_is_not_reported(tmp_path: Path) -> None:
    """A concurrently-running instance (or this run's own session) is live, not
    interrupted."""
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    _write_marker(sess, pid=os.getpid(), phase=PHASE_DIARIZE)

    assert find_interrupted_sessions(tmp_path) == []


def test_completed_session_is_not_reported(tmp_path: Path) -> None:
    """``release_active_marker()`` ran — nothing to recover."""
    _session_dir(tmp_path, "2026-08-14_10-00-00")

    assert find_interrupted_sessions(tmp_path) == []


def test_truncated_marker_is_still_reported(tmp_path: Path) -> None:
    """A marker interrupted mid-write is the session MOST likely to be
    damaged; keying detection on parse success would hide exactly that one."""
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    (sess / ".active").write_text('{"pid": 41', encoding="utf-8")

    assert find_interrupted_sessions(tmp_path) == [(sess, None)]


def test_results_are_oldest_first(tmp_path: Path) -> None:
    older = _session_dir(tmp_path, "2026-08-12_09-00-00")
    newer = _session_dir(tmp_path, "2026-08-14_10-00-00")
    _write_marker(newer, pid=_DEAD_PID, phase=PHASE_DIARIZE)
    _write_marker(older, pid=_DEAD_PID, phase=PHASE_COMPRESS)

    assert find_interrupted_sessions(tmp_path) == [
        (older, PHASE_COMPRESS),
        (newer, PHASE_DIARIZE),
    ]


def test_missing_recordings_dir_is_not_fatal(tmp_path: Path) -> None:
    assert find_interrupted_sessions(tmp_path / "nope") == []


def test_missing_recordings_dir_does_not_log_an_error(tmp_path: Path, caplog) -> None:
    """A first-ever launch has no recordings root yet — that is a normal
    state (the root is created lazily by the first Session), not a failure.
    Logging it at ERROR would put a scary-looking non-event at the top of a
    fresh install's debug log, so this specific case (FileNotFoundError) is
    carved out from the generic OSError handler below, which DOES log."""
    with caplog.at_level(logging.ERROR):
        find_interrupted_sessions(tmp_path / "nope")

    assert not caplog.records


def test_unreadable_recordings_dir_logs_and_is_not_fatal(
    tmp_path: Path, caplog
) -> None:
    """Any OTHER scan failure (permissions, unreadable mount) is NOT the
    normal "nothing recorded yet" case and must be surfaced, not swallowed
    silently like the missing-directory case above — INV-6 requires
    interrupted sessions be reported, and a silent [] here would hide them
    behind an unrelated I/O problem instead."""
    not_a_dir = tmp_path / "recordings"
    not_a_dir.write_text("this is a file, not a directory", encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        result = find_interrupted_sessions(not_a_dir)

    assert result == []
    assert any("Could not scan" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Native runtime launch recovery for interrupted sessions
# ---------------------------------------------------------------------------


def test_check_notifies_with_phase(tmp_path: Path) -> None:
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    _write_marker(sess, pid=_DEAD_PID, phase=PHASE_SUMMARIZE)
    marker = (sess / ".active").read_bytes()
    app = _app_with_recordings_dir(tmp_path)

    notifications = _notifications(app)

    assert len(notifications) == 1
    event = notifications[0]
    message = event.payload["message"]
    assert event.payload["recovery_kind"] == "legacy"
    assert event.payload["recovery_count"] == 1
    assert "1 legacy recording needs review" in message
    assert "Open Recordings" in message
    assert "reprocess" in message
    assert event.name is EventName.WARNING
    assert (sess / ".active").read_bytes() == marker
    assert app.capture.session is None


def test_check_is_silent_when_nothing_interrupted(tmp_path: Path) -> None:
    _session_dir(tmp_path, "2026-08-14_10-00-00")
    app = _app_with_recordings_dir(tmp_path)

    notifications = _notifications(app)

    assert notifications == []


def test_check_reports_count_when_several(tmp_path: Path) -> None:
    for name in ("2026-08-12_09-00-00", "2026-08-13_09-00-00", "2026-08-14_10-00-00"):
        _write_marker(_session_dir(tmp_path, name), pid=_DEAD_PID, phase=PHASE_DIARIZE)
    markers = {path: path.read_bytes() for path in tmp_path.glob("*/.active")}
    app = _app_with_recordings_dir(tmp_path)

    notifications = _notifications(app)

    assert len(notifications) == 1
    event = notifications[0]
    assert event.name is EventName.WARNING
    assert event.payload["recovery_kind"] == "legacy"
    assert event.payload["recovery_count"] == 3
    assert "3 legacy recordings need review" in event.payload["message"]
    assert "Open Recordings" in event.payload["message"]
    assert all(path.read_bytes() == marker for path, marker in markers.items())
    assert app.capture.session is None


# ---------------------------------------------------------------------------
# End-to-end: on_mount surfaces a session a prior run left half-processed
# ---------------------------------------------------------------------------


@patch("scarecrow.recorder.AudioRecorder")
@patch("scarecrow.session.Session")
async def test_on_mount_surfaces_interrupted_session(
    mock_session_cls, mock_recorder_cls, tmp_path: Path
) -> None:
    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    _write_marker(sess, pid=_DEAD_PID, phase=PHASE_SUMMARIZE)
    marker = (sess / ".active").read_bytes()
    app = _app_with_recordings_dir(tmp_path)
    assert app.capture._session_factory is mock_session_cls
    assert app.capture._recorder_factory is mock_recorder_cls
    notifications = _notifications(app)
    assert any(
        event.name is EventName.WARNING
        and event.payload["recovery_kind"] == "legacy"
        and event.payload["recovery_count"] == 1
        and "Open Recordings" in event.payload["message"]
        for event in notifications
    )
    assert (sess / ".active").read_bytes() == marker
    mock_session_cls.assert_not_called()
    mock_recorder_cls.assert_not_called()


# ---------------------------------------------------------------------------
# Recovery closes the loop
# ---------------------------------------------------------------------------


def test_successful_reprocess_clears_the_marker(tmp_path: Path) -> None:
    """Without this the warning is a nag with no off switch: reprocess is the
    documented recovery, so finishing it must retire the marker."""
    from scarecrow.__main__ import _cmd_reprocess

    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    (sess / "transcript.jsonl").write_text(
        json.dumps({"type": "session_start", "timestamp": "2026-08-14T10:00:00"})
        + "\n",
        encoding="utf-8",
    )
    _write_marker(sess, pid=_DEAD_PID, phase=PHASE_SUMMARIZE)

    with (
        patch(
            "scarecrow.pipeline.run_post_session_pipeline",
            return_value=MagicMock(
                summary_path=sess / "summary.md", diar_elapsed=0.0, skipped=False
            ),
        ),
        patch("sys.stdin.isatty", return_value=False),
    ):
        _cmd_reprocess([str(sess), "--no-diarize"])

    assert not (sess / ".active").exists()
    assert find_interrupted_sessions(tmp_path) == []


def test_failed_reprocess_keeps_the_marker(tmp_path: Path) -> None:
    """A failed recovery leaves the session unfinished — the warning must
    survive so the next launch still reports it."""
    from scarecrow.__main__ import _cmd_reprocess

    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    (sess / "transcript.jsonl").write_text(
        json.dumps({"type": "session_start", "timestamp": "2026-08-14T10:00:00"})
        + "\n",
        encoding="utf-8",
    )
    _write_marker(sess, pid=_DEAD_PID, phase=PHASE_SUMMARIZE)

    with (
        patch(
            "scarecrow.pipeline.run_post_session_pipeline",
            return_value=MagicMock(summary_path=None, diar_elapsed=0.0, skipped=False),
        ),
        patch("sys.stdin.isatty", return_value=False),
    ):
        _cmd_reprocess([str(sess), "--no-diarize"])

    assert (sess / ".active").exists()
    assert find_interrupted_sessions(tmp_path) == [(sess, PHASE_SUMMARIZE)]


def test_reprocess_never_unlinks_a_live_sessions_marker(tmp_path: Path, capsys) -> None:
    """INV-5 GATE: `scarecrow reprocess <dir>` pointed at a session the TUI is
    RECORDING RIGHT NOW (this process's own pid in the marker — the
    transcript exists from the first segment, so reprocess's own early-exit
    checks don't catch it) must never unlink that marker on a successful
    run. session_is_live() is the only thing telling cleanup.py/report.py
    this directory is off-limits; clearing it out from under a live
    recorder would leave that directory eligible to be moved mid-write."""
    from scarecrow.__main__ import _cmd_reprocess

    sess = _session_dir(tmp_path, "2026-08-14_10-00-00")
    (sess / "transcript.jsonl").write_text(
        json.dumps({"type": "session_start", "timestamp": "2026-08-14T10:00:00"})
        + "\n",
        encoding="utf-8",
    )
    _write_marker(sess, pid=os.getpid(), phase=PHASE_SUMMARIZE)

    with (
        patch(
            "scarecrow.pipeline.run_post_session_pipeline",
            return_value=MagicMock(
                summary_path=sess / "summary.md", diar_elapsed=0.0, skipped=False
            ),
        ),
        patch("sys.stdin.isatty", return_value=False),
    ):
        _cmd_reprocess([str(sess), "--no-diarize"])

    assert (sess / ".active").exists()
    assert session_is_live(sess) is True
    assert "still being recorded" in capsys.readouterr().err
