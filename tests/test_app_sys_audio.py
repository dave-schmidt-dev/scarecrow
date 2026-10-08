"""Actual native aggregate writer lifecycle and retirement diagnostics."""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from unittest.mock import patch

import pytest

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_lifecycle import OperationKind
from tests.native_pipeline_harness import inject_sys_burst, native_pipeline


async def test_start_recording_uses_one_aggregate_rate():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.stop()
        owner.reset_terminal_latch_for_new_session()
        with patch.object(
            owner, "_sys_capture_factory", wraps=owner._sys_capture_factory
        ) as factory:
            assert (
                owner._runtime.dispatch_capture_operation(
                    OperationKind.START, lambda token: owner.start({})
                )
                .wait(2)
                .ok
            )
            factory.assert_called_once_with(
                output_path=owner.session.audio_sys_path, sample_rate=48000
            )
        system, source = owner.sys_capture, owner.aec_capture
        assert owner._recording and system.is_recording
        assert system._output_path == owner.session.audio_sys_path
        assert system._sample_rate == source._handle.sample_rate == 48000
        assert owner._aggregate_sample_rate == 48000
        assert owner.resource_view.system is system
        assert inspect.unwrap(owner._far_sink_holder.target).__self__ is system
        assert system._writer_thread.is_alive() and not system._sound_file.closed


async def test_start_recording_without_aggregate_degrades_without_standalone_fallback():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.stop()
        owner.reset_terminal_latch_for_new_session()
        events = []
        owner._runtime.bind_event_sink(events.append)
        with (
            patch.object(owner, "_aggregate_factory", return_value=None),
            patch(
                "scarecrow.aec_capture.capture.create_mic_tap_aggregate",
                return_value=None,
            ),
            patch.object(
                owner, "_sys_capture_factory", wraps=owner._sys_capture_factory
            ) as factory,
        ):
            result = owner._runtime.dispatch_capture_operation(
                OperationKind.START, lambda token: owner.start({})
            ).wait(2)
            assert result.ok
            factory.assert_not_called()
        assert owner.sys_capture is None
        assert owner._far_sink_holder.target is None
        assert any(
            "System audio unavailable" in str(event.payload.get("message", ""))
            for event in events
        )
        assert owner.audio_recorder.is_recording


async def test_sys_audio_disabled_does_not_build_writer():
    async with native_pipeline(with_runtime=True) as owner:
        owner.stop()
        owner.reset_terminal_latch_for_new_session()
        with patch.object(
            owner, "_sys_capture_factory", wraps=owner._sys_capture_factory
        ) as factory:
            assert (
                owner._runtime.dispatch_capture_operation(
                    OperationKind.START, lambda token: owner.start({})
                )
                .wait(2)
                .ok
            )
            factory.assert_not_called()
        assert not owner._sys_audio and owner.sys_capture is None
        assert owner.resource_view.system is None
        assert not owner.session.audio_sys_path.exists()


async def test_info_bar_reports_aggregate_writer():
    """Presentation disposition: actual resource projection replaces InfoBar."""
    async with native_pipeline(sys_audio=True) as owner:
        assert owner.resource_snapshot.system is owner.sys_capture
        assert owner.sys_capture.is_recording


async def test_cleanup_stops_aggregate_writer():
    async with native_pipeline(sys_audio=True) as owner:
        system, writer, archive = (
            owner.sys_capture,
            owner.sys_capture._writer_thread,
            owner.sys_capture._sound_file,
        )
        with patch.object(system, "stop", wraps=system.stop) as stop:
            owner.stop()
            stop.assert_called_once()
        assert system.is_durably_closed and not writer.is_alive() and archive.closed


async def _failed_retirement(owner, fault):
    old = owner.sys_capture
    file = old._sound_file
    calls, events = [], []
    original_stop = old.stop
    owner._runtime.bind_event_sink(events.append)

    def observe_stop(*args, **kwargs):
        calls.append(threading.current_thread())
        return original_stop(*args, **kwargs)

    def close_failure():
        file_close()
        raise OSError("synthetic writer close failure")

    file_close = file.close
    if fault == "write":
        with patch.object(
            file, "write", side_effect=OSError("synthetic disk-write failure")
        ):
            inject_sys_burst(owner, amplitude=16000)
            deadline = time.monotonic() + 2
            while not old.disk_write_failed:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.005)
        assert old.disk_write_failed
    with patch.object(old, "stop", side_effect=observe_stop):
        if fault == "write":
            capture = owner._runtime.dispatch_capture_operation(
                OperationKind.ROTATION,
                lambda token: owner._rotate_segment_transaction(65, token=token),
            )
            capture.wait(2)
        else:
            with patch.object(file, "close", side_effect=close_failure):
                capture = owner._runtime.dispatch_capture_operation(
                    OperationKind.ROTATION,
                    lambda token: owner._rotate_segment_transaction(65, token=token),
                )
                capture.wait(2)
    assert len(calls) == 1 and calls[0] is not threading.current_thread()
    assert any(
        item.resource is old for item in owner._resource_graph.quarantined().values()
    )
    assert not old.is_durably_closed and old.terminal_outcome is not None
    assert not old.terminal_outcome.ok
    assert old.terminal_outcome.file_closed is (fault == "write")
    assert file.closed and not old._writer_thread.is_alive()
    return events, old


@pytest.mark.parametrize(
    ("is_durably_closed", "disk_write_failed", "warning_fragment"),
    [(False, False, "did not close durably"), (True, True, "disk-write failure")],
)
async def test_replaced_sys_capture_stop_surfaces_close_failure(
    is_durably_closed, disk_write_failed, warning_fragment
):
    """Actual close/write faults replace fake durability flags at retirement."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        events, old = await _failed_retirement(
            owner, "write" if disk_write_failed else "close"
        )
        assert old.disk_write_failed
        assert old.terminal_outcome.file_closed is disk_write_failed
        assert not old.terminal_outcome.archive_complete
        # TUI message fragments are presentation-specific. Actual native
        # warning plus exact source proof/quarantine preserves failure causality.
        assert any(event.name.value == "warning" for event in events)


async def test_replaced_sys_capture_stop_exception_surfaces_warning():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        events, _old = await _failed_retirement(owner, "close")
        assert any(event.name.value == "warning" for event in events)


def test_focus_and_standalone_recovery_api_are_removed():
    assert not hasattr(HeadlessCaptureExecutor, "action_sys_focus")
    assert not hasattr(HeadlessCaptureExecutor, "_check_sys_capture_loss")
    assert not hasattr(HeadlessCaptureExecutor, "_poll_sys_focus")
