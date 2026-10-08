"""Real native startup retains partial HAL ownership and primary failures."""

from __future__ import annotations

import contextlib
from unittest.mock import patch

import pytest

import scarecrow.audio_tap as audio_tap
from scarecrow.audio_tap_allocation import PartialTapAllocationError
from scarecrow.capture_factories import aggregate_factory
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.capture_resources import ResourceState
from scarecrow.recorder import AudioRecorder
from scarecrow.session import Session
from tests.native_pipeline_harness import SyntheticInputStream, native_pipeline
from tests.test_audio_tap import _aggregate_patches, _mock_coreaudio


def dispatch_start(owner, name, errors):
    def start(token):
        try:
            return owner.start({})
        except Exception as error:
            errors.append(error)
            raise

    return owner._runtime.dispatch_capture_operation(
        OperationKind.START, start, operation_id=name
    ).wait(2.0)


@pytest.mark.parametrize("stage", ["tap", "aggregate"])
async def test_actual_partial_allocation_retains_exact_primary_and_session(stage):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.stop()
        owner.reset_terminal_latch_for_new_session()
        coreaudio = _mock_coreaudio()
        core, contexts = _aggregate_patches(coreaudio)
        primary, cleanup = OSError("synthetic setup"), OSError("synthetic cleanup")
        if stage == "tap":
            core.get_tap_format.side_effect = primary
            coreaudio.AudioHardwareDestroyProcessTap.side_effect = cleanup
        else:
            core.set_device_sample_rate.side_effect = primary
            core.destroy_aggregate_device.side_effect = cleanup
        errors = []
        with contextlib.ExitStack() as stack:
            for context in contexts.values():
                stack.enter_context(context)
            stack.enter_context(patch.object(audio_tap, "_active_mic_tap_handle", None))
            finalize = stack.enter_context(
                patch(
                    "scarecrow.session.Session.finalize",
                    autospec=True,
                    side_effect=Session.finalize,
                )
            )
            release = stack.enter_context(
                patch(
                    "scarecrow.session.Session.release_active_marker",
                    autospec=True,
                    side_effect=Session.release_active_marker,
                )
            )
            owner._aggregate_factory = aggregate_factory
            factory = stack.enter_context(
                patch.object(
                    owner, "_aggregate_factory", wraps=owner._aggregate_factory
                )
            )
            raw = stack.enter_context(
                patch(
                    "scarecrow.recorder.AudioRecorder.start",
                    autospec=True,
                    side_effect=AudioRecorder.start,
                )
            )
            aec = stack.enter_context(
                patch.object(owner, "_make_aec", wraps=owner._make_aec)
            )
            assert not dispatch_start(owner, f"partial-{stage}", errors).ok
            error = errors[0]
            assert isinstance(error, PartialTapAllocationError)
            assert error.setup_error is primary and error.cleanup_error is cleanup
            assert error.__cause__ is primary
            allocation = error.allocation
            assert allocation.tap_id == 123
            assert allocation.aggregate_id == (99 if stage == "aggregate" else None)
            retained = owner._resource_graph.quarantined().values()
            assert any(item.resource is allocation for item in retained)
            assert any(item.resource is error for item in retained)
            assert all(item.operation_id == f"partial-{stage}" for item in retained)
            assert all(item.generation > 0 for item in retained)
            session = owner.session
            assert session.active_marker_path.exists()
            assert owner.resource_snapshot.state is ResourceState.QUARANTINED
            assert not owner._recording and owner._poll_thread is None
            raw.assert_not_called()
            aec.assert_not_called()
            finalize.assert_not_called()
            release.assert_not_called()
            assert not dispatch_start(owner, f"retry-{stage}", []).ok
            factory.assert_called_once()
            with pytest.raises(PartialTapAllocationError) as replay:
                owner.stop()
            assert replay.value is error
            assert owner.session is session and session.active_marker_path.exists()
            if stage == "tap":
                core.destroy_aggregate_device.assert_not_called()
                coreaudio.AudioHardwareDestroyProcessTap.assert_called_once_with(123)
            else:
                core.destroy_aggregate_device.assert_called_once_with(99)
                coreaudio.AudioHardwareDestroyProcessTap.assert_not_called()


@pytest.mark.parametrize("cleanup_ok", [True, False])
async def test_complete_aggregate_raw_start_failure_has_one_cleanup_owner(cleanup_ok):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.stop()
        owner.reset_terminal_latch_for_new_session()
        coreaudio = _mock_coreaudio()
        core, contexts = _aggregate_patches(coreaudio)
        core.destroy_aggregate_device.return_value = cleanup_ok
        primary = OSError("synthetic raw hardware start")
        errors, handles = [], []
        factory = aggregate_factory

        def allocate():
            handle = factory()
            handles.append(handle)
            return handle

        with contextlib.ExitStack() as stack:
            for name, context in contexts.items():
                if name != "sounddevice":
                    stack.enter_context(context)
            stack.enter_context(patch.object(audio_tap, "_active_mic_tap_handle", None))
            stack.enter_context(
                patch(
                    "sounddevice.query_devices", return_value={"max_input_channels": 4}
                )
            )
            owner._aggregate_factory = allocate
            stack.enter_context(
                patch.object(SyntheticInputStream, "start", side_effect=primary)
            )
            aec = stack.enter_context(
                patch.object(owner, "_make_aec", wraps=owner._make_aec)
            )
            assert not dispatch_start(owner, "complete-before-raw-failure", errors).ok
            assert errors == [primary]
            handle = handles[0]
            assert handle is not None
            aec.assert_not_called()
            core.destroy_aggregate_device.assert_called_once_with(handle.aggregate_id)
            if cleanup_ok:
                coreaudio.AudioHardwareDestroyProcessTap.assert_called_once_with(
                    handle.tap_id
                )
                assert not owner._resource_graph.quarantined()
                assert owner.session is None
                assert owner.resource_snapshot.state is ResourceState.EMPTY
                assert audio_tap._active_mic_tap_handle is None
            else:
                coreaudio.AudioHardwareDestroyProcessTap.assert_not_called()
                assert owner._mic_tap_handle is handle
                assert audio_tap._active_mic_tap_handle is handle
                assert any(
                    item.resource is handle
                    for item in owner._resource_graph.quarantined().values()
                )
                assert owner.session.active_marker_path.exists()
                assert any(
                    "aggregate cleanup failed" in note for note in primary.__notes__
                )
                with pytest.raises(OSError) as replay:
                    owner.stop()
                assert replay.value is primary
                assert not dispatch_start(owner, "complete-denied-retry", []).ok
                assert len(handles) == 1
                core.destroy_aggregate_device.assert_called_once()
            assert not owner._recording


async def test_proven_unavailable_factory_preserves_actual_raw_fallback():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.stop()
        owner.reset_terminal_latch_for_new_session()
        owner._aggregate_factory = aggregate_factory
        with patch("scarecrow.audio_tap._check_macos_version", return_value=False):
            assert dispatch_start(owner, "unavailable-fallback", []).ok
        assert owner._recording and owner.audio_recorder.is_recording
        assert owner.sys_capture is None
        assert not owner._resource_graph.quarantined()
        assert owner.session.active_marker_path.exists()
        owner.stop()
