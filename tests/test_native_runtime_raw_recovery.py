"""Causal native raw-microphone recovery using real recorder/lifecycle effects."""

from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import patch

import numpy as np
import pytest
import sounddevice as sd

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.runtime_protocol import RuntimeErrorCode
from tests._native_runtime_support import command
from tests.native_pipeline_harness import (
    SyntheticInputStream,
    native_pipeline,
)


def prime_recorder(recorder, *, start_age=15.0, callback_age=0.5, received=True):
    """Set synthetic timing only after actual callback admission proves ingress."""
    if received:
        recorder._stream.feed(np.zeros((480, 1), np.int16))
    recorder._start_monotonic = time.monotonic() - start_age
    recorder._last_callback_time = time.monotonic() - callback_age


async def completed(owner):
    handle = owner._raw_restart_pending
    deadline = time.monotonic() + 2.0
    while not handle.done or owner.operation_token(handle.operation_id) is not None:
        assert time.monotonic() < deadline, "Raw recovery worker did not finish"
        await asyncio.sleep(0.005)
    return handle.wait(timeout=0)


@pytest.mark.parametrize(
    ("dead", "active", "received", "start_age", "callback_age", "restart_expected"),
    [
        (True, True, True, 15.0, 0.5, True),
        (True, True, False, 0.1, 0.0, True),
        (False, True, True, 15.0, 0.5, False),
        (False, False, True, 15.0, 5.0, True),
        (False, True, True, 15.0, 1.5, True),
        (False, True, True, 15.0, 0.5, False),
        (False, True, True, 9.0, 5.0, False),
        (True, True, True, 15.0, 0.1, True),
        (False, True, False, 9.0, 0.0, False),
        (False, True, False, 11.0, 0.0, True),
    ],
)
async def test_raw_recovery_preserves_original_decisions_and_archive(
    dead, active, received, start_age, callback_age, restart_expected
):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        recorder = owner.audio_recorder
        original_stream = recorder._stream
        archive, writer = recorder._sound_file, recorder._writer_thread
        source_clock, clock_context = recorder._clock, recorder._clock_context
        capture_generation = owner.resource_snapshot.generation
        system, aec, holder = (
            owner.sys_capture,
            owner.aec_capture,
            owner.resource_view.aggregate,
        )
        prime_recorder(
            recorder, start_age=start_age, callback_age=callback_age, received=received
        )
        original_stream.active = active
        if dead:
            original_stream.active_error = sd.PortAudioError(
                "synthetic invalid pointer"
            )
        with patch.object(
            recorder, "restart_stream", wraps=recorder.restart_stream
        ) as restart:
            owner.poll(elapsed=0)
            if restart_expected:
                outcome = await completed(owner)
                assert outcome.ok and outcome.kind is OperationKind.RAW_DEVICE_RESTART
                restart.assert_called_once()
                assert original_stream.closed
                assert (
                    recorder._stream is not original_stream and recorder._stream.active
                )
                assert (
                    recorder._sound_file is archive
                    and recorder._writer_thread is writer
                )
                assert not archive.closed and writer.is_alive()
                assert recorder._clock is source_clock
                assert recorder._clock_context is clock_context
                assert owner.resource_snapshot.generation == capture_generation
                assert owner.sys_capture is system and owner.aec_capture is aec
                assert owner.resource_view.aggregate is holder and owner._segment == 1
                owner.poll(elapsed=0)
                restart.assert_called_once()
            else:
                restart.assert_not_called()
                assert recorder._stream is original_stream


@pytest.mark.parametrize("fence", ["muted", "paused", "lease"])
async def test_raw_recovery_respects_native_control_and_lease_fences(fence):
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        if fence == "muted":
            owner.set_muted("mic", True)
        elif fence == "paused":
            owner.pause()
        release = threading.Event()
        lease = None
        if fence == "lease":
            lease = owner._runtime.dispatch_capture_operation(
                OperationKind.COMMAND, lambda _token: release.wait(timeout=2.0)
            )
        recorder._stream.active_error = sd.PortAudioError("synthetic invalid pointer")
        try:
            with patch.object(
                recorder, "restart_stream", wraps=recorder.restart_stream
            ) as restart:
                owner.poll()
                restart.assert_not_called()
        finally:
            release.set()
            if lease is not None:
                assert lease.wait(timeout=2.0).ok


