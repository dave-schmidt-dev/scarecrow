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
import subprocess
import sys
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


# --- owner_create_time: the marker's record of *which* process wrote it -----
#
# The mtime rule above infers identity from file times, which a clock step can
# falsify. Recording the owner's start time makes the common case an identity
# check instead of an inference. It only ever *confirms*: a match short-circuits
# to live, a mismatch falls through to the mtime rule rather than condemning
# the session, because psutil adjusts create_time across clock steps and a
# long-lived writer can store an adjusted value a fresh reader recomputes raw.


def _my_start() -> float:
    return psutil.Process(os.getpid()).create_time()


def test_a_backward_clock_step_past_the_grace_window_no_longer_reaps(session_dir):
    # The residual the mtime rule alone leaves: a clock stepped back further
    # than PID_START_GRACE_SECONDS, then a stamp_active_phase rewrite, backdates
    # the marker below the start time of the process still writing it.
    marker = _marker(session_dir, owner_create_time=_my_start())
    _age_marker(marker, 3600.0)

    assert liveness(session_dir) == LIVE

    # And the test is not vacuous: the same directory without the field is
    # exactly the case the mtime rule gets wrong.
    _marker(session_dir)
    _age_marker(session_dir / ".active", 3600.0)
    assert liveness(session_dir) == STALE


def test_a_mismatched_owner_create_time_does_not_by_itself_condemn(session_dir):
    # A writer that had been running since before a clock step stores an
    # adjusted value; a reader started after it recomputes the raw one. The
    # session is alive and its mtime says so, so the disagreement must not win.
    _marker(session_dir, owner_create_time=_my_start() - 500.0)

    assert liveness(session_dir) == LIVE


def test_a_disagreeing_field_still_lets_a_real_recycle_be_caught(session_dir):
    # The confirmer must not become a blanket protection: with the field
    # disagreeing *and* the marker predating the holder, the mtime rule stands.
    marker = _marker(session_dir, owner_create_time=_my_start() - 500.0)
    _age_marker(marker, 3600.0)

    assert liveness(session_dir) == STALE


@pytest.mark.parametrize("junk", ["not-a-float", True, None, {"t": 1.0}])
def test_a_field_that_is_not_a_number_is_ignored_not_trusted(session_dir, junk):
    # `True` is in here on purpose: bool subclasses int, so an isinstance check
    # written without excluding it would compare True == create_time and, worse,
    # a `1` would be treated as a real timestamp.
    marker = _marker(session_dir, owner_create_time=junk)
    _age_marker(marker, 3600.0)

    assert liveness(session_dir) == STALE


def test_a_new_session_records_the_start_time_of_the_process_that_wrote_it(tmp_path):
    from scarecrow.session import Session

    sess = Session(base_dir=tmp_path)

    data = json.loads((sess.session_dir / ".active").read_text(encoding="utf-8"))
    assert data["owner_create_time"] == _my_start()


def test_a_real_sessions_own_marker_survives_a_backdated_mtime(tmp_path):
    # End to end: the payoff is that a live session this process owns stays
    # protected even when its file times have been made to lie about it.
    from scarecrow.session import Session

    sess = Session(base_dir=tmp_path)
    _age_marker(sess.session_dir / ".active", 3600.0)

    assert session_is_protected(sess.session_dir)


def test_the_phase_stamp_does_not_drop_the_owners_start_time(tmp_path):
    # stamp_active_phase rewrites the marker from a re-read dict; if it ever
    # rebuilt it from scratch instead, every phase-2 session would silently
    # fall back to the mtime rule at the moment it is most likely to be moved.
    from scarecrow.session import Session

    sess = Session(base_dir=tmp_path)
    before = json.loads((sess.session_dir / ".active").read_text(encoding="utf-8"))

    sess.stamp_active_phase(session.PHASE_COMPRESS)

    after = json.loads((sess.session_dir / ".active").read_text(encoding="utf-8"))
    assert after["owner_create_time"] == before["owner_create_time"]


