"""
start()/stop()/detach() lifecycle, preset mic_tap_handle pre-build path, and
start()-failure graceful-degrade paths.
"""

from __future__ import annotations

import sys
import threading
import time

import pytest

from scarecrow.aec_capture import (
    APM_SAMPLE_RATE,
    EchoCancelledCapture,
)
from scarecrow.aec_capture.components import AECTerminalError
from scarecrow.audio_tap import MicTapHandle
from scarecrow.config import Config
from tests._aec_capture_support import (
    MIC_CHANNELS,
    TAP_CHANNELS,
    FakeInputStream,
    _fake_handle,
)
from tests._aec_capture_support import aec_env as aec_env

# ---------------------------------------------------------------------------
# start() / stop() lifecycle
# ---------------------------------------------------------------------------


def test_start_builds_apm_and_opens_stream(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()

    assert cap.is_alive
    assert len(aec_env["apm_holder"]) == 1
    aec_env["fake_sd"].InputStream.assert_called_once()
    cap.stop()


def test_start_uses_mic_tap_handle_sample_rate(aec_env) -> None:
    """The stream follows the rate carried by the startup aggregate handle."""
    handle = _fake_handle(sample_rate=48000.0)
    aec_env["handle"] = handle
    aec_env["created"].clear()
    aec_env["fake_sd"].InputStream.reset_mock()
    aec_env["fake_sd"].InputStream.side_effect = lambda **kwargs: FakeInputStream(
        **kwargs
    )
    monkeypatch_handle = handle

    def _create(_mic_uid: str) -> MicTapHandle:
        return monkeypatch_handle

    # Replace the fixture's factory result with the startup handle shape.
    import scarecrow.aec_capture as aec_module

    original = aec_module.create_mic_tap_aggregate
    aec_module.create_mic_tap_aggregate = _create
    try:
        cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
        cap.start()
        _, kwargs = aec_env["fake_sd"].InputStream.call_args
        assert kwargs["samplerate"] == 48000.0
        assert cap._near_resampler._ratio == pytest.approx(48000 / APM_SAMPLE_RATE)
        cap.stop()
    finally:
        aec_module.create_mic_tap_aggregate = original


def test_stop_destroys_aggregate(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    cap.stop()

    assert aec_env["destroyed"] == [aec_env["handle"]]
    assert cap.is_alive is False


def test_start_is_idempotent(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    cap.start()

    assert aec_env["fake_sd"].InputStream.call_count == 1
    cap.stop()


def test_stop_without_start_is_safe() -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.stop()  # must not raise


# ---------------------------------------------------------------------------
# Preset mic_tap_handle — startup pre-build path (2026-07-22 sys-audio-silence
# fix). ScarecrowApp/__main__ builds the mic+tap aggregate BEFORE any
# sounddevice stream opens and hands it in here, so start() must use it
# as-is rather than calling create_mic_tap_aggregate() itself — that call's
# own PortAudio re-init can silently kill other already-open streams
# (raw mic, system tap) once a session is underway.
# ---------------------------------------------------------------------------


def _preset_handle() -> MicTapHandle:
    return MicTapHandle(
        tap_id=10,
        tap_uuid="preset-tap-uuid",
        aggregate_id=20,
        aggregate_uid="com.scarecrow.mictap-preset",
        aggregate_name="Scarecrow MicTap preset",
        device_index=7,
        mic_uid="BuiltInMicrophoneDevice",
        mic_channels=MIC_CHANNELS,
        tap_channels=TAP_CHANNELS,
    )


def test_start_with_preset_handle_skips_create_mic_tap_aggregate(aec_env) -> None:
    preset = _preset_handle()
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=preset)

    cap.start()

    assert aec_env["created"] == [], "create_mic_tap_aggregate must not be called"
    assert cap.is_alive
    _, kwargs = aec_env["fake_sd"].InputStream.call_args
    assert kwargs["device"] == preset.device_index
    cap.stop()


def test_start_with_preset_handle_consumes_it_once(aec_env) -> None:
    """The preset handle is one-shot: start() clears it after use so nothing
    downstream can accidentally reuse an already-consumed handle."""
    preset = _preset_handle()
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=preset)

    cap.start()

    assert cap._preset_handle is None
    cap.stop()


def test_stop_destroys_preset_handle(aec_env) -> None:
    preset = _preset_handle()
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=preset)
    cap.start()

    cap.stop()

    assert aec_env["destroyed"] == [preset]


