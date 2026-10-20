"""Actual callback/DSP/corpus termination evidence under synthetic hardware."""

from __future__ import annotations

import threading
import time
import wave

import numpy as np
import pytest

from scarecrow.aec_capture import EchoCancelledCapture, FarFrameSinkHolder
from scarecrow.aec_capture.components import AECTerminalError
from scarecrow.config import Config
from tests._aec_capture_support import FakeInputStream, _fake_handle, _get_callback
from tests._aec_capture_support import aec_env as aec_env
from tests.helpers import wait_until


def block(samples=480):
    return np.full((samples, 3), 0.1, dtype=np.float32)


def wait_for(predicate):
    wait_until(
        predicate,
        timeout=1.0,
        interval=0.002,
        message="Synthetic worker did not reach barrier",
    )


def finish_retained_workers(cap):
    """Release only test-owned workers after retained-evidence assertions."""
    cap._processing_stop.set()
    cap._corpus_stop.set()
    for worker in (cap._processing_thread, cap._corpus_thread):
        if worker is not None:
            worker.join(timeout=2.0)
            assert not worker.is_alive()
    if cap._stream is not None:
        cap._stream.stop()
        cap._stream.close()


def test_full_queue_drains_accepted_frames_once_before_terminal_close(aec_env):
    holder = FarFrameSinkHolder()
    far = []
    holder.target = lambda pcm: far.append(pcm.copy())
    cap = EchoCancelledCapture(cfg=Config(), far_sink_holder=holder)
    cap.start()
    entered, release = threading.Event(), threading.Event()
    apm = cap._apm
    process = apm.process_stream

    def delayed(frame):
        entered.set()
        assert release.wait(timeout=2.0)
        process(frame)

    apm.process_stream = delayed
    cap._queue.maxsize = 2
    callback = _get_callback(aec_env["fake_sd"])
    callback(block(), 480, None, None)
    assert entered.wait(timeout=1.0)
    callback(block(), 480, None, None)
    callback(block(), 480, None, None)
    assert cap._queue.full()
    stream, handle = cap._stream, cap._handle
    outcomes = []
    stopper = threading.Thread(
        target=lambda: outcomes.append(cap.stop(deadline=time.monotonic() + 2.0))
    )
    stopper.start()
    try:
        wait_for(lambda: not cap._callback_admission)
        callback(block(), 480, None, None)
        assert len(far) == 3
        assert cap._stream is stream and cap._handle is handle and cap._apm is apm
        assert not stream.closed and not aec_env["destroyed"]
    finally:
        release.set()
        stopper.join(timeout=2.0)
    assert not stopper.is_alive() and len(outcomes) == 1 and outcomes[0].ok
    assert apm.calls.count("stream") == 3 and len(far) == 3
    audio = cap.drain_buffer()
    assert audio is not None and len(audio) == 480
    assert outcomes[0].near_residual_samples == outcomes[0].far_residual_samples == 0
    assert stream.closed and aec_env["destroyed"] == [handle]


def test_callback_fence_includes_synchronous_far_tee_and_rejects_late_effects(aec_env):
    holder = FarFrameSinkHolder()
    entered, release = threading.Event(), threading.Event()
    seen = []

    def sink(pcm):
        entered.set()
        assert release.wait(timeout=2.0)
        seen.append(pcm.copy())

    holder.target = sink
    cap = EchoCancelledCapture(cfg=Config(), far_sink_holder=holder)
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    feeder = threading.Thread(target=lambda: callback(block(), 480, None, None))
    feeder.start()
    assert entered.wait(timeout=1.0)
    queue, worker, stream, handle, apm = (
        cap._queue,
        cap._processing_thread,
        cap._stream,
        cap._handle,
        cap._apm,
    )
    try:
        before = time.monotonic()
        with pytest.raises(AECTerminalError) as failure:
            cap.stop(deadline=before + 0.06)
        outcome = failure.value.outcome
        assert time.monotonic() - before < 0.2
        assert not outcome.callbacks_terminated and not outcome.dsp_terminated
        assert outcome.near_residual_samples is outcome.far_residual_samples is None
        callback(block(), 480, None, None)
        assert seen == [] and cap._callbacks_inflight == 1
        assert cap._queue is queue and cap._processing_thread is worker
        assert cap._stream is stream and cap._handle is handle and cap._apm is apm
        assert cap._far_sink_holder is holder and holder._target is sink
        assert not stream.closed
        assert aec_env["destroyed"] == []
        with pytest.raises(AECTerminalError) as replay:
            cap.stop()
        assert replay.value.outcome is outcome
    finally:
        release.set()
        feeder.join(timeout=1.0)
        finish_retained_workers(cap)
    assert not feeder.is_alive() and len(seen) == 1


