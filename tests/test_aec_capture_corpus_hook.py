"""
Opt-in post-AEC corpus capture hook (Config.AEC_CAPTURE_CORPUS): writer threading,
durable .tmp-rename close, and INV-6 failure-path surfacing.
"""

from __future__ import annotations

import logging
import queue
from pathlib import Path

import numpy as np

from scarecrow.aec_capture import (
    FRAME_SAMPLES,
    EchoCancelledCapture,
)
from scarecrow.config import Config
from tests._aec_capture_support import _drain_queue, _get_callback, _push_random_block
from tests._aec_capture_support import aec_env as aec_env

# ---------------------------------------------------------------------------
# Opt-in post-AEC corpus capture hook (Config.AEC_CAPTURE_CORPUS, task A.2)
# ---------------------------------------------------------------------------


def test_capture_hook_noop_when_disabled(aec_env, tmp_path, monkeypatch) -> None:
    """Flag off (default): no corpus thread/queue, nothing written."""
    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus._corpus_sink_dir", lambda: tmp_path
    )
    cfg = Config(SAMPLE_RATE=16000)
    assert cfg.AEC_CAPTURE_CORPUS is False
    cap = EchoCancelledCapture(cfg=cfg)

    cap.start()

    assert cap._corpus_queue is None
    assert cap._corpus_thread is None

    callback = _get_callback(aec_env["fake_sd"])
    _push_random_block(callback, 4096, seed=7)
    _drain_queue(cap)

    assert cap._corpus_queue is None
    assert list(tmp_path.iterdir()) == []
    cap.stop()


def test_capture_hook_writer_on_own_thread_when_enabled(
    aec_env, tmp_path, monkeypatch
) -> None:
    """Flag on: writer runs on its own thread and a frame reaches the sink."""
    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus._corpus_sink_dir", lambda: tmp_path
    )
    cfg = Config(SAMPLE_RATE=16000, AEC_CAPTURE_CORPUS=True)
    cap = EchoCancelledCapture(cfg=cfg)

    cap.start()

    assert cap._corpus_queue is not None
    assert cap._corpus_thread is not None
    assert cap._corpus_thread.name == "aec-corpus-writer"
    assert cap._corpus_thread.name != cap._processing_thread.name

    callback = _get_callback(aec_env["fake_sd"])
    _push_random_block(callback, 4096, seed=8)
    _drain_queue(cap)
    cap._corpus_queue.join()

    cap.stop()

    assert cap._corpus_queue is None
    assert cap._corpus_thread is None

    sink_files = list(tmp_path.iterdir())
    assert len(sink_files) == 1
    assert sink_files[0].suffix == ".wav"
    assert sink_files[0].stat().st_size > 0


# ---------------------------------------------------------------------------
# Durable .tmp-rename close + start-failure resource release (task A.3)
# ---------------------------------------------------------------------------


def test_capture_hook_writer_closes_durably_before_read(tmp_path) -> None:
    """Clean stop (None sentinel) closes the wave file and renames the
    .tmp to a final *.wav; a writer that dies mid-session WITHOUT the
    sentinel (e.g. killed) leaves only an orphaned .tmp that the final-name
    glob never sees/counts.

    Drives ``_corpus_writer_loop`` directly against a controlled queue
    (bypassing the real thread/``_start_corpus_writer``) so the crash is
    deterministic -- no thread races.
    """
    frame = np.zeros(FRAME_SAMPLES, dtype=np.float32)

    # -- crash case: queue.get() raises on its 2nd call, after one real
    # frame has already been written -- simulates the writer thread dying
    # mid-session without ever receiving the clean None sentinel.
    crash_dir = tmp_path / "crash"
    crash_dir.mkdir()
    cap_crash = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap_crash._corpus_queue = queue.Queue()
    cap_crash._corpus_queue.put(frame)
    real_get = cap_crash._corpus_queue.get
    calls = {"n": 0}

    def _get_then_die(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("simulated writer crash")
        return real_get(*args, **kwargs)

    cap_crash._corpus_queue.get = _get_then_die

    cap_crash._corpus_writer_loop(crash_dir)  # must not raise (caught + logged)

    tmp_files = list(crash_dir.glob("*.wav.tmp"))
    final_files = list(crash_dir.glob("*.wav"))
    assert len(tmp_files) == 1, "orphaned .tmp must remain after a non-clean exit"
    assert final_files == [], "final *.wav glob must never see the orphaned .tmp"

    # -- happy path: clean stop (None sentinel) produces a final *.wav with
    # no lingering .tmp --
    happy_dir = tmp_path / "happy"
    happy_dir.mkdir()
    cap_clean = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap_clean._corpus_queue = queue.Queue()
    cap_clean._corpus_queue.put(frame)
    cap_clean._corpus_queue.put(None)

    cap_clean._corpus_writer_loop(happy_dir)

    final_files = list(happy_dir.glob("*.wav"))
    tmp_files = list(happy_dir.glob("*.wav.tmp"))
    assert len(final_files) == 1, "clean stop must produce a final *.wav"
    assert tmp_files == [], "clean stop must leave no lingering .tmp"
    assert final_files[0].stat().st_size > 0


def test_capture_hook_start_failure_releases_resources(
    aec_env, tmp_path, monkeypatch
) -> None:
    """A forced start failure must release _corpus_queue/_corpus_thread back
    to None AND leave primary AEC processing unaffected."""

    def _unwritable_sink_dir() -> Path:
        # A path under a file (not a directory) so mkdir(parents=True) raises
        # NotADirectoryError -- deterministic, no permissions gymnastics.
        blocker = tmp_path / "blocker"
        blocker.write_text("not a directory")
        return blocker / "aec-corpus"

    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus._corpus_sink_dir", _unwritable_sink_dir
    )
    cfg = Config(SAMPLE_RATE=16000, AEC_CAPTURE_CORPUS=True)
    cap = EchoCancelledCapture(cfg=cfg)

    cap.start()

    assert cap._corpus_queue is None, "queue must be released on start failure"
    assert cap._corpus_thread is None, "thread must be released on start failure"

    # Primary AEC processing must still run normally without the hook.
    assert cap.is_alive
    callback = _get_callback(aec_env["fake_sd"])
    _push_random_block(callback, 4096, seed=11)
    _drain_queue(cap)

    audio = cap.drain_buffer()
    assert audio is not None, "primary AEC path must be unaffected by hook failure"

    cap.stop()


