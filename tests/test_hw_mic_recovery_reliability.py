"""Native physical-driver control flow with synthetic hardware boundaries only."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import numpy as np
import pytest
import sounddevice as sd

from scarecrow.devices import DeviceTopology
from scarecrow.recorder import AudioRecorder
from scripts import hw_mic_recovery_reliability as driver
from tests.native_pipeline_harness import native_pipeline


async def test_driver_two_five_cycle_scenarios_use_actual_native_recovery(capsys):
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        runtime = owner._runtime
        fires, probes, destroyed = [], [], []
        original_sync = owner.sync_audio_devices_if_stale
        original_probe = AudioRecorder.is_stream_dead.fget
        stopped = asyncio.Event()

        def snapshot():
            return DeviceTopology(1 + len(fires), frozenset({"synthetic-built-in"}))

        def kill():
            recorder = owner.audio_recorder
            assert recorder._stream.active and not recorder._stream.closed
            fires.append((recorder, recorder._stream, owner.aec_capture))
            recorder._stream.active_error = sd.PortAudioError("synthetic reinit kill")
            return object()

        def probe(recorder):
            value = original_probe(recorder)
            if value:
                probes.append((len(fires), recorder))
            return value

        async def poll_and_deliver():
            while not stopped.is_set():
                owner.poll(elapsed=0)
                recorder = owner.audio_recorder
                if recorder is not None:
                    stream = recorder._stream
                    if (
                        stream is not None
                        and not stream.closed
                        and stream.active_error is None
                    ):
                        stream.feed(np.zeros((480, 1), np.int16))
                await asyncio.sleep(0.002)

        with (
            patch.object(driver, "create_mic_tap_aggregate", side_effect=kill),
            patch.object(
                driver, "destroy_mic_tap_aggregate", side_effect=destroyed.append
            ),
            patch.object(
                driver, "_live_ca_device_count", side_effect=lambda: snapshot().count
            ),
            patch("scarecrow.devices.snapshot_device_topology", side_effect=snapshot),
            patch.object(AudioRecorder, "is_stream_dead", property(probe)),
            patch.object(driver, "POLL_INTERVAL_S", 0.005),
            patch.object(driver, "INTER_CYCLE_PAUSE_S", 0.0),
            patch.object(driver, "CYCLE_RECOVERY_TIMEOUT_S", 1.0),
            patch.object(driver, "INTER_CYCLE_SETTLE_TIMEOUT_S", 1.0),
        ):
            assert not owner.sync_audio_devices_if_stale()
            pump = asyncio.create_task(poll_and_deliver())
            handles = []
            try:
                assert await driver._run_scenarios(owner, runtime, handles) == 0
                assert len(fires) == len(destroyed) == 10 and not handles
                assert all(aec is None for _, _, aec in fires)
                assert owner.sync_audio_devices_if_stale == original_sync
                for index, (recorder, stream, _) in enumerate(fires, 1):
                    assert (index, recorder) in probes and stream.closed
                assert len({id(recorder) for recorder, _, _ in fires[:5]}) == 5
                assert all(recorder.is_durably_closed for recorder, _, _ in fires[:5])
                assert fires[4][0] is not fires[5][0]
                assert len({id(recorder) for recorder, _, _ in fires[5:]}) == 1
                output = capsys.readouterr().out
                assert "VERDICT (A-natural): PASS" in output
                assert "VERDICT (B-forced-restart_stream): PASS" in output
                assert "path=topology-rebuild" in output
                assert "path=fast-detect-restart" in output
            finally:
                stopped.set()
                await pump


async def test_driver_dead_pointer_probe_precedes_first_yield_and_real_restart():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        runtime, recorder = owner._runtime, owner.audio_recorder
        stream = recorder._stream
        fired, probes = [], []
        original_probe = AudioRecorder.is_stream_dead.fget

        def kill():
            stream.active_error = sd.PortAudioError("synthetic pointer invalid")
            fired.append(True)
            return object()

        def probe(resource):
            value = original_probe(resource)
            if fired:
                probes.append(value)
            return value

        async def recover_after_yield():
            await asyncio.sleep(0)
            assert probes and probes[0] is True
            owner.poll(elapsed=0)
            deadline = asyncio.get_running_loop().time() + 1.0
            while not owner._raw_restart_pending.done:
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.002)
            recorder._stream.feed(np.zeros((480, 1), np.int16))

        with (
            patch.object(driver, "create_mic_tap_aggregate", side_effect=kill),
            patch.object(driver, "destroy_mic_tap_aggregate"),
            patch.object(driver, "_live_ca_device_count", return_value=1),
            patch(
                "scarecrow.devices.snapshot_device_topology",
                return_value=DeviceTopology(1, frozenset()),
            ),
            patch.object(AudioRecorder, "is_stream_dead", property(probe)),
            patch.object(driver, "POLL_INTERVAL_S", 0.005),
        ):
            worker = asyncio.create_task(recover_after_yield())
            result = await driver._run_cycle(owner, runtime, 1, [])
            await worker
            assert result.killed_confirmed and result.is_stream_dead_at_kill
            assert result.recovered and not result.is_stream_dead_post_recovery
            assert (
                result.recovery_latency_s is not None and result.recovery_latency_s > 0
            )
            assert (
                result.path == "fast-detect-restart"
                and owner.audio_recorder is recorder
            )
            assert stream.closed and recorder.has_received_callback


async def test_driver_failed_teardown_preserves_actual_raw_graph_and_marker():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        runtime, recorder, session, batch = (
            owner._runtime,
            owner.audio_recorder,
            owner.session,
            owner._batch,
        )
        stream = recorder._stream
        primary = OSError("synthetic physical-driver stop failure")
        with patch.object(stream, "stop", side_effect=primary) as stop:
            with pytest.raises(RuntimeError, match="Native stop failed"):
                await driver._close_native_capture(owner, runtime)
            assert owner._terminal_error is primary and stop.call_count == 1
            assert owner.audio_recorder is recorder and recorder._stream is stream
            assert recorder.is_durably_closed
            assert owner.session is session and session.active_marker_path.exists()
            assert (
                owner._batch is batch
                and owner.resource_snapshot.state.value == "quarantined"
            )
            assert not owner.post_processing_pending
        stream.stop()
        batch.shutdown(wait=True)