def test_dsp_timeout_retains_live_queue_apm_and_unknown_residual(aec_env):
    cap = EchoCancelledCapture(cfg=Config())
    cap.start()
    entered, release = threading.Event(), threading.Event()
    process = cap._apm.process_stream

    def delayed(frame):
        entered.set()
        assert release.wait(timeout=2.0)
        process(frame)

    cap._apm.process_stream = delayed
    _get_callback(aec_env["fake_sd"])(block(), 480, None, None)
    assert entered.wait(timeout=1.0)
    queue, worker, apm = cap._queue, cap._processing_thread, cap._apm
    try:
        with pytest.raises(AECTerminalError) as failure:
            cap.stop(deadline=time.monotonic() + 0.04)
        outcome = failure.value.outcome
        assert outcome.callbacks_terminated and not outcome.dsp_terminated
        assert outcome.deadline_exceeded and outcome.near_residual_samples is None
        assert cap._queue is queue and cap._processing_thread is worker
        assert cap._apm is apm and cap._handle is aec_env["handle"]
        assert not cap._stream.closed and aec_env["destroyed"] == []
    finally:
        release.set()
        finish_retained_workers(cap)


def test_partial_tail_is_counted_without_padding_or_resampler_state_audio(aec_env):
    cap = EchoCancelledCapture(cfg=Config())
    cap.start()
    _get_callback(aec_env["fake_sd"])(block(1000), 1000, None, None)
    outcome = cap.stop()
    assert outcome.ok and outcome.dsp_terminated
    assert outcome.near_residual_samples == outcome.far_residual_samples == 14
    assert len(cap._near_carry) == len(cap._far_carry) == 14
    assert cap._near_resampler._carry_sample is not None
    audio = cap.drain_buffer()
    assert audio is not None and len(audio) == 320
    assert cap.drain_buffer() is None
    assert not hasattr(outcome, "timestamp")


def test_logged_dsp_error_is_not_successful_terminal_evidence(aec_env):
    cap = EchoCancelledCapture(cfg=Config())
    cap.start()

    def failed(_frame):
        raise OSError("synthetic DSP failure")

    cap._apm.process_stream = failed
    _get_callback(aec_env["fake_sd"])(block(), 480, None, None)
    with pytest.raises(AECTerminalError, match="synthetic DSP failure") as failure:
        cap.stop()
    assert failure.value.outcome.dsp_terminated
    assert failure.value.outcome.stream_closed
    assert failure.value.outcome.aggregate_released
    assert not failure.value.outcome.ok


@pytest.mark.parametrize("resource", ["stream", "aggregate"])
def test_persistent_hardware_close_failure_retains_exact_ownership(
    aec_env, monkeypatch, resource
):
    cap = EchoCancelledCapture(cfg=Config())
    cap.start()
    stream, handle, apm = cap._stream, cap._handle, cap._apm
    close = stream.close

    def failed(*_args):
        raise OSError(f"synthetic {resource} close failure")

    if resource == "stream":
        stream.close = failed
    else:
        monkeypatch.setattr(
            "scarecrow.aec_capture.capture.destroy_mic_tap_aggregate", failed
        )
    try:
        with pytest.raises(AECTerminalError, match=f"synthetic {resource}") as failure:
            cap.stop()
        assert failure.value.outcome.callbacks_terminated
        assert failure.value.outcome.dsp_terminated
        assert cap._handle is handle and cap._apm is apm
        assert aec_env["destroyed"] == []
        if resource == "stream":
            assert cap._stream is stream and not failure.value.outcome.stream_closed
        else:
            assert cap._stream is None and failure.value.outcome.stream_closed
        with pytest.raises(AECTerminalError) as replay:
            cap.stop()
        assert replay.value.outcome is failure.value.outcome
    finally:
        stream.close = close
        close()


