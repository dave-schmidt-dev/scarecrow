"""Unit tests for the single mic+Process-Tap aggregate lifecycle."""

from __future__ import annotations

import contextlib
from unittest.mock import MagicMock, patch

import pytest

import scarecrow.audio_tap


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
    return coreaudio


def _aggregate_patches(coreaudio: MagicMock, *, aggregate_id=99):
    core = MagicMock()
    core.create_aggregate_device.return_value = aggregate_id
    core.get_tap_format.return_value = (48000.0, 2)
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


def test_create_mic_tap_aggregate_builds_one_mono_source() -> None:
    coreaudio = _mock_coreaudio()
    core, contexts = _aggregate_patches(coreaudio)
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
        assert handle.sample_rate == 48000.0
        core.set_device_sample_rate.assert_called_once_with(99, 48000.0)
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
    destroy = MagicMock()
    with (
        patch.dict("sys.modules", {"CoreAudio": coreaudio}),
        patch("scarecrow._coreaudio.destroy_aggregate_device", destroy),
    ):
        scarecrow.audio_tap.destroy_mic_tap_aggregate(handle)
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
