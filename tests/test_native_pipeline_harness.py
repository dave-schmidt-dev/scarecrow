"""Causal qualification of the actual native pipeline and archive closure."""

from __future__ import annotations

import threading
import wave
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow.system_audio_terminal import SystemAudioTerminalError
from tests._native_runtime_support import (
    _MIC_AMPLITUDE,
    _MIC_TEXT,
    _SYS_AMPLITUDE,
    _SYS_TEXT,
)
from tests.native_pipeline_harness import (
    inject_mic_burst,
    inject_sys_burst,
    is_transcript,
    native_pipeline,
    wait_for_event,
)


def assert_source_pair(mic, system):
    """Same content/source oracle used to reject deliberately swapped routing."""
    assert mic is not None and system is not None
    assert (mic["source"], mic["text"]) == ("mic", _MIC_TEXT)
    assert (system["source"], system["text"]) == ("sys", _SYS_TEXT)


async def test_actual_pipeline_persists_pcm_and_closes_writers():
    async with native_pipeline(sys_audio=True) as owner:
        mic, system, aec = owner.audio_recorder, owner.sys_capture, owner.aec_capture
        writer_threads = [
            mic._writer_thread,
            system._writer_thread,
            aec._processing_thread,
        ]
        poll_thread = owner._poll_thread
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        mic_event = await wait_for_event(owner, is_transcript("mic"))
        sys_event = await wait_for_event(owner, is_transcript("sys"))
        assert_source_pair(mic_event, sys_event)
        owner.stop()
        assert mic.is_durably_closed and system.is_durably_closed
        assert all(not thread.is_alive() for thread in [*writer_threads, poll_thread])
        for path, amplitude in [
            (mic._output_path, _MIC_AMPLITUDE),
            (system._output_path, _SYS_AMPLITUDE),
        ]:
            assert not path.with_name(path.name + ".incomplete").exists()
            with wave.open(str(path)) as wav:
                pcm = np.frombuffer(wav.readframes(wav.getnframes()), np.int16)
            assert len(pcm) > 0 and int(pcm.max()) == amplitude


async def test_wrong_source_routing_is_rejected_by_content_oracle():
    async with native_pipeline(sys_audio=True) as owner:
        batch = owner._batch
        original_submit = batch._impl._submit

        def swap_source(source, audio, elapsed, span_map=None):
            return original_submit(
                "sys" if source == "mic" else "mic", audio, elapsed, span_map
            )

        with patch.object(batch._impl, "_submit", side_effect=swap_source):
            inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
            inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
            mic = await wait_for_event(owner, is_transcript("mic"))
            system = await wait_for_event(owner, is_transcript("sys"))
            assert mic is not None and system is not None
            assert mic["text"] == _SYS_TEXT and system["text"] == _MIC_TEXT
            with pytest.raises(AssertionError):
                assert_source_pair(mic, system)


@pytest.mark.parametrize("source", ["mic", "sys"])
async def test_actual_writer_close_failure_retains_incomplete_evidence(source):
    archive = "raw" if source == "mic" else "system"
    with pytest.raises(
        RuntimeError, match=f"{archive} archive close is unproven"
    ) as cleanup:
        async with native_pipeline(sys_audio=True) as owner:
            resource = owner.audio_recorder if source == "mic" else owner.sys_capture
            session, batch = owner.session, owner._batch
            inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
            inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
            sound_file = resource._sound_file
            close = sound_file.close
            writer_thread = resource._writer_thread
            closers = []

            def fail_after_close():
                closers.append(threading.current_thread())
                close()
                raise OSError("synthetic writer close failure")

            with (
                patch.object(sound_file, "close", side_effect=fail_after_close),
                patch.object(batch, "flush_final", wraps=batch.flush_final) as flush,
                patch.object(session, "finalize", wraps=session.finalize) as finalize,
                patch.object(
                    owner, "_runtime_status", wraps=owner._runtime_status
                ) as status,
                pytest.raises(
                    RuntimeError, match=f"{archive} archive close is unproven"
                ) as first,
            ):
                owner.stop()
            assert closers == [writer_thread]
            assert not resource.is_durably_closed
            assert resource.disk_write_failed
            assert resource._output_path.with_name(
                resource._output_path.name + ".incomplete"
            ).exists()
            if source == "sys":
                assert isinstance(first.value, SystemAudioTerminalError)
                assert resource._terminal_error is first.value
                assert resource.terminal_outcome is first.value.outcome
                assert first.value.outcome.writer_terminated
                assert resource._writer_thread is writer_thread
                assert not writer_thread.is_alive()
                with pytest.raises(SystemAudioTerminalError) as replayed:
                    resource.stop()
                assert replayed.value is first.value
                assert closers == [writer_thread]
            else:
                # The raw recorder still clears its proven-closed writer.
                assert resource._writer_thread is None
            assert session.active_marker_path.exists()
            assert not owner.post_processing_pending
            assert owner.resource_snapshot.state.value == "quarantined"
            assert any(
                item.resource is resource
                for item in owner._resource_graph.quarantined().values()
            )
            flush.assert_not_called()
            finalize.assert_not_called()
            assert not any(call.args == ("Stopped",) for call in status.call_args_list)
            with pytest.raises(RuntimeError) as repeated:
                owner.stop()
            assert repeated.value is first.value
            assert owner._terminal_error is first.value
            assert closers == [writer_thread]
            # Close only test-owned background consumers after retention proof.
            batch.shutdown(wait=True)
            owner._transcriber.shutdown()
            raise first.value
    assert cleanup.value is first.value
    assert closers == [writer_thread]


