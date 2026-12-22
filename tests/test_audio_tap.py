"""Unit tests for the single mic+Process-Tap aggregate lifecycle."""

from __future__ import annotations

import contextlib
import sys
from unittest.mock import MagicMock, patch

import pytest

import scarecrow.audio_tap
from scarecrow.aec_capture import EchoCancelledCapture
from scarecrow.aec_capture.components import AECTerminalError
from scarecrow.config import Config
from tests._aec_capture_support import _fake_handle
from tests._aec_capture_support import aec_env as aec_env


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("14.1", False),
        ("14.2.1", True),
        ("15.0", True),
        ("26.4", True),
        ("", False),
    ],
)
def test_macos_version_gate(version: str, expected: bool) -> None:
    with patch("scarecrow.audio_tap.platform.mac_ver", return_value=(version, (), "")):
        assert scarecrow.audio_tap._check_macos_version() is expected


def test_create_returns_none_on_old_macos() -> None:
    with patch("scarecrow.audio_tap._check_macos_version", return_value=False):
        assert scarecrow.audio_tap.create_mic_tap_aggregate() is None


def test_create_returns_none_when_pyobjc_missing() -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "CoreAudio":
            raise ImportError("no CoreAudio")
        return real_import(name, *args, **kwargs)

    with (
        patch("scarecrow.audio_tap._check_macos_version", return_value=True),
        patch("builtins.__import__", side_effect=fake_import),
    ):
        assert scarecrow.audio_tap.create_mic_tap_aggregate() is None


def _mock_coreaudio() -> MagicMock:
    coreaudio = MagicMock()
    desc = MagicMock()
    desc.UUID.return_value = "tap-uuid"
    alloc = coreaudio.CATapDescription.alloc.return_value
    alloc.initStereoGlobalTapButExcludeProcesses_.return_value = desc
    coreaudio.AudioHardwareCreateProcessTap.return_value = (0, 123)
    coreaudio.AudioHardwareDestroyProcessTap.return_value = 0
    return coreaudio


def _aggregate_patches(coreaudio: MagicMock, *, aggregate_id=99):
    core = MagicMock()
    core.create_aggregate_device.return_value = aggregate_id
    core.destroy_aggregate_device.return_value = True
    core.get_tap_format.return_value = (48000.0, 2)
    core.get_device_sample_rate.return_value = 48000.0
    core.set_device_sample_rate.return_value = True
    core.set_device_buffer_size.return_value = True
    core.cfarray.return_value = MagicMock()
    core.cfdict.return_value = MagicMock()
    core.cfstr.side_effect = lambda value: value
    core.cfnum.side_effect = lambda value: value
    return core, {
        "coreaudio": patch.dict("sys.modules", {"CoreAudio": coreaudio}),
        "core_helpers": patch.dict("sys.modules", {"scarecrow._coreaudio": core}),
        "sounddevice": patch.dict(
            "sys.modules",
            {
                "sounddevice": MagicMock(
                    query_devices=MagicMock(return_value={"max_input_channels": 4})
                )
            },
        ),
        "version": patch("scarecrow.audio_tap._check_macos_version", return_value=True),
        "index": patch("scarecrow.audio_tap._find_sounddevice_index", return_value=7),
        "find_mic": patch("scarecrow.audio_tap._find_device_by_uid", return_value=42),
    }


@pytest.mark.parametrize("mic_rate", [24000.0, 44100.0, 48000.0])
def test_create_mic_tap_aggregate_builds_one_mono_source(mic_rate) -> None:
    coreaudio = _mock_coreaudio()
    core, contexts = _aggregate_patches(coreaudio)
    core.get_device_sample_rate.return_value = mic_rate
    handle = None
    try:
        with contextlib.ExitStack() as stack:
            for context in contexts.values():
                stack.enter_context(context)
            handle = scarecrow.audio_tap.create_mic_tap_aggregate(
                "BuiltInMicrophoneDevice"
            )

        assert handle is not None
        assert handle.tap_id == 123
        assert handle.aggregate_id == 99
        assert handle.device_index == 7
        assert handle.mic_channels == 2
        assert handle.tap_channels == 2
        assert handle.sample_rate == mic_rate
        assert core.get_device_sample_rate.call_args_list == [((42,),), ((99,),)]
        core.set_device_sample_rate.assert_called_once_with(99, mic_rate)
        core.set_device_buffer_size.assert_called_once_with(99, 1024)
        coreaudio.CATapDescription.alloc.return_value.initStereoGlobalTapButExcludeProcesses_.assert_called_once_with(
            []
        )
    finally:
        if handle is not None:
            with (
                patch.dict("sys.modules", {"CoreAudio": coreaudio}),
                patch("scarecrow._coreaudio.destroy_aggregate_device"),
            ):
                pass
        scarecrow.audio_tap._active_mic_tap_handle = None