def test_failed_start_retains_unresolved_stream_and_blocks_duplicate_start(aec_env):
    class FailedStream(FakeInputStream):
        def start(self):
            raise OSError("synthetic startup failure")

        def close(self):
            raise OSError("synthetic startup close failure")

    aec_env["fake_sd"].InputStream.side_effect = lambda **kw: FailedStream(**kw)
    cap = EchoCancelledCapture(cfg=Config())
    with pytest.raises(AECTerminalError) as failure:
        cap.start()
    assert failure.value.outcome.startup_error == "synthetic startup failure"
    assert cap._stream is not None and cap._handle is aec_env["handle"]
    assert cap._apm is not None and aec_env["destroyed"] == []
    with pytest.raises(AECTerminalError):
        cap.start()
    assert aec_env["fake_sd"].InputStream.call_count == 1
    FakeInputStream.close(cap._stream)


def test_corpus_join_uses_remaining_shared_deadline(aec_env, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus._corpus_sink_dir", lambda: tmp_path
    )
    entered, release = threading.Event(), threading.Event()
    write = wave.Wave_write.writeframes

    def delayed_write(wav, data):
        entered.set()
        assert release.wait(timeout=2.0)
        return write(wav, data)

    monkeypatch.setattr(wave.Wave_write, "writeframes", delayed_write)
    cap = EchoCancelledCapture(cfg=Config(AEC_CAPTURE_CORPUS=True))
    cap.start()
    dsp_entered, dsp_release = threading.Event(), threading.Event()
    process = cap._apm.process_stream

    def delayed_dsp(frame):
        dsp_entered.set()
        assert dsp_release.wait(timeout=2.0)
        process(frame)

    cap._apm.process_stream = delayed_dsp
    _get_callback(aec_env["fake_sd"])(block(), 480, None, None)
    assert dsp_entered.wait(timeout=1.0)
    corpus, queue = cap._corpus_thread, cap._corpus_worker_queue
    timer = threading.Timer(0.04, dsp_release.set)
    timer.start()
    try:
        before = time.monotonic()
        with pytest.raises(AECTerminalError) as failure:
            cap.stop(deadline=before + 0.1)
        assert time.monotonic() - before < 0.2
        assert entered.is_set()
        assert failure.value.outcome.dsp_terminated
        assert not failure.value.outcome.corpus_terminated
        assert cap._corpus_thread is corpus and cap._corpus_worker_queue is queue
        assert cap._handle is aec_env["handle"] and cap._apm is not None
        assert not failure.value.outcome.corpus_archive_closed
    finally:
        dsp_release.set()
        release.set()
        timer.cancel()
        timer.join(timeout=1.0)
        finish_retained_workers(cap)
    assert not corpus.is_alive()
    assert len(list(tmp_path.glob("*.wav"))) == 1


@pytest.mark.parametrize("missing_livekit", [False, True])
def test_unstarted_preset_is_owned_until_actual_stop(
    aec_env, monkeypatch, missing_livekit
):
    import sys

    handle = aec_env["handle"]
    cap = EchoCancelledCapture(cfg=Config(), mic_tap_handle=handle)
    if missing_livekit:
        monkeypatch.setitem(sys.modules, "livekit", None)
        cap.start()
        assert cap._preset_handle is handle
    outcome = cap.stop()
    assert outcome.ok and outcome.aggregate_released
    assert cap._preset_handle is None and aec_env["destroyed"] == [handle]
    assert cap.stop() is outcome
    assert aec_env["destroyed"] == [handle]


def test_inflight_reopen_retains_aggregate_and_cannot_start_after_stop_fence(aec_env):
    cap = EchoCancelledCapture(cfg=Config())
    cap.start()
    handle, worker, apm = cap._handle, cap._processing_thread, cap._apm
    entered, release = threading.Event(), threading.Event()
    constructed, errors = [], []

    def delayed_open(**kwargs):
        entered.set()
        assert release.wait(timeout=2.0)
        stream = FakeInputStream(**kwargs)
        constructed.append(stream)
        return stream

    aec_env["fake_sd"].InputStream.side_effect = delayed_open

    def reopen():
        try:
            cap.restart_stream()
        except Exception as exc:
            errors.append(exc)

    opener = threading.Thread(target=reopen)
    opener.start()
    assert entered.wait(timeout=1.0)
    try:
        with pytest.raises(AECTerminalError) as failure:
            cap.stop(deadline=time.monotonic() + 0.04)
        assert failure.value.outcome.callbacks_terminated
        assert not failure.value.outcome.opens_terminated
        assert cap._handle is handle and cap._processing_thread is worker
        assert cap._apm is apm and aec_env["destroyed"] == []
        with pytest.raises(AECTerminalError):
            cap.start()
        assert aec_env["fake_sd"].InputStream.call_count == 2
    finally:
        release.set()
        opener.join(timeout=1.0)
        finish_retained_workers(cap)
    assert not opener.is_alive() and len(errors) == 1
    assert "superseded" in str(errors[0])
    assert len(constructed) == 1 and not constructed[0].started
    assert cap._stream is constructed[0] and cap._handle is handle