@pytest.mark.parametrize("failure_in", ["body", "stop"])
async def test_primary_failure_survives_cleanup_diagnostic(failure_in):
    primary = RuntimeError(f"synthetic {failure_in} failure")
    with pytest.raises(RuntimeError) as caught:
        async with native_pipeline() as owner:
            stream = owner.audio_recorder._stream
            close = stream.close

            def close_with_residual_diagnostic():
                close()
                # Hardware has closed; expose a synthetic leak diagnostic without
                # leaving a real file/thread alive in this failure-path regression.
                stream.closed = False

            stream.close = close_with_residual_diagnostic
            if failure_in == "body":
                raise primary
            stop = owner.stop

            def stop_then_fail():
                stop()
                raise primary

            owner.stop = stop_then_fail
    assert caught.value is primary
    assert any("InputStream leaked" in note for note in primary.__notes__)
    assert not owner.audio_recorder and not owner._poll_thread


async def test_cleanup_excludes_unrelated_live_thread():
    release = threading.Event()
    unrelated = threading.Thread(
        target=lambda: release.wait(timeout=5.0), name="batch-transcribe-plugin"
    )
    try:
        async with native_pipeline() as owner:
            unrelated.start()
            inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
            assert await wait_for_event(owner, is_transcript("mic")) is not None
        assert unrelated.is_alive(), "Harness must not claim unrelated worker ownership"
    finally:
        release.set()
        unrelated.join(timeout=2.0)
        assert not unrelated.is_alive()


async def test_native_pause_suspends_aggregate_and_rejects_pcm():
    async with native_pipeline(sys_audio=True) as owner:
        owner.pause()
        assert not owner.aec_capture._stream.active
        assert owner.aec_capture.is_suspended
        assert not owner.audio_recorder._stream.active
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
        assert await wait_for_event(owner, is_transcript(), timeout=0.1) is None


async def test_native_quiet_resume_transcribes_speech_from_raw_mic():
    """With the aggregate idle after Resume, mic speech still gets transcribed."""
    async with native_pipeline(sys_audio=True) as owner:
        owner.pause()
        owner.resume()
        aec, rec = owner.aec_capture, owner.audio_recorder
        assert aec._stream.active and not aec.has_received_callback
        samples = rec._sample_rate // 10
        for level in [_MIC_AMPLITUDE] * 5 + [0] * 13:
            rec._stream.feed(np.full((samples, 1), level, dtype=np.int16))
        event = await wait_for_event(owner, is_transcript("mic"))
        assert event is not None and event["text"] == _MIC_TEXT
        assert owner._stt_source_kind == "raw"
        assert not aec.has_received_callback


async def test_native_resume_handoff_keeps_speech_from_before_first_callback():
    """Speech begun on the raw mic before AEC returns is submitted at the handoff.

    The echo-cancelled side carries only silence here, so the transcript can
    come from nowhere but the raw tail flushed when the first callback lands.
    """
    async with native_pipeline(sys_audio=True) as owner:
        owner.pause()
        owner.resume()
        aec, rec = owner.aec_capture, owner.audio_recorder
        samples = rec._sample_rate // 10
        for _ in range(3):
            rec._stream.feed(np.full((samples, 1), _MIC_AMPLITUDE, dtype=np.int16))
        owner.poll()
        assert owner._stt_source_kind == "raw" and not aec.has_received_callback
        inject_mic_burst(owner, amplitude=0, loud_chunks=0)
        assert aec.has_received_callback
        event = await wait_for_event(owner, is_transcript("mic"))
        assert event is not None and event["text"] == _MIC_TEXT
        assert owner._stt_source_kind == "aec"


async def test_native_pipeline_sys_stage_counters_track_delivery():
    async with native_pipeline(sys_audio=True) as owner:
        coordinator = owner._batch._impl
        assert coordinator.sys_stage_counters["submitted"] == 0
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
        sys_event = await wait_for_event(owner, is_transcript("sys"))
        assert sys_event is not None and sys_event["text"] == _SYS_TEXT
        assert coordinator.sys_stage_counters["submitted"] >= 1
        assert coordinator.sys_stage_counters["gate_accepted"] >= 1


async def test_quiet_sys_submit_reaches_real_transcriber_callback(monkeypatch):
    """Quiet PCM reaches the actual Transcriber and native transcript callback.

    The RPC stub returns a fixed marker for any submitted batch; it does not
    assess recognition accuracy for the synthetic signal.
    """
    import tests.native_pipeline_harness as native_harness

    monkeypatch.setattr(
        native_harness,
        "_fake_stt",
        lambda _audio, **_kwargs: {"text": "quiet system callback marker"},
    )
    async with native_pipeline(sys_audio=True) as owner:
        sys_capture = owner.sys_capture
        inject_sys_burst(owner, amplitude=100)
        event = await wait_for_event(owner, is_transcript("sys"))
        assert event is not None
        assert event["text"] == "quiet system callback marker"
        assert owner._batch._impl.sys_stage_counters["submitted"] >= 1
        owner.stop()
        assert sys_capture.is_durably_closed
