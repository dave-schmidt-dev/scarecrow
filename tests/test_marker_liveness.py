"""INV-5: .active marker liveness is the original process, not a reused PID.

These tests pin the process-start-time identity recorded in the marker:
PID reuse must not protect a crashed session, a live session must survive
a wall-clock step, and an existing but unreadable marker is fail-safe live.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import patch

import psutil
import pytest

from scarecrow.session import Session, session_is_live


def _write_marker(sess: Path, payload: dict) -> None:
    (sess / ".active").write_text(json.dumps(payload), encoding="utf-8")


def test_session_marker_records_process_start_time(tmp_path: Path) -> None:
    session = Session(base_dir=tmp_path)
    data = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    assert data["pid"] == os.getpid()
    assert abs(data["create_time"] - psutil.Process().create_time()) <= 1.0
    assert session_is_live(session.session_dir) is True
    session.finalize()
    session.release_active_marker()


def test_matching_create_time_is_live(tmp_path: Path) -> None:
    sess = tmp_path / "2026-08-23_10-00-00"
    sess.mkdir()
    _write_marker(
        sess,
        {
            "pid": os.getpid(),
            "start": "1999-01-01T00:00:00",
            "create_time": psutil.Process().create_time(),
        },
    )
    assert session_is_live(sess) is True


def test_pid_reuse_is_not_live(tmp_path: Path) -> None:
    """A live PID with a different process start time is a reuse, not the owner."""
    sess = tmp_path / "2026-08-23_10-00-00"
    sess.mkdir()
    _write_marker(
        sess,
        {
            "pid": os.getpid(),
            "create_time": psutil.Process().create_time() - 99_999.0,
        },
    )
    marker = sess / ".active"
    before_owner = psutil.Process().create_time() - 60.0
    os.utime(marker, (before_owner, before_owner))
    assert session_is_live(sess) is False


def test_live_session_survives_wall_clock_step(tmp_path: Path) -> None:
    """Liveness uses the owner's process start time, not session wall clock.

    An NTP/clock step that rewrites the ISO ``start`` stamp must not make a
    still-running owner look reclaimable.
    """
    sess = tmp_path / "2026-08-23_10-00-00"
    sess.mkdir()
    _write_marker(
        sess,
        {
            "pid": os.getpid(),
            "start": "2099-01-01T00:00:00",
            "create_time": psutil.Process().create_time(),
        },
    )
    assert session_is_live(sess) is True


def test_mismatched_recorded_start_falls_back_to_fresh_marker(
    tmp_path: Path,
) -> None:
    """A clock-adjusted create_time mismatch cannot condemn a marker that the
    live process could have written after it started."""
    sess = tmp_path / "2026-08-23_10-00-00"
    sess.mkdir()
    _write_marker(
        sess,
        {
            "pid": os.getpid(),
            "create_time": psutil.Process().create_time() - 500.0,
        },
    )
    assert (sess / ".active").stat().st_mtime <= time.time()
    assert session_is_live(sess) is True


def test_legacy_marker_for_reused_pid_is_stale(tmp_path: Path) -> None:
    """Legacy markers still use mtime to reject a process born afterwards."""
    sess = tmp_path / "2026-08-23_10-00-00"
    sess.mkdir()
    _write_marker(sess, {"pid": os.getpid()})
    marker = sess / ".active"
    before_owner = psutil.Process().create_time() - 60.0
    os.utime(marker, (before_owner, before_owner))
    assert session_is_live(sess) is False


def test_unreadable_existing_marker_is_fail_safe_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing marker we cannot read is treated as live so cleanup cannot
    reclaim a session we cannot prove is dead."""
    sess = tmp_path / "2026-08-23_10-00-00"
    sess.mkdir()
    marker = sess / ".active"
    marker.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")

    original = Path.read_text

    def _read_text(self: Path, *args, **kwargs):
        if self == marker:
            raise OSError("EACCES")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _read_text)
    assert session_is_live(sess) is True


def test_missing_marker_is_not_live(tmp_path: Path) -> None:
    sess = tmp_path / "2026-08-23_10-00-00"
    sess.mkdir()
    assert session_is_live(sess) is False


def test_legacy_marker_without_create_time_is_live_for_running_pid(
    tmp_path: Path,
) -> None:
    """Markers written before create_time shipped still protect a live PID."""
    sess = tmp_path / "2026-08-23_10-00-00"
    sess.mkdir()
    _write_marker(sess, {"pid": os.getpid(), "start": "2026-07-01T10:00:00"})
    assert session_is_live(sess) is True


def test_create_time_unreadable_fail_safes_to_live(tmp_path: Path) -> None:
    """If the PID is alive but psutil cannot read create_time, protect."""
    sess = tmp_path / "2026-08-23_10-00-00"
    sess.mkdir()
    _write_marker(
        sess,
        {"pid": os.getpid(), "create_time": psutil.Process().create_time()},
    )
    with patch("scarecrow.session.active_marker.psutil.Process") as mock_proc:
        mock_proc.side_effect = psutil.AccessDenied(os.getpid())
        assert session_is_live(sess) is True