@pytest.mark.parametrize("stale", ["generation", "resource", "session"])
async def test_queued_raw_recovery_rejects_superseded_identity(stale):
    async with native_pipeline(with_runtime=True) as owner:
        recorder, session, generation = (
            owner.audio_recorder,
            owner.session,
            owner._capture_generation,
        )
        recorder._stream.active_error = sd.PortAudioError("synthetic invalid pointer")
        with patch.object(
            recorder, "restart_stream", wraps=recorder.restart_stream
        ) as restart:
            with owner._controls_lock:
                owner.poll()
                if stale == "generation":
                    owner._capture_generation += 1
                elif stale == "resource":
                    owner._audio_recorder = None
                else:
                    owner._session = None
            try:
                outcome = await completed(owner)
                assert (
                    not outcome.ok and "stale raw microphone restart" in outcome.error
                )
                restart.assert_not_called()
            finally:
                owner._audio_recorder, owner._session = recorder, session
                owner._capture_generation = generation


async def test_raw_restart_is_off_thread_nonblocking_and_not_duplicated():
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        recorder._stream.active_error = sd.PortAudioError("synthetic invalid pointer")
        entered, release = threading.Event(), threading.Event()
        factory = sd.InputStream
        opened_on = []

        def slow_hardware_open(**kwargs):
            opened_on.append(threading.current_thread())
            entered.set()
            assert release.wait(timeout=2.0)
            return factory(**kwargs)

        with patch("sounddevice.InputStream", side_effect=slow_hardware_open):
            try:
                before = time.monotonic()
                owner.poll()
                assert time.monotonic() - before < 0.5
                deadline = time.monotonic() + 1.0
                while not entered.is_set():
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.005)
                assert opened_on != [threading.current_thread()]
                for _ in range(3):
                    owner.poll()
                assert len(opened_on) == 1
                assert (
                    owner._runtime.lifecycle.active.token.kind
                    is OperationKind.RAW_DEVICE_RESTART
                )
                assert (
                    owner.capture_controls_snapshot()["mute"]["mic"]["applied"] is False
                )
                before = time.monotonic()
                status = owner._runtime.dispatch(command("status"))
                busy = owner._runtime.dispatch(command("pause"))
                assert time.monotonic() - before < 0.5
                assert not status.ok and status.error_code is RuntimeErrorCode.BUSY
                assert not busy.ok and busy.error_code is RuntimeErrorCode.BUSY
            finally:
                release.set()
            assert (await completed(owner)).ok


async def test_raw_restart_failure_is_failed_outcome_without_success_status():
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        recorder._stream.active_error = sd.PortAudioError("synthetic invalid pointer")
        with patch.object(
            SyntheticInputStream, "start", side_effect=OSError("synthetic open failed")
        ):
            owner.poll()
            outcome = await completed(owner)
        assert not outcome.ok and "synthetic open failed" in outcome.error
        messages = [
            str(event.payload.get("message", ""))
            for event in owner._runtime.drain_events()
        ]
        assert any("Mic reconnect failed" in message for message in messages)
        assert "Mic reconnected" not in messages
        assert recorder._writer_thread.is_alive() and not recorder._sound_file.closed


async def test_standalone_owner_declines_unsafe_recovery_without_log_spam(caplog):
    async with native_pipeline() as owner:
        recorder = owner.audio_recorder
        recorder._stream.active_error = sd.PortAudioError("synthetic invalid pointer")
        with patch.object(
            recorder, "restart_stream", wraps=recorder.restart_stream
        ) as restart:
            owner.poll()
            owner.poll()
            restart.assert_not_called()
        assert (
            caplog.text.count("Raw mic recovery requires runtime lifecycle admission")
            == 1
        )


async def test_raw_reopen_preserves_bound_archive_spans_and_capture_generation():
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        context = recorder._clock_context
        assert context is not None
        capture_generation = owner.resource_snapshot.generation
        recorder._stream.feed(np.full((480, 1), 8000, np.int16))
        recorder._stream.active_error = sd.PortAudioError("synthetic invalid pointer")
        owner.poll()
        outcome = await completed(owner)
        assert outcome.ok and outcome.generation > capture_generation
        recorder._stream.feed(np.full((480, 1), 8000, np.int16))
        deadline = time.monotonic() + 2.0
        while recorder._clock._tickets:
            assert time.monotonic() < deadline, "Archive did not acknowledge PCM"
            await asyncio.sleep(0.005)
        drain = recorder.drain_buffer_with_spans()
        assert drain is not None
        assert [span.archive_sample_start for span in drain.span_map.spans] == [0, 480]
        assert all(span.context == context for span in drain.span_map.spans)
        assert context.capture_generation == owner.resource_snapshot.generation
        assert recorder._clock_context is context


