"""Live summary I/O and poll threads never stall or outlive Stop (audit R10).

R10a: a poll thread that outlived ``end()``'s join adopted the next session's
fresh stop event and kept running beside the new thread. R10b: the sidecar
fsyncs and the emit ran under the scheduler lock that ``end()`` (and so Stop)
needs.
"""

from __future__ import annotations

import json
import threading

from scarecrow.live_summary import LiveSummaryScheduler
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


def test_an_older_publication_never_overwrites_a_newer_one(tmp_path) -> None:
    scheduler = _scheduler()
    emitted: list[dict] = []
    scheduler._session_dir = tmp_path
    scheduler._emit_callback = emitted.append
    with scheduler._lock:
        older = scheduler._publish_locked(sections("Older"), None, "ok")
        newer = scheduler._publish_locked(sections("Newer"), None, "ok")
    scheduler._write_publication(newer)
    scheduler._write_publication(older)  # finished its fsync late
    sidecar = json.loads((tmp_path / "live_summary.json").read_text())
    assert sidecar["revision"] == 2
    assert [part["revision"] for part in emitted if "revision" in part] == [2]


def test_a_publication_built_before_end_is_never_written(tmp_path) -> None:
    scheduler = _scheduler()
    emitted: list[dict] = []
    scheduler._session_dir = tmp_path
    scheduler._emit_callback = emitted.append
    with scheduler._lock:
        job = scheduler._publish_locked(sections("Late"), None, "ok")
    scheduler.end()
    scheduler._write_publication(job)
    assert not (tmp_path / "live_summary.json").exists()
    assert all(part.get("activity_only") for part in emitted)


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