def test_detach_transfers_live_handle_without_destroying_aggregate(aec_env) -> None:
    """Tier-2 recovery closes AEC processing but transfers its aggregate."""
    preset = _preset_handle()
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=preset)

    cap.start()
    transferred = cap.detach_mic_tap_handle()

    assert transferred is preset
    assert cap._handle is None
    assert cap._stream is None
    cap.stop()
    assert aec_env["destroyed"] == []


def test_detach_keeps_handle_owned_when_stream_close_fails(aec_env) -> None:
    """A failed handoff cannot leave two owners on one live aggregate."""
    preset = _preset_handle()
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=preset)
    cap.start()
    stream = cap._stream
    assert stream is not None

    def _fail_stop() -> None:
        raise RuntimeError("stream stop failed")

    stream.stop = _fail_stop

    with pytest.raises(RuntimeError, match="stream stop failed"):
        cap.detach_mic_tap_handle()

    assert cap._handle is preset
    assert cap._stream is stream
    assert aec_env["destroyed"] == []
    with pytest.raises(RuntimeError, match="stream stop failed"):
        cap.stop()


def test_no_preset_handle_falls_back_to_create_mic_tap_aggregate(aec_env) -> None:
    """No preset given (direct/test construction) — start() builds its own
    aggregate."""
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))

    cap.start()

    assert aec_env["created"] == [cap._mic_uid]
    cap.stop()


# ---------------------------------------------------------------------------
# INV-4: graceful degrade
# ---------------------------------------------------------------------------


def test_livekit_import_error_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "livekit", None)  # forces ImportError
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))

    cap.start()  # must not raise

    assert cap.is_alive is False
    assert cap.drain_buffer() is None
    assert cap.drain_to_silence() is None
    cap.stop()  # must not raise either


def test_aggregate_none_degrades_gracefully(
    aec_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "scarecrow.aec_capture.capture.create_mic_tap_aggregate", lambda mic_uid: None
    )
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))

    cap.start()

    assert cap.is_alive is False
    assert cap.drain_buffer() is None
    assert cap.drain_to_silence() is None
    assert aec_env["fake_sd"].InputStream.call_count == 0
    cap.stop()


def test_stream_start_failure_falls_back(aec_env) -> None:
    """A stream-open failure must tear down the aggregate + processing
    thread and leave the capture dead, without raising."""

    class ExplodingStream(FakeInputStream):
        def start(self) -> None:
            raise RuntimeError("device gone")

    aec_env["fake_sd"].InputStream.side_effect = lambda **kwargs: ExplodingStream(
        **kwargs
    )
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))

    cap.start()  # must not raise

    assert cap.is_alive is False
    assert cap.drain_buffer() is None
    assert aec_env["destroyed"] == [aec_env["handle"]]


@pytest.mark.parametrize("first", ["stop", "detach_mic_tap_handle"])
@pytest.mark.parametrize("second", ["stop", "detach_mic_tap_handle"])
def test_concurrent_terminal_calls_have_one_owned_hardware_effect(
    aec_env, first, second
):
    cap = EchoCancelledCapture(cfg=Config())
    cap.start()
    stream, handle = cap._stream, cap._handle
    entered, release = threading.Event(), threading.Event()
    # A transfer only stops the stream; its next owner closes it.
    effect = "close" if first == "stop" else "stop"
    close = getattr(stream, effect)
    closes, results, errors = [], [], []

    def delayed_close():
        closes.append(threading.current_thread())
        entered.set()
        assert release.wait(timeout=2.0)
        close()

    setattr(stream, effect, delayed_close)

    def terminate():
        try:
            results.append(getattr(cap, first)(deadline=time.monotonic() + 1.0))
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=terminate)
    worker.start()
    assert entered.wait(timeout=1.0)
    try:
        before = time.monotonic()
        with pytest.raises(AECTerminalError, match="remains in flight") as failure:
            getattr(cap, second)(deadline=before + 0.03)
        assert time.monotonic() - before < 0.2
        assert failure.value.outcome.deadline_exceeded
        assert not failure.value.outcome.stream_closed
        assert cap._terminal_thread is worker and closes == [worker]
        assert cap._stream is stream and cap._handle is handle
        assert aec_env["destroyed"] == []
    finally:
        release.set()
        worker.join(timeout=1.0)
    assert not worker.is_alive() and not errors and len(results) == 1
    assert closes == [worker]
    if first == "stop":
        assert stream.closed
        assert results[0].ok and aec_env["destroyed"] == [handle]
    else:
        assert results[0] is handle and aec_env["destroyed"] == []
        assert handle.held_stream is stream and not stream.closed
    assert cap.stop().ok and closes == [worker]


