"""Live summary I/O and poll threads never stall or outlive Stop (audit R10).

R10a: a poll thread that outlived ``end()``'s join adopted the next session's
fresh stop event and kept running beside the new thread. R10b: the sidecar
fsyncs and the content and activity emits ran under the scheduler lock that
``end()`` (and so Stop) needs, and a write already running could still land
or emit after ``end()`` returned.
"""

from __future__ import annotations

import json
import threading
import time

from scarecrow import live_summary_publication as publication
from scarecrow.live_summary import LiveSummaryScheduler
from scarecrow.live_summary_publication import DRAIN_TIMEOUT_SECONDS
from tests.test_live_summary import FakeChild, FakeTranscriber, sections
from tests.test_live_summary_append import FakeClock


def _scheduler(**kwargs) -> LiveSummaryScheduler:
    return LiveSummaryScheduler(
        gguf_path="synthetic.gguf",
        clock=FakeClock(),
        transcriber=FakeTranscriber(),
        spawn_fn=lambda _: FakeChild([]),
        signal_fn=lambda pid, sig: None,
        **kwargs,
    )


def test_blocked_emit_does_not_hold_the_scheduler_lock(tmp_path) -> None:
    scheduler = _scheduler()
    entered, gate = threading.Event(), threading.Event()

    def slow_emit(_payload) -> None:
        entered.set()
        gate.wait(5)

    scheduler._session_dir = tmp_path
    scheduler._emit_callback = slow_emit
    content = sections("Decision recorded.")
    writer = threading.Thread(
        target=scheduler._publish, args=(content, content, "ok"), daemon=True
    )
    writer.start()
    try:
        assert entered.wait(5)
        assert scheduler._lock.acquire(timeout=1.0), "emit held the scheduler lock"
        scheduler._lock.release()
        assert scheduler.revision == 1
    finally:
        gate.set()
        writer.join(5)


def _content(emitted: list[dict]) -> list[dict]:
    return [part for part in emitted if not part.get("activity_only")]


def test_an_older_publication_never_overwrites_a_newer_one(tmp_path) -> None:
    scheduler = _scheduler()
    emitted: list[dict] = []
    scheduler._session_dir = tmp_path
    scheduler._emit_callback = emitted.append
    with scheduler._publish_io_lock:  # hold the drain: both stay queued
        scheduler._publish(sections("Older"), None, "ok")
        scheduler._publish(sections("Newer"), None, "ok")
    newer, older = scheduler._outbox.pop(), scheduler._outbox.pop()
    scheduler._process_publication(newer)
    scheduler._process_publication(older)  # finished its fsync late
    sidecar = json.loads((tmp_path / "live_summary.json").read_text())
    assert sidecar["revision"] == 2
    assert [part["revision"] for part in _content(emitted)] == [2]


def test_a_publication_queued_before_end_is_never_written(tmp_path) -> None:
    scheduler = _scheduler()
    emitted: list[dict] = []
    scheduler._session_dir = tmp_path
    scheduler._emit_callback = emitted.append
    with scheduler._publish_io_lock:
        scheduler._publish(sections("Late"), None, "ok")
    scheduler.end()
    scheduler._drain_publications()
    assert not (tmp_path / "live_summary.json").exists()
    assert _content(emitted) == []  # only end()'s own cleared activity


def test_blocked_activity_emit_never_wedges_end(tmp_path) -> None:
    scheduler = _scheduler()
    entered, gate = threading.Event(), threading.Event()
    emitted: list[dict] = []

    def slow_emit(payload) -> None:
        emitted.append(payload)
        entered.set()
        gate.wait(10)

    scheduler._session_dir = tmp_path
    scheduler._emit_callback = slow_emit
    worker = threading.Thread(
        target=scheduler._set_activity, args=("inference",), daemon=True
    )
    worker.start()
    try:
        assert entered.wait(5)
        assert scheduler._lock.acquire(timeout=1.0), "activity emit held the lock"
        scheduler._lock.release()
        started = time.monotonic()
        scheduler.end()  # bounded by the drain timeout, not by the sink
        assert time.monotonic() - started < DRAIN_TIMEOUT_SECONDS + 1.0
    finally:
        gate.set()
        worker.join(5)
    # The blocked transition, then at most end()'s own cleared status.
    assert emitted[0]["activity"]["phase"] == "inference"
    assert all(part["activity"] is None for part in emitted[1:])


def test_a_write_already_running_at_end_never_commits_or_emits(
    tmp_path, monkeypatch
) -> None:
    scheduler = _scheduler()
    emitted: list[dict] = []
    in_fsync, gate = threading.Event(), threading.Event()
    real_fsync = publication.os.fsync

    def slow_fsync(fd) -> None:
        in_fsync.set()
        gate.wait(10)
        real_fsync(fd)

    monkeypatch.setattr(publication.os, "fsync", slow_fsync)
    scheduler._session_dir = tmp_path
    scheduler._emit_callback = emitted.append
    writer = threading.Thread(
        target=scheduler._publish, args=(sections("Racing"), None, "ok"), daemon=True
    )
    writer.start()
    assert in_fsync.wait(5)
    ender = threading.Thread(target=scheduler.end, daemon=True)
    ender.start()
    ender.join(0.3)
    assert ender.is_alive(), "end() returned before the running write drained"
    gate.set()
    ender.join(5)
    writer.join(5)
    assert not ender.is_alive() and not writer.is_alive()
    assert sorted(p.name for p in tmp_path.iterdir()) == []
    assert _content(emitted) == []


def test_stale_poll_thread_exits_once_the_next_session_begins(tmp_path) -> None:
    scheduler = _scheduler(poll_interval=0.01)
    for step in ("_poll_speaker_ops", "_poll_effective_document", "_poll_admission"):
        setattr(scheduler, step, lambda: None)
    scheduler._maybe_start_refresh = lambda: None
    stuck_on, entered, gate = [], threading.Event(), threading.Event()

    def read_transcript() -> None:
        if not stuck_on:
            stuck_on.append(threading.current_thread())
            entered.set()
            gate.wait(10)  # outlives end()'s two-second join

    scheduler._read_transcript = read_transcript
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    scheduler.begin(first)
    assert entered.wait(5)
    stale = stuck_on[0]
    scheduler.begin(second)  # end() gives up on the stuck thread
    assert stale.is_alive()
    gate.set()
    stale.join(2.0)
    try:
        assert not stale.is_alive(), "the old poll thread adopted the new session"
    finally:
        scheduler.end()


def test_a_slow_speaker_op_read_never_lands_in_the_next_session(
    tmp_path, monkeypatch
) -> None:
    import scarecrow.live_summary as module

    scheduler = _scheduler()
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    (first / module.SPEAKER_OPS_FILENAME).write_text("{}\n")
    scheduler._session_dir = first

    def slow_read(_session_dir):
        scheduler._session_dir = second  # Stop, then the next recording began
        return [{"op": "assign", "entry_id": "e1", "speaker": "s1"}], None

    monkeypatch.setattr(module, "read_ops", slow_read)
    scheduler._poll_speaker_ops()
    assert scheduler._speaker_ops == [] and scheduler._seen_ops == 0