# ---------------------------------------------------------------------------
# INV-6 surfacing on the hook's own failure paths (task A.4)
# ---------------------------------------------------------------------------


def test_capture_hook_write_failure_is_surfaced_and_non_fatal(
    aec_env, tmp_path, monkeypatch, caplog
) -> None:
    """A genuine write failure (disk full, permission error, ...) must log a
    WARNING and disable ONLY the corpus hook -- never raise into AEC
    processing (INV-6).
    """
    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus._corpus_sink_dir", lambda: tmp_path
    )

    class _FailingWaveFile:
        """Minimal ``wave.open()`` stand-in whose ``writeframes`` always
        raises -- simulates a disk-full/permission write failure without
        needing real filesystem gymnastics."""

        def setnchannels(self, _n: int) -> None: ...
        def setsampwidth(self, _n: int) -> None: ...
        def setframerate(self, _n: int) -> None: ...

        def writeframes(self, _data: bytes) -> None:
            raise OSError("simulated disk-full write failure")

        def __enter__(self) -> _FailingWaveFile:
            return self

        def __exit__(self, *exc_info: object) -> bool:
            return False

    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus.wave.open", lambda *a, **k: _FailingWaveFile()
    )

    cfg = Config(SAMPLE_RATE=16000, AEC_CAPTURE_CORPUS=True)
    cap = EchoCancelledCapture(cfg=cfg)
    cap.start()

    corpus_queue = cap._corpus_queue
    assert corpus_queue is not None

    frame = np.full(FRAME_SAMPLES, 0.1, dtype=np.float32)
    with caplog.at_level(logging.WARNING, logger="scarecrow.aec_capture"):
        cap._process_frame(frame, frame)  # exactly one corpus hand-off
        # Blocks until the writer's finally-block task_done() fires for
        # this item -- true whether the write succeeds or fails, and the
        # writer nulls self._corpus_queue strictly BEFORE that task_done()
        # (same except block), so once this returns the hook is already
        # disabled. Deterministic -- no thread-join/sleep race needed.
        corpus_queue.join()

    assert cap._corpus_queue is None, "write failure must disable the hook"

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "disabl" in r.message.lower() and "corpus" in r.message.lower()
        for r in warnings
    ), "expected a WARNING naming the write failure and the hook disabling"

    # AEC processing keeps running: a subsequent frame still reaches the
    # primary buffer even though corpus capture is now off.
    frame2 = np.full(FRAME_SAMPLES, 0.2, dtype=np.float32)
    cap._process_frame(frame2, frame2)
    audio = cap.drain_buffer()
    assert audio is not None, "primary AEC path must be unaffected (INV-6)"

    cap.stop()  # must not raise or hang (no writer self-join)


def test_capture_hook_queue_overflow_drops_with_warning(aec_env, caplog) -> None:
    """A full corpus queue must drop the OLDEST pending frame (not the
    newest) and log a WARNING naming the drop -- AEC processing must keep
    running unaffected (INV-6).
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    assert cap._corpus_queue is None  # flag off -- no writer thread draining

    # Attach a small queue directly (no consumer thread attached) so
    # fill/overflow is fully deterministic -- nothing races to drain it out
    # from under the test.
    maxsize = 3
    cap._corpus_queue = queue.Queue(maxsize=maxsize)

    def _frame(value: float) -> np.ndarray:
        return np.full(FRAME_SAMPLES, value, dtype=np.float32)

    zero = _frame(0.0)
    with caplog.at_level(logging.WARNING, logger="scarecrow.aec_capture"):
        cap._process_frame(_frame(0.1), zero)
        cap._process_frame(_frame(0.2), zero)
        cap._process_frame(_frame(0.3), zero)  # queue now full at maxsize=3
        cap._process_frame(_frame(0.4), zero)  # must drop OLDEST (0.1)

    # Oldest-drop semantics: remaining contents are [0.2, 0.3, 0.4] in FIFO
    # order -- NOT [0.1, 0.2, 0.3], which would mean the newest was dropped
    # instead of the oldest.
    remaining = []
    while True:
        try:
            remaining.append(cap._corpus_queue.get_nowait())
        except queue.Empty:
            break
    assert len(remaining) == maxsize
    remaining_values = [round(float(item[0]), 1) for item in remaining]
    assert remaining_values == [0.2, 0.3, 0.4], (
        f"expected oldest-frame dropped, remaining {remaining_values}"
    )

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "drop" in r.message.lower() and "queue" in r.message.lower() for r in warnings
    ), "expected a WARNING naming the queue-overflow drop"

    # AEC keeps running: all 4 frames' audio reached the primary buffer
    # regardless of the corpus-queue overflow (INV-6).
    audio = cap.drain_buffer()
    assert audio is not None

    cap.stop()
