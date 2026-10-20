"""Dropped live-STT audio is located and left in ``stt_gaps.json`` (audit R8).

The loss ledger only counted dropped audio; nothing said where in the session
the transcript has a hole, so it could not be found or re-transcribed.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np

from scarecrow.batch_jobs.dropped_intervals import (
    MAX_INTERVALS,
    SIDECAR_NAME,
    SIDECAR_SCHEMA,
    DroppedIntervalLog,
)
from scarecrow.capture_executor.teardown import TeardownMixin
from tests.test_batch_jobs import _core

RATE = 16000


def test_contiguous_drops_coalesce_and_other_sources_do_not() -> None:
    log = DroppedIntervalLog()
    log.record("mic", 10, 5 * RATE, RATE, "inflight_skips")
    log.record("mic", 15, 5 * RATE, RATE, "inflight_skips")
    log.record("sys", 15, 5 * RATE, RATE, "inflight_skips")
    log.record("mic", 60, RATE, RATE, "timeout_drops")
    log.record("mic", None, RATE, RATE, "stale_drops")  # not locatable
    log.record("mic", 70, 0, RATE, "stale_drops")  # no audio
    intervals, truncated = log.snapshot()
    assert [(i["source"], i["start_s"], i["duration_s"]) for i in intervals] == [
        ("mic", 10.0, 10.0),
        ("sys", 15.0, 5.0),
        ("mic", 60.0, 1.0),
    ]
    assert truncated == 0
    assert {"source", "start_s", "duration_s", "bucket"} <= set(intervals[0])
    assert intervals[0]["bounds"] == "none" and intervals[0]["ranges"] == []


def test_log_is_bounded() -> None:
    log = DroppedIntervalLog()
    for index in range(MAX_INTERVALS + 3):
        log.record("mic", index * 10, RATE, RATE, "breaker_skips")
    intervals, truncated = log.snapshot()
    assert len(intervals) == MAX_INTERVALS and truncated == 3


def test_coordinator_locates_refused_and_worker_reported_drops() -> None:
    core = _core()
    core._record_drop("inflight_skips", "sys", np.zeros(3 * RATE), 42)

    class _Transcriber:
        def transcribe_batch(self, audio, elapsed, *, source, **_kwargs):
            # The daemon reports loss from inside the job, on the worker.
            core._record_loss("timeout_drops", len(audio))

    core._bindings.transcriber = _Transcriber()
    core._run_batch(1, "mic", False, core._monotonic(), None, None, np.zeros(RATE), 7)
    core._record_loss("timeout_drops", RATE)  # off the worker: count only
    intervals, _ = core._snapshot().dropped
    assert [(i["source"], i["start_s"], i["bucket"]) for i in intervals] == [
        ("sys", 42.0, "inflight_skips"),
        ("mic", 7.0, "timeout_drops"),
    ]
    assert core._loss.timeout_drops == 2


def test_a_failed_final_tail_locates_its_loss() -> None:
    from tests.test_batching import FakeRecorder

    core = _core()

    class _Transcriber:
        def transcribe_batch(self, audio, elapsed, *, source="mic", **_kwargs):
            core._record_loss("failed_drops", len(audio))  # reported, then fails
            raise RuntimeError("daemon lost the tail")

    core._bindings.transcriber = _Transcriber()
    core._flush_final(FakeRecorder(drain_buffer_result=np.zeros(RATE)), None)
    core._shutdown(wait=True)
    intervals, _ = core._snapshot().dropped
    assert [(i["source"], i["bucket"], i["duration_s"]) for i in intervals] == [
        ("mic", "failed_drops", 1.0)
    ]


class _Owner(TeardownMixin):
    def __init__(self) -> None:
        self.statuses: list[tuple[str, bool]] = []

    def _runtime_status(self, message, *, warning=False, error=False):
        self.statuses.append((message, warning))


def _batch(intervals, truncated=0):
    snapshot = SimpleNamespace(dropped=(tuple(intervals), truncated))
    return SimpleNamespace(snapshot=snapshot)


def test_stop_writes_the_sidecar_and_warns_once(tmp_path) -> None:
    owner = _Owner()
    gap = {"source": "mic", "start_s": 12.0, "duration_s": 4.5, "bucket": "x"}
    owner._write_stt_gaps(SimpleNamespace(session_dir=tmp_path), _batch([gap], 2))
    sidecar = json.loads((tmp_path / SIDECAR_NAME).read_text())
    assert sidecar == {
        "schema": SIDECAR_SCHEMA,
        "dropped_seconds": 4.5,
        "intervals": [gap],
        "truncated": 2,
    }
    assert len(owner.statuses) == 1 and owner.statuses[0][1] is True
    assert "3 stretches" in owner.statuses[0][0]


def test_clean_session_and_write_failure_never_block_stop(tmp_path) -> None:
    owner = _Owner()
    owner._write_stt_gaps(SimpleNamespace(session_dir=tmp_path), _batch([]))
    owner._write_stt_gaps(SimpleNamespace(session_dir=tmp_path), None)
    owner._write_stt_gaps(SimpleNamespace(session_dir=tmp_path), object())
    assert not (tmp_path / SIDECAR_NAME).exists() and owner.statuses == []
    gap = {"source": "mic", "start_s": 0.0, "duration_s": 1.0, "bucket": "x"}
    missing = SimpleNamespace(session_dir=tmp_path / "gone")
    owner._write_stt_gaps(missing, _batch([gap]))  # logged, not raised
    assert owner.statuses == []


def test_stop_path_writes_gaps_before_finalize() -> None:
    import inspect

    source = inspect.getsource(TeardownMixin._stop_locked)
    assert source.index("_write_stt_gaps(") < source.index("session.finalize")
    assert "_write_stt_gaps" not in inspect.getsource(TeardownMixin._discard_locked)
