"""INV-5: a PID alone cannot tell the marker's owner from the PID's new holder.

``active_marker_liveness`` used to answer "is this session live?" with
``os.kill(pid, 0)``. PIDs are recycled, so that question is really "is *some*
process wearing this number?" — and after the owner crashes, any later process
that inherits the number makes the marker read LIVE forever. Nothing then
recovers the session: ``find_interrupted_sessions`` skips protected
directories, ``scripts/cleanup.py`` refuses to move them, and ``reprocess``
declines to clear the marker. The recording is not deleted, it is stranded —
never finalized, never surfaced to the user, never cleaned up.

The fix compares the holder's *start time* against the marker's mtime: a
process that started after the marker was last written cannot be what wrote
it. These tests build that situation directly with ``os.utime`` rather than
waiting for a reboot, so the failing case is reachable on one machine in one run.
"""

from __future__ import annotations

import json
import os
import unittest.mock
from pathlib import Path

import psutil
import pytest

import scarecrow.session as session
from scarecrow.session import (
    LOCAL_DEVICE_KIND,
    ensure_local_device_id,
    session_is_protected,
)
from scarecrow.session import (
    active_marker_liveness as liveness,
)

LIVE = "live"
STALE = "stale"
FOREIGN = "foreign"


@pytest.fixture
def recordings(tmp_path: Path) -> Path:
    return tmp_path


@pytest.fixture
def session_dir(recordings: Path) -> Path:
    d = recordings / "2026-08-22_test-session"
    d.mkdir()
    return d


def _marker(session_dir: Path, **fields: object) -> Path:
    """Write a `.active` marker naming this (certainly alive) process."""
    payload: dict[str, object] = {"pid": os.getpid()}
    payload.update(fields)
    path = session_dir / ".active"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _age_marker(path: Path, seconds: float) -> None:
    """Backdate the marker to `seconds` before this process started.

    This is the whole apparatus. The PID in the marker belongs to the test
    runner, which is unambiguously alive, so `os.kill(pid, 0)` succeeds and
    every pre-fix code path reports LIVE. Moving the mtime to before the
    runner's own start time makes the marker one that this process cannot
    have written — exactly the shape a marker left by a dead owner has once
    its PID has been reissued.
    """
    started = psutil.Process(os.getpid()).create_time()
    target = started - seconds
    os.utime(path, (target, target))


def test_a_marker_older_than_its_pids_current_holder_is_stale(session_dir: Path):
    # The bug, in one assertion: the PID is alive, so this read LIVE before
    # the start-time comparison existed, and the session was protected in
    # perpetuity against every recovery and cleanup path.
    marker = _marker(session_dir)
    _age_marker(marker, 60)

    assert liveness(session_dir) == STALE
    assert not session_is_protected(session_dir)


def test_a_genuine_owner_that_predates_its_own_marker_is_live(session_dir: Path):
    # The inverse must not move: a real owner always starts before it writes,
    # so mtime is later than create_time for every live session.
    _marker(session_dir)

    assert liveness(session_dir) == LIVE
    assert session_is_protected(session_dir)


def test_a_marker_stamped_a_moment_before_start_is_still_live(session_dir: Path):
    # Tolerance, and which direction it protects. A clock stepped *backward*
    # mid-session, followed by a `stamp_active_phase` rewrite, puts mtime
    # marginally before create_time on a genuinely live session. Without a
    # grace window that reads STALE and cleanup.py moves a live recording.
    marker = _marker(session_dir)
    _age_marker(marker, 1)

    assert liveness(session_dir) == LIVE


def test_the_grace_window_does_not_swallow_a_real_recycle(session_dir: Path):
    # The other side of the same constant: a genuine cross-boot recycle is
    # separated by far more than clock jitter, and must still be caught.
    marker = _marker(session_dir)
    _age_marker(marker, 60)

    assert liveness(session_dir) == STALE


def test_a_restored_mac_no_longer_strands_the_old_machines_sessions(
    recordings: Path, session_dir: Path
):
    # TASKS.md:69. Migration Assistant copies `.device_id` verbatim, so the
    # restored Mac presents the old machine's identity: `declared_id ==
    # local_id`, the marker is NOT foreign, and it falls through to the local
    # PID check — where a recycled PID stranded it forever. The identity
    # inheritance itself is unchanged by this fix; only the consequence is.
    device_id = ensure_local_device_id(recordings)
    marker = _marker(
        session_dir,
        owner_device={"kind": LOCAL_DEVICE_KIND, "id": device_id},
    )
    _age_marker(marker, 3600)

    assert liveness(session_dir, recordings) != FOREIGN, (
        "an inherited device id is indistinguishable from this device's own"
    )
    assert liveness(session_dir, recordings) == STALE


def test_a_session_owned_by_another_device_is_still_foreign(
    recordings: Path, session_dir: Path
):
    # The start-time comparison must never run for a PID from another kernel:
    # foreign is decided first and stays not-evaluable.
    ensure_local_device_id(recordings)
    marker = _marker(
        session_dir,
        owner_device={"kind": "ios", "id": "a3f1c0de-0000-4000-8000-000000000001"},
    )
    _age_marker(marker, 3600)

    assert liveness(session_dir, recordings) == FOREIGN
    assert session_is_protected(session_dir, recordings)