def test_far_tee_exception_remains_observable_after_independent_safe_close(aec_env):
    holder = FarFrameSinkHolder()

    def failed(_pcm):
        raise OSError("synthetic tee failure")

    holder.target = failed
    cap = EchoCancelledCapture(cfg=Config(), far_sink_holder=holder)
    cap.start()
    _get_callback(aec_env["fake_sd"])(block(), 480, None, None)
    with pytest.raises(AECTerminalError, match="synthetic tee failure") as failure:
        cap.stop()
    assert failure.value.outcome.callbacks_terminated
    assert failure.value.outcome.dsp_terminated
    assert failure.value.outcome.stream_closed
    assert failure.value.outcome.aggregate_released


@pytest.mark.parametrize("reused", [False, True])
def test_pending_aggregate_factory_cannot_escape_source_stop(
    aec_env, monkeypatch, reused
):
    cap = EchoCancelledCapture(cfg=Config())
    if reused:
        cap.start()
        previous = cap.stop()
        assert previous.ok
        aec_env["fake_sd"].InputStream.reset_mock()
        aec_env["destroyed"].clear()
    fresh_handle = _fake_handle()
    entered, release = threading.Event(), threading.Event()
    errors = []

    def delayed_aggregate(_uid):
        entered.set()
        assert release.wait(timeout=2.0)
        return fresh_handle

    monkeypatch.setattr(
        "scarecrow.aec_capture.capture.create_mic_tap_aggregate", delayed_aggregate
    )

    def startup():
        try:
            cap.start()
        except Exception as exc:
            errors.append(exc)

    starter = threading.Thread(target=startup)
    starter.start()
    assert entered.wait(timeout=1.0)
    try:
        assert cap._terminal_outcome is None
        with pytest.raises(AECTerminalError) as failure:
            cap.stop(deadline=time.monotonic() + 0.04)
        assert failure.value.outcome.callbacks_terminated
        assert not failure.value.outcome.opens_terminated
        assert not failure.value.outcome.dsp_terminated
        assert cap._opening_thread is starter
        assert failure.value.outcome.near_residual_samples is None
        assert not failure.value.outcome.aggregate_released
        with pytest.raises(AECTerminalError):
            cap.start()
        assert aec_env["fake_sd"].InputStream.call_count == 0
        assert aec_env["destroyed"] == []
    finally:
        release.set()
        starter.join(timeout=1.0)
    assert not starter.is_alive() and len(errors) == 1
    assert isinstance(errors[0], AECTerminalError)
    assert "superseded" in errors[0].outcome.startup_error
    assert cap._handle is fresh_handle
    assert cap._stream is cap._processing_thread is cap._apm is None
    assert aec_env["destroyed"] == []


def test_optional_corpus_failure_does_not_claim_archive_success(
    aec_env, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus._corpus_sink_dir", lambda: tmp_path
    )

    def failed_write(_wav, _data):
        raise OSError("synthetic optional corpus failure")

    monkeypatch.setattr(wave.Wave_write, "writeframes", failed_write)
    cap = EchoCancelledCapture(cfg=Config(AEC_CAPTURE_CORPUS=True))
    cap.start()
    corpus = cap._corpus_thread
    _get_callback(aec_env["fake_sd"])(block(), 480, None, None)
    wait_for(lambda: not corpus.is_alive())
    outcome = cap.stop()
    assert outcome.ok and outcome.corpus_terminated
    assert outcome.errors == () and not outcome.corpus_archive_closed
    assert any(
        "synthetic optional corpus failure" in error for error in outcome.corpus_errors
    )
    assert cap.drain_buffer() is not None
    assert len(list(tmp_path.glob("*.wav.tmp"))) == 1
    assert list(tmp_path.glob("*.wav")) == []


