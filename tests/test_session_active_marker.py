"""
.active liveness marker (INV-5): create/survive-finalize/release, and stale-marker
adoption including the real-multiprocessing serialization/lock-recovery gate.
"""

import fcntl
import json
import multiprocessing
import os
import time
from pathlib import Path

from scarecrow.session import (
    PHASE_AWAITING_DECISION,
    Session,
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