def test_a_clock_stepped_back_across_a_reboot_protects_rather_than_reaps(
    session_dir: Path,
):
    # A machine whose RTC lost time boots with a clock behind the marker it
    # wrote last session, so every running process appears to predate it and
    # this falls through to LIVE. That is the wrong answer, in the direction
    # the charter picks: a directory wrongly protected costs disk, a
    # directory wrongly released costs a recording.
    marker = _marker(session_dir)
    future = psutil.Process(os.getpid()).create_time() + 3600
    os.utime(marker, (future, future))

    assert liveness(session_dir) == LIVE


# --- the psutil exception taxonomy -----------------------------------------
#
# These three branches decide whether an unreadable process means "gone" or
# "protect it". They cannot be produced naturally here — macOS answers
# create_time() from kinfo_proc via sysctl, which is readable for other
# users' processes, so AccessDenied never fires on this machine. The thing
# under test is the branch, not psutil's behaviour, so the exception is
# injected.


def _raising(exc: BaseException):
    def _factory(pid: int):
        raise exc

    return _factory


def test_a_process_that_vanished_between_the_two_calls_is_stale(
    session_dir: Path, monkeypatch
):
    # Race resolution, deliberate: os.kill() saw it, psutil did not, so it
    # exited in between. Reporting STALE is correct — it is genuinely gone.
    _marker(session_dir)
    monkeypatch.setattr(
        session.psutil, "Process", _raising(psutil.NoSuchProcess(os.getpid()))
    )

    assert liveness(session_dir) == STALE


def test_a_process_we_may_not_inspect_stays_live(session_dir: Path, monkeypatch):
    # Matches the existing PermissionError-from-os.kill rule, which has always
    # read as live rather than "unknown, assume dead".
    _marker(session_dir)
    monkeypatch.setattr(
        session.psutil, "Process", _raising(psutil.AccessDenied(os.getpid()))
    )

    assert liveness(session_dir) == LIVE


def test_a_zombie_stays_live_because_its_pid_is_not_yet_reusable(
    session_dir: Path, monkeypatch
):
    # A zombie has not released its PID, so no other process can be wearing
    # it, and os.kill(pid, 0) succeeds on it today. STALE here would be a
    # behaviour change smuggled in as a fix.
    _marker(session_dir)
    monkeypatch.setattr(
        session.psutil, "Process", _raising(psutil.ZombieProcess(os.getpid()))
    )

    assert liveness(session_dir) == LIVE


def test_an_unexpected_psutil_failure_protects_the_directory(
    session_dir: Path, monkeypatch
):
    # Anything unanticipated must fall to the protective side rather than
    # handing a session to cleanup on the strength of an error nobody mapped.
    _marker(session_dir)
    monkeypatch.setattr(session.psutil, "Process", _raising(OSError("kernel said no")))

    assert liveness(session_dir) == LIVE


def test_an_unreadable_marker_stat_protects_the_directory(
    session_dir: Path, monkeypatch
):
    # No mtime means no comparison is possible; that is not evidence of death.
    _marker(session_dir)
    real_stat = Path.stat

    def _boom(self, *a, **kw):
        if self.name == ".active":
            raise OSError("stat failed")
        return real_stat(self, *a, **kw)

    monkeypatch.setattr(Path, "stat", _boom)

    assert liveness(session_dir) == LIVE


def test_a_dead_pid_is_still_stale_without_consulting_start_times(
    session_dir: Path, monkeypatch
):
    # The cheap os.kill() path must keep short-circuiting: a PID that does not
    # exist is stale whatever the timestamps say, and psutil should not even
    # be reached.
    _marker(session_dir, pid=0x7FFF_FFFE)
    monkeypatch.setattr(
        session.psutil, "Process", _raising(AssertionError("should not be called"))
    )

    assert liveness(session_dir) == STALE


def test_permission_denied_plus_a_vanished_process_stays_live(
    session_dir: Path, monkeypatch
):
    # The asymmetry between the two callers. A PermissionError from os.kill is
    # positive proof the PID is occupied, so psutil failing to find it after
    # the fact must not outrank that proof -- this is the INV-5 rule an
    # existing test in test_app_interrupted_sessions.py already pins, and the
    # recycle check must not quietly erode it.
    _marker(session_dir)
    monkeypatch.setattr(
        session.os, "kill", unittest.mock.Mock(side_effect=PermissionError)
    )
    monkeypatch.setattr(
        session.psutil, "Process", _raising(psutil.NoSuchProcess(os.getpid()))
    )

    assert liveness(session_dir) == LIVE


def test_a_reissued_pid_owned_by_another_user_is_still_caught(
    session_dir: Path, monkeypatch
):
    # ...but the PermissionError path is not a free pass. After a reboot a
    # low-numbered PID is routinely reissued to a root daemon, so os.kill
    # raises PermissionError for a process that is emphatically not the owner.
    # Returning live unconditionally there is what stranded these sessions.
    marker = _marker(session_dir)
    _age_marker(marker, 60)
    monkeypatch.setattr(
        session.os, "kill", unittest.mock.Mock(side_effect=PermissionError)
    )

    assert liveness(session_dir) == STALE


# Knowingly not pinned: the exact tie-break at `started == mtime + grace`.
# Mutating `>` to `>=` survives this file. Both readings are defensible at a
# threshold that is itself a heuristic for clock jitter, and a test that fixed
# one would be pinning float rounding rather than a decision anyone made. It
# is recorded here rather than left as an unexplained gap in the mutant set.