def test_persistent_dsp_errors_are_bounded_and_preserve_failed_terminal_proof(
    aec_env, monkeypatch
):
    cap = EchoCancelledCapture(cfg=Config())
    cap.start()
    worker, stream, handle = cap._processing_thread, cap._stream, cap._handle
    calls = []

    def failed_process(_frame):
        calls.append(True)
        raise OSError(f"persistent DSP failure {len(calls)}")

    monkeypatch.setattr(cap._apm, "process_stream", failed_process)
    monkeypatch.setattr(
        "scarecrow.aec_capture.processing.log.exception", lambda *_: None
    )
    callback = _get_callback(aec_env["fake_sd"])
    try:
        for _ in range(64):
            callback(block(), 480, None, None)
            wait_for(lambda: cap._queue.unfinished_tasks == 0)
        assert len(calls) == 64 and len(cap._dsp_errors) == 16
        assert cap._dsp_errors[0] == "DSP: persistent DSP failure 1"
        assert cap._dsp_errors[-1] == "DSP: persistent DSP failure 16"
        with pytest.raises(AECTerminalError) as failure:
            cap.stop()
        outcome = failure.value.outcome
        assert outcome.errors[0] == cap._dsp_errors[0]
        assert (
            not outcome.ok and outcome.callbacks_terminated and outcome.dsp_terminated
        )
        assert outcome.stream_closed and outcome.aggregate_released
        assert stream.closed and aec_env["destroyed"] == [handle]
        with pytest.raises(AECTerminalError) as replay:
            cap.stop()
        assert replay.value.outcome is outcome
    finally:
        finish_retained_workers(cap)
        worker.join(timeout=1.0)
        assert not worker.is_alive()


@pytest.mark.parametrize(
    "expired,deadline_flag,callbacks,closed,errors",
    [
        (False, True, False, False, ()),
        (True, False, True, False, ()),
        (False, True, True, True, ()),
        (False, False, True, False, ("private source detail",)),
    ],
)
def test_owner_aec_failure_logs_only_typed_evidence_and_preserves_error(
    monkeypatch, caplog, expired, deadline_flag, callbacks, closed, errors
):
    from types import SimpleNamespace

    from scarecrow.aec_capture.components import AECTerminalOutcome
    from scarecrow.capture_executor import teardown

    outcome = AECTerminalOutcome(
        callbacks_terminated=callbacks,
        opens_terminated=True,
        dsp_terminated=True,
        corpus_terminated=True,
        stream_closed=closed,
        aggregate_released=closed,
        deadline_exceeded=deadline_flag,
        errors=errors,
    )
    failure = AECTerminalError(outcome)
    cause = RuntimeError("private chained detail")
    source = object.__new__(EchoCancelledCapture)
    retained, calls = [], []
    deadline = 99.0 if expired else 101.0

    def stop(*, deadline):
        calls.append(deadline)
        raise failure from cause

    source.stop = stop
    owner = SimpleNamespace(
        _aec_capture=source,
        _sys_capture=object(),
        _audio_recorder=object(),
        _far_sink_holder=object(),
        _retain_terminal_failure=lambda error, **options: retained.append(
            (error, options)
        ),
    )
    resources = vars(owner).copy()
    monkeypatch.setattr(teardown, "time", SimpleNamespace(monotonic=lambda: 100.0))
    with caplog.at_level("ERROR"), pytest.raises(AECTerminalError) as caught:
        teardown.TeardownMixin._teardown_sources(owner, deadline=deadline)
    assert caught.value is failure and caught.value.__cause__ is cause
    assert retained == [(failure, {"close_raw": True})]
    assert calls == [deadline] and vars(owner) == resources
    records = [r for r in caplog.records if r.msg.startswith("AEC terminal evidence")]
    assert len(records) == 1
    assert records[0].args == (
        expired,
        callbacks,
        True,
        True,
        True,
        closed,
        closed,
        deadline_flag,
        len(errors),
    )
    assert all(type(value) in (bool, int) for value in records[0].args)
    assert records[0].exc_info is None
    assert "private" not in records[0].getMessage()
    assert failure.outcome is outcome