def test_create_mic_tap_aggregate_failure_destroys_process_tap() -> None:
    coreaudio = _mock_coreaudio()
    coreaudio.AudioHardwareCreateProcessTap.return_value = (1, 0)
    _core, contexts = _aggregate_patches(coreaudio)
    with contextlib.ExitStack() as stack:
        for context in contexts.values():
            stack.enter_context(context)
        assert scarecrow.audio_tap.create_mic_tap_aggregate() is None
    coreaudio.AudioHardwareDestroyProcessTap.assert_not_called()


def test_missing_mic_rate_does_not_allocate_tap() -> None:
    coreaudio = _mock_coreaudio()
    core, contexts = _aggregate_patches(coreaudio)
    core.get_device_sample_rate.return_value = None
    with contextlib.ExitStack() as stack:
        for context in contexts.values():
            stack.enter_context(context)
        assert scarecrow.audio_tap.create_mic_tap_aggregate("mic") is None
    coreaudio.AudioHardwareCreateProcessTap.assert_not_called()


def test_bluetooth_rate_reaches_aec_stream_and_both_resamplers(aec_env, monkeypatch):
    from scarecrow.aec_capture import APM_SAMPLE_RATE

    handle = _fake_handle(sample_rate=24000.0)
    monkeypatch.setattr(
        "scarecrow.aec_capture.capture.create_mic_tap_aggregate", lambda _uid: handle
    )
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    try:
        cap.start()
        assert cap.is_alive
        assert aec_env["fake_sd"].InputStream.call_args.kwargs["samplerate"] == 24000
        assert cap._near_resampler._ratio == pytest.approx(24000 / APM_SAMPLE_RATE)
        assert cap._far_resampler._ratio == pytest.approx(24000 / APM_SAMPLE_RATE)
    finally:
        cap.stop()


def test_destroy_mic_tap_aggregate_destroys_aggregate_then_tap() -> None:
    handle = scarecrow.audio_tap.MicTapHandle(
        tap_id=42,
        tap_uuid="tap",
        aggregate_id=99,
        aggregate_uid="agg",
        aggregate_name="Scarecrow MicTap",
        device_index=6,
        mic_uid="mic",
        mic_channels=2,
        tap_channels=2,
        sample_rate=48000,
    )
    coreaudio = MagicMock()
    coreaudio.AudioHardwareDestroyProcessTap.return_value = 0
    destroy = MagicMock(return_value=True)
    order = []
    held = handle.held_stream = MagicMock()
    held.close.side_effect = lambda: order.append("held stream")
    destroy.side_effect = lambda _id: order.append("aggregate") or True
    coreaudio.AudioHardwareDestroyProcessTap.side_effect = lambda _id: (
        order.append("tap") or 0
    )
    with (
        patch.dict("sys.modules", {"CoreAudio": coreaudio}),
        patch("scarecrow._coreaudio.destroy_aggregate_device", destroy),
        patch("scarecrow.audio_tap._active_mic_tap_handle", handle),
    ):
        assert scarecrow.audio_tap.destroy_mic_tap_aggregate(handle) is None
        assert scarecrow.audio_tap._active_mic_tap_handle is None
    assert order == ["held stream", "aggregate", "tap"]
    assert handle.held_stream is None
    destroy.assert_called_once_with(99)
    coreaudio.AudioHardwareDestroyProcessTap.assert_called_once_with(42)


def test_create_mic_tap_aggregate_uses_unique_names() -> None:
    coreaudio = _mock_coreaudio()
    core, contexts = _aggregate_patches(coreaudio)
    names: list[str] = []

    def capture_name(_desc) -> int:
        return 7

    def capture_set(_desc, key, value) -> None:
        if key == "name":
            names.append(value)

    contexts["aggregate"] = patch(
        "scarecrow._coreaudio.create_aggregate_device",
        side_effect=capture_name,
    )
    core.cfdict_set.side_effect = capture_set
    try:
        with contextlib.ExitStack() as stack:
            for context in contexts.values():
                stack.enter_context(context)
            assert scarecrow.audio_tap.create_mic_tap_aggregate() is not None
            assert scarecrow.audio_tap.create_mic_tap_aggregate() is not None
        assert len(names) == 2
        assert names[0] != names[1]
    finally:
        scarecrow.audio_tap._active_mic_tap_handle = None