async def test_expired_raw_restart_cannot_overlap_or_publish_success():
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        recorder._stream.active_error = sd.PortAudioError("synthetic invalid pointer")
        entered, release = threading.Event(), threading.Event()
        factory = sd.InputStream
        opens = []

        def pending_hardware_open(**kwargs):
            entered.set()
            assert release.wait(timeout=2.0)
            stream = factory(**kwargs)
            opens.append(stream)
            return stream

        with patch("sounddevice.InputStream", side_effect=pending_hardware_open):
            try:
                owner.poll()
                deadline = time.monotonic() + 1.0
                while not entered.is_set():
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.005)
                handle = owner._raw_restart_pending
                assert owner._runtime.lifecycle.expire(handle.operation_id)
                assert not handle.wait(timeout=0).ok
                for _ in range(3):
                    owner.poll()
                    assert owner._raw_restart_pending is handle
            finally:
                release.set()
            outcome = await completed(owner)
        assert not outcome.ok and outcome.quarantined
        assert len(opens) == 1 and opens[0].closed
        assert recorder._stream is None and not recorder.is_paused
        assert recorder._writer_thread.is_alive() and not recorder._sound_file.closed
        messages = [
            str(event.payload.get("message", ""))
            for event in owner._runtime.drain_events()
        ]
        assert "Mic reconnected" not in messages
        assert any("Mic reconnect failed" in message for message in messages)
        # Retry uses the recorder's own fresh warmup clock and unchanged intent.
        recorder._start_monotonic = time.monotonic() - 11.0
        owner.poll()
        assert (await completed(owner)).ok
        assert recorder._stream.active and not recorder.is_paused