def test_start_failure_cleanup_racing_stop_cannot_close_twice(aec_env):
    entered, release = threading.Event(), threading.Event()
    streams, closes, outcomes, errors = [], [], [], []

    class FailedStream(FakeInputStream):
        def start(self):
            entered.set()
            assert release.wait(timeout=2.0)
            raise OSError("synthetic concurrent startup failure")

        def close(self):
            closes.append(threading.current_thread())
            super().close()

    def factory(**kwargs):
        stream = FailedStream(**kwargs)
        streams.append(stream)
        return stream

    aec_env["fake_sd"].InputStream.side_effect = factory
    cap = EchoCancelledCapture(cfg=Config())

    def start():
        try:
            cap.start()
        except Exception as exc:
            errors.append(exc)

    def stop():
        try:
            outcomes.append(cap.stop(deadline=time.monotonic() + 1.0))
        except Exception as exc:
            errors.append(exc)

    starter = threading.Thread(target=start)
    stopper = threading.Thread(target=stop)
    starter.start()
    assert entered.wait(timeout=1.0)
    stopper.start()
    try:
        deadline = time.monotonic() + 1.0
        while cap._terminal_thread is not stopper:
            assert time.monotonic() < deadline
            time.sleep(0.002)
        assert cap._opening_thread is starter
        assert not streams[0].closed and aec_env["destroyed"] == []
    finally:
        release.set()
        starter.join(timeout=1.0)
        stopper.join(timeout=1.0)
    assert not starter.is_alive() and not stopper.is_alive() and not errors
    assert len(outcomes) == 1 and outcomes[0].ok
    assert closes == [stopper] and aec_env["destroyed"] == [aec_env["handle"]]
    assert cap.stop() is outcomes[0]


def test_failed_restart_close_cannot_readmit_or_clear_terminal_failure(aec_env):
    cap = EchoCancelledCapture(cfg=Config())
    cap.start()
    stream, handle, apm, worker = (
        cap._stream,
        cap._handle,
        cap._apm,
        cap._processing_thread,
    )
    close = stream.close
    closes = []

    def failed_close():
        closes.append(True)
        raise OSError("synthetic restart close failure")

    stream.close = failed_close
    try:
        with pytest.raises(AECTerminalError, match="restart close failure") as failure:
            cap.restart_stream()
        with pytest.raises(AECTerminalError) as replay:
            cap.restart_stream()
        assert replay.value.outcome is failure.value.outcome
        assert cap._terminal_outcome is failure.value.outcome
        assert closes == [True] and aec_env["fake_sd"].InputStream.call_count == 2
        assert cap._stream is stream and cap._handle is handle and cap._apm is apm
        assert cap._processing_thread is worker and worker.is_alive()
        assert not cap._callback_admission and aec_env["destroyed"] == []
    finally:
        cap._processing_stop.set()
        worker.join(timeout=1.0)
        assert not worker.is_alive()
        stream.close = close
        close()


