"""
start()/stop()/detach() lifecycle, preset mic_tap_handle pre-build path, and
start()-failure graceful-degrade paths.
"""

from __future__ import annotations

import sys

import pytest

from scarecrow.aec_capture import (
    APM_SAMPLE_RATE,
    EchoCancelledCapture,
)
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
