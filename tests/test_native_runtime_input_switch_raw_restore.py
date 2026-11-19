"""Failed input switches retain the original backup microphone and pause state."""

from unittest.mock import patch

import pytest
import soundfile as sf

from scarecrow import devices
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
        input_names=("Synthetic PCM", "Synthetic replacement"),
        with_runtime=True,
        recordings_dir=tmp_path,
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
    ) as owner:
        dispatch = owner._runtime.dispatch
        original, target = owner._input_device_entries()
        assert dispatch(
            command("switch_input", "select-original", device_id=original["id"])
        ).ok
        raw, aec = owner.audio_recorder, owner.aec_capture
        opened_device = raw._stream.device
        original_id = owner._mic_device_id
        assert opened_device == original_id == original["id"] != target["id"]

        # Seed the old WAV without creating a transcript event.
        inject_mic_burst(owner, amplitude=0, loud_chunks=0, silent_chunks=1)
        frames = raw._sample_rate // 10
        _bounded_wait(lambda: raw._sound_file.frames == frames, "pre-switch WAV write")
        old_path = raw._output_path
        if paused:
            assert dispatch(command("pause", "before-switch")).ok

        real_start = devices.start_input_device
        attempted = []

        def fail_first_start(recorder, **kwargs):
            attempted.append(kwargs["device_id"])
            if len(attempted) == 1:
                raise RuntimeError("synthetic replacement microphone failed")
            return real_start(recorder, **kwargs)

        with patch.object(devices, "start_input_device", side_effect=fail_first_start):
            response = dispatch(
                command("switch_input", "failed-switch", device_id=target["id"])
            )
        assert not response.ok
        assert attempted and attempted[0] == target["id"]
        current = owner.audio_recorder
        assert current._stream is not None and not current._stream.closed, (
            "Failed switch left the backup microphone stream closed"
        )
        assert current._stream.device == opened_device
        assert owner._mic_device_id == original_id
        assert sf.info(old_path).frames == frames
        assert owner.aec_capture is aec
        archive = current._sound_file
        assert archive is not None and not archive.closed
        before = archive.frames
        if paused:
            assert current.is_paused and not current._stream.active
            assert aec.is_suspended
            archive.flush()
            pcm_start = current._output_path.stat().st_size
            loud_chunks, silent_chunks = 5, 13
            paused_frames = (loud_chunks + silent_chunks) * (current._sample_rate // 10)
            inject_mic_burst(
                owner,
                amplitude=_MIC_AMPLITUDE,
                loud_chunks=loud_chunks,
                silent_chunks=silent_chunks,
            )
            assert await wait_for_event(owner, is_transcript(), timeout=0.1) is None
            _bounded_wait(
                lambda: archive.frames == before + paused_frames, "paused WAV writes"
            )
            archive.flush()
            # Read appended PCM directly while the WAV header is still open.
            assert archive.subtype == "PCM_16"
            with current._output_path.open("rb") as wav:
                wav.seek(pcm_start)
                assert wav.read() == bytes(paused_frames * archive.channels * 2)
            assert dispatch(command("resume", "after-switch")).ok

        assert current._stream.active and aec._stream.active
        archive.flush()
        burst_start = current._output_path.stat().st_size
        burst_frames_before = archive.frames
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        assert aec.is_alive
        event = await wait_for_event(owner, is_transcript("mic"))
        assert event is not None and event["text"] == _MIC_TEXT
        _bounded_wait(
            lambda: archive.frames > burst_frames_before,
            "backup archive to gain frames",
        )
        archive.flush()
        with current._output_path.open("rb") as wav:
            wav.seek(burst_start)
            assert any(wav.read()), "Final microphone burst wrote only silence"