@pytest.mark.parametrize(
    ("failure", "expected_order", "diagnostic"),
    [
        (None, ["aggregate", "tap"], None),
        ("missing", [], "Cannot import CoreAudio"),
        ("aggregate_false", ["aggregate"], "dependent process tap"),
        ("tap_status", ["aggregate", "tap"], "OSStatus=-50"),
        ("aggregate_exception", ["aggregate"], "synthetic aggregate exception"),
        ("tap_exception", ["aggregate", "tap"], "synthetic tap exception"),
    ],
)
def test_actual_source_stop_observes_real_destroy_facade_hal_results(
    aec_env, monkeypatch, failure, expected_order, diagnostic
):
    """HAL responses determine actual source ownership and replay evidence."""
    order = []
    core, coreaudio = MagicMock(), MagicMock()

    def destroy_aggregate(_id):
        order.append("aggregate")
        if failure == "aggregate_exception":
            raise OSError("synthetic aggregate exception")
        return failure != "aggregate_false"

    def destroy_tap(_id):
        order.append("tap")
        if failure == "tap_exception":
            raise OSError("synthetic tap exception")
        return -50 if failure == "tap_status" else 0

    core.destroy_aggregate_device.side_effect = destroy_aggregate
    coreaudio.AudioHardwareDestroyProcessTap.side_effect = destroy_tap
    monkeypatch.setitem(sys.modules, "scarecrow._coreaudio", core)
    monkeypatch.setitem(
        sys.modules, "CoreAudio", None if failure == "missing" else coreaudio
    )
    # Restore the production facade at its imported source seam; only HAL is fake.
    monkeypatch.setattr(
        "scarecrow.aec_capture.capture.destroy_mic_tap_aggregate",
        scarecrow.audio_tap.destroy_mic_tap_aggregate,
    )
    cap = EchoCancelledCapture(cfg=Config())
    cap.start()
    handle, stream, apm = cap._handle, cap._stream, cap._apm
    monkeypatch.setattr(scarecrow.audio_tap, "_active_mic_tap_handle", handle)
    if failure is None:
        outcome = cap.stop()
        assert outcome.ok and outcome.aggregate_released and stream.closed
        assert cap._handle is None and cap._apm is None
        assert scarecrow.audio_tap._active_mic_tap_handle is None
    else:
        with pytest.raises(AECTerminalError, match=diagnostic) as first:
            cap.stop()
        outcome = first.value.outcome
        assert not outcome.ok and not outcome.aggregate_released
        assert outcome.stream_closed and stream.closed and cap._stream is None
        assert outcome.dsp_terminated and cap._processing_thread is None
        assert cap._handle is handle and cap._apm is apm
        assert scarecrow.audio_tap._active_mic_tap_handle is handle
        with pytest.raises(AECTerminalError) as repeated:
            cap.stop()
        assert repeated.value.outcome is outcome
    assert order == expected_order
    if order:
        core.destroy_aggregate_device.assert_called_once_with(handle.aggregate_id)
    else:
        core.destroy_aggregate_device.assert_not_called()
    if "tap" in order:
        coreaudio.AudioHardwareDestroyProcessTap.assert_called_once_with(handle.tap_id)
    else:
        coreaudio.AudioHardwareDestroyProcessTap.assert_not_called()


@pytest.mark.parametrize("stage", ["aggregate", "tap"])
def test_destroy_facade_preserves_original_hal_exception(monkeypatch, stage):
    handle = _fake_handle()
    error = OSError("synthetic HAL exception")
    core, coreaudio = MagicMock(), MagicMock()
    core.destroy_aggregate_device.return_value = True
    coreaudio.AudioHardwareDestroyProcessTap.return_value = 0
    effect = (
        core.destroy_aggregate_device
        if stage == "aggregate"
        else coreaudio.AudioHardwareDestroyProcessTap
    )
    effect.side_effect = error
    monkeypatch.setitem(sys.modules, "scarecrow._coreaudio", core)
    monkeypatch.setitem(sys.modules, "CoreAudio", coreaudio)
    monkeypatch.setattr(scarecrow.audio_tap, "_active_mic_tap_handle", handle)
    with pytest.raises(OSError) as caught:
        scarecrow.audio_tap.destroy_mic_tap_aggregate(handle)
    assert caught.value is error
    assert scarecrow.audio_tap._active_mic_tap_handle is handle
    if stage == "aggregate":
        coreaudio.AudioHardwareDestroyProcessTap.assert_not_called()