@pytest.mark.parametrize(
    ("action", "start_fails", "close_fails"),
    [
        ("stop", False, False),
        ("stop", True, False),
        ("stop", True, True),
        ("discard", False, False),
        ("discard", True, False),
        ("discard", True, True),
        ("switch_input", True, True),
        ("switch_input", False, False),
        ("switch_input", True, False),
    ],
)
async def test_retired_late_reopen_cannot_escape_stop_or_close_fresh_switch(
    action, start_fails, close_fails, caplog
):
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        archive, writer = recorder._sound_file, recorder._writer_thread
        original_system, original_aec = owner.sys_capture, owner.aec_capture
        recorder._stream.active_error = sd.PortAudioError("synthetic invalid pointer")
        entered, release = threading.Event(), threading.Event()
        factory, reopened, errors, original_closes = sd.InputStream, [], [], []
        restart = owner._restart_raw_admitted
        input_switcher, aggregate_factory = (
            owner._input_switcher,
            owner._aggregate_factory,
        )

        def observe_restart(*args):
            try:
                return restart(*args)
            except Exception as exc:
                errors.append(exc)
                raise

        def pending_hardware_open(**kwargs):
            if not entered.is_set():
                entered.set()
                assert release.wait(timeout=3.0)
                stream = factory(**kwargs)
                reopened.append(stream)
                if start_fails:

                    def failed_start():
                        raise OSError("late synthetic start failure")

                    stream.start = failed_start
                if close_fails:
                    original_closes.append(stream.close)

                    def failed_close():
                        raise OSError("late synthetic close failure")

                    stream.close = failed_close
                return stream
            return factory(**kwargs)

        def hardware_inventory(*args, **_kwargs):
            entry = {
                "default_samplerate": 48000,
                "max_input_channels": 2,
                "name": "Synthetic PCM",
            }
            return entry if args else [entry]

        with (
            patch("sounddevice.InputStream", side_effect=pending_hardware_open),
            patch("sounddevice.query_devices", side_effect=hardware_inventory),
            patch.object(owner, "_restart_raw_admitted", side_effect=observe_restart),
            patch.object(owner, "_input_switcher", wraps=input_switcher) as switcher,
            patch.object(
                owner, "_aggregate_factory", wraps=aggregate_factory
            ) as aggregate,
        ):
            try:
                owner.poll()
                deadline = time.monotonic() + 1.0
                while not entered.is_set():
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.005)
                handle = owner._raw_restart_pending
                if action == "switch_input":
                    assert owner._runtime.lifecycle.expire(handle.operation_id)
                payload = {"device_id": 0} if action == "switch_input" else {}
                response = owner._runtime.dispatch(
                    command(action, request_id="retire-old", **payload)
                )
                if action == "switch_input":
                    assert not response.ok
                    assert "another capture worker remains in flight" in response.error
                    switcher.assert_not_called()
                    aggregate.assert_not_called()
                    assert owner.audio_recorder is recorder
                    assert recorder._sound_file is archive
                    assert recorder._writer_thread is writer and writer.is_alive()
                    assert not archive.closed and not recorder.is_durably_closed
                    assert owner.sys_capture is original_system
                    assert owner.aec_capture is original_aec
                else:
                    assert response.ok, response.error
                    assert archive.closed and not writer.is_alive()
                    assert recorder.is_durably_closed and not recorder.is_recording
                    assert owner.audio_recorder is None
            finally:
                release.set()
            outcome = await completed(owner)
        try:
            assert not outcome.ok and outcome.quarantined
            assert len(reopened) == 1
            if close_fails:
                key = f"raw-restart-stream:{handle.operation_id}"
                retained = owner._resource_graph.quarantined()[key]
                assert retained.resource is reopened[0] and not reopened[0].closed
                assert retained.operation_id == handle.operation_id
                assert retained.generation == handle.token.generation
                assert "late synthetic close failure" in retained.reason
            else:
                assert reopened[0].closed
            assert len(errors) == 1
            if start_fails:
                assert isinstance(errors[0], OSError)
                assert str(errors[0]) == "late synthetic start failure"
            if close_fails:
                assert "Stale raw-stream cleanup failed" in caplog.text
                assert any(
                    "late synthetic close failure" in note
                    for note in errors[0].__notes__
                )
            if action == "switch_input":
                assert owner.audio_recorder is recorder
                assert owner.sys_capture is original_system
                assert owner.aec_capture is original_aec
                if close_fails:
                    assert recorder._stream is reopened[0]
                else:
                    assert recorder._stream is None
                assert recorder._sound_file is archive
                assert recorder._writer_thread is writer and writer.is_alive()
                if close_fails:
                    switcher.reset_mock()
                    aggregate.reset_mock()
                    denied = owner._runtime.dispatch(
                        command(
                            "switch_input", request_id="denied-quarantined", device_id=0
                        )
                    )
                    assert not denied.ok and "quarantined" in denied.error
                    switcher.assert_not_called()
                    aggregate.assert_not_called()
                terminal = owner._runtime.dispatch(
                    command("stop", request_id="close-original-after-late-open")
                )
                if close_fails:
                    assert (
                        not terminal.ok
                        and "late synthetic close failure" in terminal.error
                    )
                    primary = owner._terminal_error
                    assert (
                        owner.audio_recorder is recorder
                        and recorder._stream is reopened[0]
                    )
                    assert owner.session.active_marker_path.exists()
                    assert not owner.post_processing_pending
                    assert owner.resource_snapshot.state.value == "quarantined"
                    for replay in (owner.stop, owner.discard):
                        with pytest.raises(OSError) as caught:
                            replay()
                        assert caught.value is primary
                else:
                    assert terminal.ok, terminal.error
                    assert owner.audio_recorder is None
            else:
                assert owner.audio_recorder is None
            assert archive.closed and not writer.is_alive()
            assert recorder.is_durably_closed
            if action == "switch_input" and close_fails:
                assert recorder._stream is reopened[0] and not reopened[0].closed
            else:
                assert recorder._stream is None
            messages = [
                str(event.payload.get("message", ""))
                for event in owner._runtime.drain_events()
            ]
            assert "Mic reconnected" not in messages
            if close_fails:
                assert any(
                    "Stale mic reconnect cleanup failed" in message
                    for message in messages
                )
        finally:
            for close in original_closes:
                close()


async def test_late_physical_close_retains_incomplete_archive_proof():
    """A timeout can release its real file later without upgrading archive evidence."""
    async with native_pipeline(with_runtime=True) as owner:
        recorder, session = owner.audio_recorder, owner.session
        registry = session.archive_registry
        writer, file = recorder._writer_thread, recorder._sound_file
        entered, release = threading.Event(), threading.Event()
        close = file.close

        def held_close():
            entered.set()
            assert release.wait(2.0)
            close()

        with (
            patch.object(file, "close", side_effect=held_close),
            patch.object(registry, "terminal", wraps=registry.terminal) as terminal,
        ):
            try:
                recorder.stop(deadline=time.monotonic() + 0.03)
                assert entered.is_set() and writer.is_alive()
                assert not recorder.is_durably_closed and recorder.disk_write_failed
            finally:
                release.set()
                writer.join(1.0)
            assert not writer.is_alive() and recorder.is_durably_closed
            assert (
                recorder.disk_write_failed and recorder._incomplete_marker_path.exists()
            )
            asset = registry.assets[recorder._clock_context.audio_asset_id]
            assert asset["terminal_status"] == "incomplete"
            assert asset["unknown_reason"] == "writer terminal failed"
            recorder.stop()
            assert terminal.call_count == 1
            assert asset["terminal_status"] == "incomplete"
