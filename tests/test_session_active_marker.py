"""
.active liveness marker (INV-5): create/survive-finalize/release, and stale-marker
adoption including the real-multiprocessing serialization/lock-recovery gate.
"""

import fcntl
import json
import multiprocessing
import os
import stat
import time
from pathlib import Path

import pytest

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


def test_explicit_legacy_claim_and_guarded_rollback_keep_exact_bytes(tmp_path):
    session = Session(base_dir=tmp_path)
    session.finalize()
    raw = b'{ "pid": 2000000000, "phase": "awaiting-decision", "unknown": 17 }\n'
    session.active_marker_path.write_bytes(raw)
    recovered = Session.open_existing(session.session_dir)
    claimed = recovered.claim_legacy_reprocessing_marker(raw)
    assert claimed is not None
    marker = json.loads(claimed)
    assert marker["owner"] == "local-capture" and marker["pid"] == os.getpid()
    assert marker["unknown"] == 17
    assert marker["legacy_reprocessing"]["previous_phase"] == "awaiting-decision"
    assert session_is_live(session.session_dir)
    assert recovered.rollback_legacy_reprocessing_marker(raw, claimed, None)
    assert session.active_marker_path.read_bytes() == raw


def test_explicit_legacy_claim_refuses_changed_and_foreign_live_rollback(tmp_path):
    session = Session(base_dir=tmp_path)
    session.finalize()
    raw = b'{"pid":2000000000,"phase":"summarize"}'
    changed = raw + b"\n"
    session.active_marker_path.write_bytes(changed)
    recovered = Session.open_existing(session.session_dir)
    assert recovered.claim_legacy_reprocessing_marker(raw) is None
    assert session.active_marker_path.read_bytes() == changed
    claimed = recovered.claim_legacy_reprocessing_marker(changed)
    assert claimed is not None
    foreign = dict(json.loads(claimed), pid=os.getpid(), foreign_update=True)
    foreign_raw = json.dumps(foreign).encode()
    session.active_marker_path.write_bytes(foreign_raw)
    assert not recovered.rollback_legacy_reprocessing_marker(changed, claimed, None)
    assert session.active_marker_path.read_bytes() == foreign_raw


def test_explicit_legacy_claim_preserves_colliding_temporary_file(tmp_path):
    session = Session(base_dir=tmp_path)
    session.finalize()
    raw = b'{"pid":2000000000,"phase":"compress"}'
    session.active_marker_path.write_bytes(raw)
    temporary = session.session_dir / f".active.{os.getpid()}.legacy.tmp"
    temporary.write_bytes(b"another operation's bytes")
    assert session.claim_legacy_reprocessing_marker(raw) is None
    assert session.active_marker_path.read_bytes() == raw
    assert temporary.read_bytes() == b"another operation's bytes"


def test_explicit_legacy_claim_serializes_competing_sessions(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    session = Session(base_dir=tmp_path)
    session.finalize()
    raw = b'{"pid":2000000000,"phase":"diarize"}'
    session.active_marker_path.write_bytes(raw)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                Session.open_existing(
                    session.session_dir
                ).claim_legacy_reprocessing_marker,
                raw,
            )
            for _ in range(2)
        ]
        claims = [future.result(timeout=5) for future in futures]
    assert sum(claim is not None for claim in claims) == 1
    assert session_is_live(session.session_dir)


def _legacy_claim_child(directory, raw, start, results, release):
    """Compete using the real marker lock, keeping a winning owner alive."""
    if not start.wait(5):
        return
    claimed = Session.open_existing(Path(directory)).claim_legacy_reprocessing_marker(
        raw
    )
    results.put(claimed is not None)
    if claimed is not None:
        release.wait(5)


def test_explicit_legacy_claim_has_one_live_process_winner(tmp_path):
    session = Session(base_dir=tmp_path)
    session.finalize()
    raw = b'{"pid":2000000000,"phase":"summarize"}'
    session.active_marker_path.write_bytes(raw)
    context = multiprocessing.get_context("spawn")
    start, release, results = context.Event(), context.Event(), context.Queue()
    children = [
        context.Process(
            target=_legacy_claim_child,
            args=(str(session.session_dir), raw, start, results, release),
        )
        for _ in range(2)
    ]
    try:
        for child in children:
            child.start()
        start.set()
        assert sum(results.get(timeout=8) for _ in children) == 1
        assert session_is_live(session.session_dir)
    finally:
        release.set()
        for child in children:
            child.join(8)
            if child.is_alive():
                child.kill()
                child.join(3)
            assert not child.is_alive()
        results.close()
        results.join_thread()
    assert all(child.exitcode == 0 for child in children)


@pytest.mark.parametrize(
    "failure", [None, "replace", "directory_fsync1", "directory_fsync2"]
)
def test_legacy_rollback_retires_checkpoint_only_after_durable_marker(
    tmp_path, monkeypatch, failure
):
    from scarecrow.session import active_marker

    session = Session(base_dir=tmp_path)
    session.finalize()
    raw = b'{"pid":2000000000,"phase":"summarize"}'
    session.active_marker_path.write_bytes(raw)
    claimed = session.claim_legacy_reprocessing_marker(raw)
    assert claimed is not None
    checkpoint = b'{"version":1,"owned":"failed-start"}\n'
    checkpoint_path = session.session_dir / ".native-pipeline.json"
    checkpoint_path.write_bytes(checkpoint)
    replace = active_marker.os.replace
    fsync = active_marker.os.fsync
    directory_syncs = []

    def fail_replace(*args, **kwargs):
        if failure == "replace" and args[1] == ".active":
            raise OSError("synthetic marker replacement failed")
        return replace(*args, **kwargs)

    def fail_directory_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directory_syncs.append(fd)
            if failure == f"directory_fsync{len(directory_syncs)}":
                raise OSError("synthetic directory durability failure")
        return fsync(fd)

    monkeypatch.setattr(active_marker.os, "replace", fail_replace)
    monkeypatch.setattr(active_marker.os, "fsync", fail_directory_fsync)
    restored = session.rollback_legacy_reprocessing_marker(raw, claimed, checkpoint)
    assert restored is (failure is None)
    assert session.active_marker_path.read_bytes() == (
        claimed if failure == "replace" else raw
    )
    if failure in {"replace", "directory_fsync1"}:
        assert checkpoint_path.read_bytes() == checkpoint
    else:
        assert not checkpoint_path.exists()
    assert len(directory_syncs) == (
        0 if failure == "replace" else 1 if failure == "directory_fsync1" else 2
    )
    assert not list(session.session_dir.glob(".active.*.legacy.tmp"))