def test_a_start_time_of_zero_protects_rather_than_reaps(session_dir):
    # psutil reports 0.0 for a process whose start time it cannot read. Zero
    # can never exceed a positive mtime, so the comparison below resolves to
    # live on its own -- the protect direction, which is the right one for a
    # reading this uncertain.
    marker = _marker(session_dir, owner_create_time=False)
    _age_marker(marker, 3600.0)

    class _ZeroStart:
        def __init__(self, pid: int) -> None:
            pass

        def create_time(self) -> float:
            return 0.0

    with unittest.mock.patch.object(session.psutil, "Process", _ZeroStart):
        assert liveness(session_dir) == LIVE


# Not pinned, knowingly: dropping `isinstance(stored_start, bool)` from the
# numeric check survives this file, and provably so rather than for want of a
# test. A bool only matters if it compares equal to a real start time, which
# needs `started` to be 0.0 or 1.0 -- and either value is below any positive
# marker mtime, so the rule above already returns live before the field is
# consulted. The guard stays because `owner_create_time` is declared
# `float | None` and passing a bool there is a type lie, not because a verdict
# depends on it.

# Also not closed, and not closeable here: a session *started after* a backward
# clock step, in a launch that predates it. `adjust_proc_create_time` adds
# `abs(diff)` in both of its branches, so that writer stores raw + step while a
# reader started after the step recomputes raw. They disagree, the fall-through
# above sends the question to the mtime rule, and the marker was written on the
# stepped-back clock — so a step larger than the grace window still reads a live
# session as stale. The field cannot fix this: no public psutil API exposes the
# unadjusted value, and reading the private one on either side alone would
# manufacture a mismatch on every ordinary session. Recorded so the next reader
# knows the confirmer narrows this hazard rather than removing it.


# --- The Migration Assistant residual: a marker NEWER than its PID's holder --


def test_a_restored_marker_newer_than_its_pids_holder_reads_live(
    recordings: Path, session_dir: Path
):
    """TASKS.md:104. The inherited-identity case the mtime rule cannot decide.

    A restored Mac presents the old machine's `.device_id`, so its markers are
    not foreign and fall through to the local PID check. Every other test here
    ages the marker *below* its holder's start time, which is the
    Migration-Assistant-during-setup shape: the target booted after the old Mac
    wrote the marker, so every local process postdates it and the session is
    correctly released.

    Restoring onto a Mac that has been running for weeks inverts that. The
    colliding PID is held by a process that started before the old machine's
    last stamp, `create_time < mtime` holds, and the rule reports LIVE for a
    process that provably did not write the marker -- this test spawns the
    holder first and writes the marker afterwards, from the runner.

    Pinned rather than fixed, and deliberately so. The cost is a directory
    protected for as long as that holder runs -- disk, not a recording, which
    is the direction the charter chooses. `owner_create_time` cannot close it
    either: it is a confirmer, and a mismatch falls through to exactly this
    rule by design.

    Honest about its own weight: this kills no mutant the rest of the file
    does not already kill. Both candidates were tried -- neutering the grace
    comparison, and a `pid == os.getpid()` short-circuit -- and existing cases
    caught each one. It earns its place as the only case built from a holder
    that is a genuinely separate live process rather than the runner itself,
    and as the executable form of a limitation that was otherwise recorded
    only in prose, where nothing rechecks it when the rule changes.
    """
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert holder.pid != os.getpid(), "the holder must not be the marker's writer"
        device_id = ensure_local_device_id(recordings)
        marker = _marker(
            session_dir,
            pid=holder.pid,
            owner_device={"kind": LOCAL_DEVICE_KIND, "id": device_id},
        )

        assert liveness(session_dir, recordings) != FOREIGN, (
            "an inherited device id is indistinguishable from this machine's own"
        )
        assert liveness(session_dir, recordings) == LIVE

        # Not vacuous: the verdict turns on the marker's mtime and nothing
        # about the holder. Backdated below that same live PID's start time,
        # the identical directory reads stale.
        started = psutil.Process(holder.pid).create_time()
        os.utime(marker, (started - 60, started - 60))
        assert liveness(session_dir, recordings) == STALE
    finally:
        holder.terminate()
        holder.wait(timeout=10)
