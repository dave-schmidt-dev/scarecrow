"""Actual native startup faults, observed inventory and recorder warnings."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow.native_runtime import CommandName, RuntimeCommand, RuntimeState
from tests.native_pipeline_harness import SyntheticInputStream, native_pipeline


def _start(owner):
    return owner._runtime.dispatch(
        RuntimeCommand(CommandName.START, "start", {"name": "synthetic"})
    )


def _errors(owner):
    return [
        event for event in owner._runtime.drain_events() if event.name.value == "error"
    ]


async def test_start_recording_handles_session_creation_failure() -> None:
    async with native_pipeline(with_runtime=True, start=False) as owner:
        mkdir = Path.mkdir

        def disk_full(path, *args, **kwargs):
            if path.name == "synthetic":
                raise OSError("disk full")
            return mkdir(path, *args, **kwargs)

        with patch.object(Path, "mkdir", new=disk_full):
            response = _start(owner)
        assert not response.ok and "disk full" in response.error
        assert owner._runtime.state is RuntimeState.ERROR
        assert not owner._recording and owner.session is None
        assert owner.audio_recorder is None
        assert _errors(owner)


async def test_start_recording_releases_active_marker_when_recorder_start_fails(
    tmp_path: Path,
) -> None:
    async with native_pipeline(
        with_runtime=True, start=False, recordings_dir=tmp_path
    ) as owner:
        with patch.object(
            SyntheticInputStream, "start", side_effect=RuntimeError("device busy")
        ):
            response = _start(owner)
        assert not response.ok and "device busy" in response.error
        assert owner.session is None and not owner._recording
        assert not (tmp_path / "synthetic" / ".active").exists()
        assert owner.audio_recorder is None


async def test_preflight_check_shows_error_when_no_input_devices() -> None:
    """No native HAL preflight: actual empty inventory and failed raw open."""
    async with native_pipeline(with_runtime=True, start=False) as owner:
        with patch(
            "sounddevice.query_devices",
            return_value=[{"max_input_channels": 0, "name": "dummy output only"}],
        ):
            assert owner.input_devices()["devices"] == []
        with patch("sounddevice.InputStream", side_effect=OSError("No audio input")):
            response = _start(owner)
        assert not response.ok and "No audio input" in response.error
        assert owner._runtime.state is RuntimeState.ERROR
        assert owner.session is None and owner.audio_recorder is None
        assert any(
            "No audio input" in event.payload.get("message", "")
            for event in _errors(owner)
        )


async def test_preflight_check_shows_error_when_device_query_fails() -> None:
    async with native_pipeline(with_runtime=True, start=False) as owner:
        with patch(
            "sounddevice.query_devices", side_effect=OSError("no audio subsystem")
        ):
            with pytest.raises(RuntimeError, match="inventory is unavailable") as query:
                owner.input_devices()
            assert isinstance(query.value.__cause__, OSError)
        with patch(
            "sounddevice.InputStream", side_effect=OSError("no audio subsystem")
        ):
            response = _start(owner)
        assert not response.ok and "no audio subsystem" in response.error
        assert owner._runtime.state is RuntimeState.ERROR
        assert owner.session is None and owner.audio_recorder is None
        assert _errors(owner)


async def test_preflight_check_warns_for_bluetooth_input() -> None:
    """Observed input-name advisory replaces TUI's platform preflight toast."""
    async with native_pipeline(with_runtime=True) as owner:
        with patch(
            "sounddevice.query_devices",
            return_value=[{"max_input_channels": 1, "name": "AirPods"}],
        ):
            response = owner._runtime.dispatch(
                RuntimeCommand(
                    CommandName.SWITCH_INPUT, "select-airpods", {"device_id": 0}
                )
            )
            assert response.ok
            response = owner._runtime.dispatch(
                RuntimeCommand(CommandName.INPUT_DEVICES, "inventory", {})
            )
        assert response.ok and owner._runtime.state is RuntimeState.RECORDING
        warnings = [
            event.payload.get("message", "")
            for event in owner._runtime.drain_events()
            if event.name.value == "warning"
        ]
        assert any("Bluetooth input: AirPods" in message for message in warnings)
        assert any("Possible" in message for message in warnings)


async def test_check_recorder_overflows_surface_as_counted_warning() -> None:
    """Overflows are counted and reported with a total, not warned once (B10)."""
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        pcm = np.zeros((4800, 1), np.int16)
        recorder._stream.callback(pcm, len(pcm), None, "input overflow")
        assert recorder.drop_counts == {"input_overflow": 1}
        owner.poll()
        warnings = [
            event.payload.get("message", "")
            for event in owner._runtime.drain_events()
            if event.name.value == "warning"
        ]
        assert any(
            message.startswith("Microphone audio dropped 1 time (input overflow 1)")
            for message in warnings
        )
        owner.poll()
        assert not any(
            "Microphone audio dropped" in event.payload.get("message", "")
            for event in owner._runtime.drain_events()
        )