@pytest.mark.parametrize("stage", ["tap", "aggregate"])
@pytest.mark.parametrize("concurrent", [False, True])
def test_actual_partial_factory_failure_is_retained_before_open_fence_drops(
    aec_env, monkeypatch, concurrent, stage
):
    import contextlib

    import scarecrow.audio_tap
    from tests.test_audio_tap import _aggregate_patches, _mock_coreaudio

    coreaudio = _mock_coreaudio()
    core, contexts = _aggregate_patches(coreaudio)
    entered, release = threading.Event(), threading.Event()
    errors = []

    def failed_setup(*_args):
        entered.set()
        if concurrent:
            assert release.wait(timeout=2.0)
        if stage == "aggregate":
            raise OSError("synthetic partial setup failure")
        return None

    if stage == "tap":
        core.get_tap_format.side_effect = failed_setup
    else:
        core.set_device_sample_rate.side_effect = failed_setup
        core.destroy_aggregate_device.return_value = False
    coreaudio.AudioHardwareDestroyProcessTap.return_value = -50
    monkeypatch.setattr(
        "scarecrow.aec_capture.capture.create_mic_tap_aggregate",
        scarecrow.audio_tap.create_mic_tap_aggregate,
    )
    cap = EchoCancelledCapture(cfg=Config())

    def invoke(action):
        try:
            action()
        except Exception as exc:
            errors.append(exc)

    with contextlib.ExitStack() as stack:
        for context in contexts.values():
            stack.enter_context(context)
        if concurrent:
            starter = threading.Thread(target=invoke, args=(cap.start,))
            stopper = threading.Thread(target=invoke, args=(cap.stop,))
            starter.start()
            assert entered.wait(timeout=1.0)
            stopper.start()
            try:
                deadline = time.monotonic() + 1.0
                while cap._terminal_thread is not stopper:
                    assert time.monotonic() < deadline
                    time.sleep(0.002)
                assert cap._opens_inflight == 1
                assert cap._partial_allocation_error is None
            finally:
                release.set()
                starter.join(timeout=1.0)
                stopper.join(timeout=1.0)
            assert not starter.is_alive() and not stopper.is_alive()
            assert len(errors) == 2
        else:
            invoke(cap.start)
            assert len(errors) == 1
        assert all(isinstance(error, AECTerminalError) for error in errors)
        outcome = cap._terminal_outcome
        assert all(error.outcome is outcome for error in errors)
        assert not outcome.ok and not outcome.aggregate_released
        assert outcome.opens_terminated and outcome.stream_closed
        partial = cap._partial_allocation_error
        assert outcome.startup_error == str(partial.setup_error)
        assert partial.allocation.tap_id == 123
        assert partial.allocation.aggregate_id == (99 if stage == "aggregate" else None)
        assert partial.allocation.aggregate_released is (stage == "tap")
        assert not partial.allocation.tap_released
        assert ("OSStatus=-50" if stage == "tap" else "dependent tap") in str(
            partial.cleanup_error
        )
        assert cap._handle is None and cap._opens_inflight == 0
        for name in ("stop", "start", "restart_stream", "detach_mic_tap_handle"):
            with pytest.raises(AECTerminalError) as repeated:
                getattr(cap, name)()
            assert repeated.value.outcome is outcome
            assert cap._partial_allocation_error is partial
        if stage == "tap":
            core.destroy_aggregate_device.assert_not_called()
            coreaudio.AudioHardwareDestroyProcessTap.assert_called_once_with(123)
        else:
            core.destroy_aggregate_device.assert_called_once_with(99)
            coreaudio.AudioHardwareDestroyProcessTap.assert_not_called()
        coreaudio.AudioHardwareCreateProcessTap.assert_called_once()
        assert aec_env["destroyed"] == []


def test_persistent_callback_errors_are_bounded_and_preserve_first_failure(
    aec_env, monkeypatch
):
    import numpy as np

    from scarecrow.aec_capture import FarFrameSinkHolder

    holder = FarFrameSinkHolder()
    calls = []

    def failed_sink(_pcm):
        calls.append(True)
        raise OSError(f"persistent far tee failure {len(calls)}")

    holder.target = failed_sink
    monkeypatch.setattr(
        "scarecrow.aec_capture.processing.log.exception", lambda *_: None
    )
    cap = EchoCancelledCapture(cfg=Config(), far_sink_holder=holder)
    cap.start()
    worker, stream, handle = cap._processing_thread, cap._stream, cap._handle
    callback = aec_env["fake_sd"].InputStream.call_args.kwargs["callback"]
    try:
        for _ in range(64):
            callback(np.full((480, 3), 0.1, dtype=np.float32), 480, None, None)
        assert len(calls) == 64 and len(cap._callback_errors) == 16
        assert cap._callback_errors[0] == "far tee: persistent far tee failure 1"
        assert cap._callback_errors[-1] == "far tee: persistent far tee failure 16"
        with pytest.raises(AECTerminalError) as failure:
            cap.stop()
        outcome = failure.value.outcome
        assert outcome.errors[0] == cap._callback_errors[0]
        assert (
            not outcome.ok and outcome.callbacks_terminated and outcome.dsp_terminated
        )
        assert outcome.stream_closed and outcome.aggregate_released
        assert stream.closed and aec_env["destroyed"] == [handle]
        with pytest.raises(AECTerminalError) as replay:
            cap.stop()
        assert replay.value.outcome is outcome
    finally:
        cap._processing_stop.set()
        worker.join(timeout=1.0)
        assert not worker.is_alive()
        if cap._stream is not None:
            cap._stream.stop()
            cap._stream.close()