@pytest.mark.parametrize(
    "setup",
    [
        "format",
        "aggregate",
        "mapping",
        "layout",
        "exception",
        "rate",
        "buffer",
        "rate_unreadable",
        "rate_mismatch",
    ],
)
@pytest.mark.parametrize(
    "cleanup",
    [
        "success",
        "aggregate_false",
        "aggregate_exception",
        "tap_status",
        "tap_exception",
    ],
)
def test_partial_factory_retains_exact_hal_identity_and_cleanup_proof(setup, cleanup):
    from scarecrow.audio_tap_allocation import PartialTapAllocationError

    coreaudio = _mock_coreaudio()
    core, contexts = _aggregate_patches(coreaudio)
    order = []
    primary = OSError("synthetic postallocation setup exception")
    secondary = OSError("synthetic cleanup exception")
    has_aggregate = setup not in {"format", "aggregate"}
    if setup == "format":
        core.get_tap_format.return_value = None
    elif setup == "aggregate":
        core.create_aggregate_device.return_value = None
    elif setup == "mapping":
        contexts["index"] = patch(
            "scarecrow.audio_tap._find_sounddevice_index", return_value=None
        )
    elif setup == "layout":
        contexts["sounddevice"] = patch.dict(
            "sys.modules",
            {
                "sounddevice": MagicMock(
                    query_devices=MagicMock(return_value={"max_input_channels": 2})
                )
            },
        )
    elif setup == "exception":
        core.set_device_sample_rate.side_effect = primary
    elif setup == "rate":
        core.set_device_sample_rate.return_value = False
    elif setup == "rate_unreadable":
        core.get_device_sample_rate.side_effect = [24000.0, None]
    elif setup == "rate_mismatch":
        core.get_device_sample_rate.side_effect = [24000.0, 48000.0]
    else:
        core.set_device_buffer_size.return_value = False

    def close_aggregate(object_id):
        order.append(("aggregate", object_id))
        if cleanup == "aggregate_exception":
            raise secondary
        return cleanup != "aggregate_false"

    def close_tap(object_id):
        order.append(("tap", object_id))
        if cleanup == "tap_exception":
            raise secondary
        return -50 if cleanup == "tap_status" else 0

    core.destroy_aggregate_device.side_effect = close_aggregate
    coreaudio.AudioHardwareDestroyProcessTap.side_effect = close_tap
    old_handle = _fake_handle()
    contexts["active"] = patch("scarecrow.audio_tap._active_mic_tap_handle", old_handle)
    unknown = cleanup in {"tap_status", "tap_exception"} or (
        has_aggregate and cleanup in {"aggregate_false", "aggregate_exception"}
    )
    with contextlib.ExitStack() as stack:
        for context in contexts.values():
            stack.enter_context(context)
        if unknown:
            with pytest.raises(PartialTapAllocationError) as caught:
                scarecrow.audio_tap.create_mic_tap_aggregate()
            error = caught.value
            allocation = error.allocation
            assert allocation.tap_id == 123 and allocation.tap_uuid == "tap-uuid"
            assert allocation.mic_uid == "BuiltInMicrophoneDevice"
            assert allocation.aggregate_id == (99 if has_aggregate else None)
            assert allocation.aggregate_released is (
                not has_aggregate or cleanup in {"tap_status", "tap_exception"}
            )
            assert not allocation.tap_released
            assert error.__cause__ is error.setup_error
            if setup == "exception":
                assert error.setup_error is primary
            if cleanup.endswith("exception"):
                assert error.cleanup_error is secondary
        else:
            assert scarecrow.audio_tap.create_mic_tap_aggregate() is None
        assert scarecrow.audio_tap._active_mic_tap_handle is old_handle
    expected = [("aggregate", 99)] if has_aggregate else []
    if not has_aggregate or cleanup not in {"aggregate_false", "aggregate_exception"}:
        expected.append(("tap", 123))
    assert order == expected
