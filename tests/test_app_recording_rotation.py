"""Actual native divider timing, rotation order and independent slot faults."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import sounddevice as sd
import soundfile as sf

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.native_runtime import CommandName, RuntimeCommand
from scarecrow.recorder import AudioRecorder
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import native_pipeline


def _dividers(owner):
    owner.session.force_flush()
    return [
        event
        for event in _read_jsonl(owner.session.transcript_path)
        if event.get("type") == "divider"
    ]


async def test_divider_throttle_skips_intermediate_batches() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        for elapsed in [0, 10, 20, 30, 40, 50, 60]:
            owner._on_batch_transcript("word", elapsed)
        dividers = _dividers(owner)
        assert len(dividers) == 2
        assert [event["elapsed"] for event in dividers] == [0, 60]


async def test_divider_appears_after_pause_resume() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        owner._on_batch_transcript("first", 0)
        assert len(_dividers(owner)) >= 1
        count = len(_dividers(owner))
        assert owner._runtime.dispatch(
            RuntimeCommand(CommandName.PAUSE, "pause", {})
        ).ok
        assert owner._runtime.dispatch(
            RuntimeCommand(CommandName.RESUME, "resume", {})
        ).ok
        owner._on_batch_transcript("second", 5)
        assert len(_dividers(owner)) > count
        assert _dividers(owner)[-1]["elapsed"] == 5


async def test_finalize_rotation_passes_mic_device_to_new_recorder() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        devices = [
            {"max_input_channels": 1, "name": f"Synthetic mic {index}"}
            for index in range(8)
        ]
        with patch(
            "sounddevice.query_devices",
            side_effect=lambda *args, **kwargs: (
                devices[7] if args or kwargs else devices
            ),
        ):
            response = owner._runtime.dispatch(
                RuntimeCommand(CommandName.SWITCH_INPUT, "select", {"device_id": 7})
            )
            assert response.ok and owner._mic_device_id == 7
            old = owner.audio_recorder
            with patch("sounddevice.InputStream", wraps=sd.InputStream) as streams:
                owner.poll(elapsed=owner._segment * owner._cfg.SEGMENT_DURATION_SECONDS)
            assert streams.called
            assert streams.call_args.kwargs["device"] == 7
        assert owner.audio_recorder is not old
        assert owner.audio_recorder._device_id == 7 and owner._mic_device_id == 7
        assert old.is_durably_closed and old._writer_thread is None


async def test_finalize_rotation_internal_step_order(monkeypatch) -> None:
    order = []
    async with native_pipeline(with_runtime=True) as owner:
        old, session, batch = owner.audio_recorder, owner.session, owner._batch
        assert owner._runtime.dispatch(
            RuntimeCommand(CommandName.MUTE, "mute", {"source": "mic", "muted": True})
        ).ok
        old_stop, stream_factory = old.stop, sd.InputStream
        boundary, reset = session.write_segment_boundary, batch.reset_windows
        assign, pause = HeadlessCaptureExecutor.__setattr__, AudioRecorder.pause

        def stop(*args, **kwargs):
            order.append("old-stop")
            return old_stop(*args, **kwargs)

        def build(**kwargs):
            if kwargs["dtype"] == "int16":
                order.append("build")
            return stream_factory(**kwargs)

        def write_boundary(*args, **kwargs):
            order.append("boundary-event")
            return boundary(*args, **kwargs)

        def bump(instance, name, value):
            if instance is owner and name == "_segment":
                order.append("bump")
            return assign(instance, name, value)

        def reapply(instance, *args, **kwargs):
            if instance is not old:
                assert owner.audio_recorder is instance
                order.append("mute-reapply")
            return pause(instance, *args, **kwargs)

        def reset_windows(*args, **kwargs):
            order.append("window-reset")
            return reset(*args, **kwargs)

        with (
            patch.object(old, "stop", side_effect=stop),
            patch("sounddevice.InputStream", side_effect=build),
            patch.object(session, "write_segment_boundary", side_effect=write_boundary),
            patch.object(batch, "reset_windows", side_effect=reset_windows),
            monkeypatch.context() as scope,
        ):
            scope.setattr(HeadlessCaptureExecutor, "__setattr__", bump)
            scope.setattr(AudioRecorder, "pause", reapply)
            owner.poll(elapsed=owner._cfg.SEGMENT_DURATION_SECONDS)
        assert order == [
            "old-stop",
            "build",
            "boundary-event",
            "bump",
            "mute-reapply",
            "window-reset",
        ]
        assert owner._segment == 2 and owner.audio_recorder.is_paused
        assert old.is_durably_closed and old._writer_thread is None
        assert owner._runtime.lifecycle.active is None


async def test_build_recorders_for_segment_mic_failure_still_builds_sys(
    tmp_path: Path,
) -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old, aec = owner.audio_recorder, owner.aec_capture
        stream_factory = sd.InputStream

        def unavailable(**kwargs):
            if kwargs["dtype"] == "int16":
                raise OSError("mic hardware unavailable")
            return stream_factory(**kwargs)

        with patch("sounddevice.InputStream", side_effect=unavailable):
            owner.poll(elapsed=owner._cfg.SEGMENT_DURATION_SECONDS)
        assert owner._segment == 2 and owner.audio_recorder is None
        assert owner.sys_capture is not None and owner.sys_capture._recording
        assert owner.sys_capture._writer_thread.is_alive()
        assert owner.aec_capture is aec
        assert old.is_durably_closed and old._writer_thread is None


async def test_build_recorders_for_segment_sys_failure_still_builds_mic(
    tmp_path: Path,
) -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old_sys = owner.sys_capture
        system_path = owner.session.audio_sys_path_for_segment(2)
        open_file = sf.SoundFile

        def unavailable(file, *args, **kwargs):
            if Path(file) == system_path:
                raise OSError("sys tap unavailable")
            return open_file(file, *args, **kwargs)

        with patch("soundfile.SoundFile", side_effect=unavailable):
            owner.poll(elapsed=owner._cfg.SEGMENT_DURATION_SECONDS)
        assert owner._segment == 2 and owner.audio_recorder is not None
        assert owner.sys_capture is None
        assert owner.audio_recorder._stream.active
        assert old_sys.is_durably_closed and old_sys._writer_thread is None
