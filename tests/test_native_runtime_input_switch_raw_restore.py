"""Failed input switches retain the original backup microphone and pause state."""

from unittest.mock import patch

import pytest

from scarecrow.capture_preferences import CapturePreferencesStore
from tests._native_runtime_support import _MIC_AMPLITUDE, _MIC_TEXT, command
from tests.native_pipeline_harness import (
    _bounded_wait,
    inject_mic_burst,
    is_transcript,
    native_pipeline,
    wait_for_event,
)


@pytest.mark.parametrize("paused", [False, True], ids=["recording", "paused"])
async def test_failed_switch_restores_original_raw_archive(tmp_path, paused):
    async with native_pipeline(
        sys_audio=True,
        with_runtime=True,
        recordings_dir=tmp_path,
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
    ) as owner:
        raw, aec = owner.audio_recorder, owner.aec_capture
        original_stream = raw._stream
        dispatch = owner._runtime.dispatch
        device_id = owner._input_device_entries()[0]["id"]
        if paused:
            assert dispatch(command("pause", "before-switch")).ok

        with patch(
            "scarecrow.devices.start_input_device",
            side_effect=RuntimeError("synthetic replacement microphone failed"),
        ) as start:
            response = dispatch(
                command("switch_input", "failed-switch", device_id=device_id)
            )
        assert not response.ok
        start.assert_called_once()
        assert start.call_args.args[0] is not raw
        assert original_stream.closed
        assert owner.aec_capture is aec
        assert owner.audio_recorder is raw
        assert raw._stream is not None, (
            "Failed switch left the original backup microphone closed"
        )
        archive = raw._sound_file
        assert archive is not None and not archive.closed
        before = archive.frames
        if paused:
            assert raw.is_paused and not raw._stream.active
            assert aec.is_suspended
            inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
            assert await wait_for_event(owner, is_transcript(), timeout=0.1) is None
            assert archive.frames == before
            assert dispatch(command("resume", "after-switch")).ok

        assert raw._stream.active and aec._stream.active
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        assert aec.is_alive
        event = await wait_for_event(owner, is_transcript("mic"))
        assert event is not None and event["text"] == _MIC_TEXT
        _bounded_wait(lambda: archive.frames > before, "backup archive to gain frames")
