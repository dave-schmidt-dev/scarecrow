"""Native actions retain persistence/device oracles; Textual menus retire.

Click regions, None/Escape dismissal, Inputs chip, middle/right clicks and
Ctrl+V label are presentation-only; no corresponding native menu is invented.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from unittest.mock import patch

import pytest

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import EventName, RuntimeErrorCode, RuntimeState
from scarecrow.session import Session
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import native_pipeline
from tests.test_app import command


def persisted(owner):
    owner.session.force_flush()
    return _read_jsonl(owner.session.transcript_path)


async def test_infobar_click_mic_region_toggles_mute():
    async with native_pipeline(with_runtime=True) as owner:
        assert not owner._mic_muted
        assert command(owner, "mute", source="mic", muted=True).ok
        assert owner._mic_muted and owner.audio_recorder.is_paused


async def test_infobar_click_sys_region_toggles_mute():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        assert not owner._sys_muted
        assert command(owner, "mute", source="sys", muted=True).ok
        assert owner._sys_muted and owner.sys_capture._paused


async def test_mute_mic_writes_transcript_event():
    async with native_pipeline(with_runtime=True) as owner:
        assert command(owner, "mute", source="mic", muted=True).ok
        events = [
            e
            for e in persisted(owner)
            if e.get("type") == "mute" and e.get("source") == "mic"
        ]
        assert len(events) == 1


async def test_unmute_sys_writes_transcript_event():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        assert command(owner, "mute", source="sys", muted=True).ok
        assert command(owner, "mute", source="sys", muted=False).ok
        assert (
            len(
                [
                    e
                    for e in persisted(owner)
                    if e.get("type") == "unmute" and e.get("source") == "sys"
                ]
            )
            == 1
        )


async def test_launch_flag_mute_writes_transcript_event():
    async with native_pipeline(with_runtime=True, mic_muted=True) as owner:
        events = [
            e
            for e in persisted(owner)
            if e.get("type") == "mute" and e.get("source") == "mic"
        ]
        assert len(events) == 1 and events[0]["elapsed"] == 0 and events[0]["timestamp"]
        assert owner._mic_muted and owner.audio_recorder.is_paused


async def test_context_menu_toggle_mute_mic():
    async with native_pipeline(with_runtime=True) as owner:
        assert command(owner, "mute", source="mic", muted=not owner._mic_muted).ok
        assert owner._mic_muted


async def test_context_menu_toggle_mute_sys():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        assert command(owner, "mute", source="sys", muted=not owner._sys_muted).ok
        assert owner._sys_muted


@pytest.mark.parametrize("source", ["mic", "sys"])
async def test_input_gain_preserves_persisted_source(source):
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        for preset, gain in {"low": 0.5, "normal": 1.0, "high": 2.0}.items():
            assert command(owner, "gain", source=source, preset=preset).ok
            assert getattr(owner._cfg, f"{source.upper()}_GAIN") == gain
        events = [e for e in persisted(owner) if e.get("type") == "input_gain"]
        assert [e["source"] for e in events] == [source] * 3
        assert [e["gain"] for e in events] == [0.5, 1.0, 2.0]


def inventory(*args, **kwargs):
    item = {
        "name": "Test microphone",
        "max_input_channels": 1,
        "default_samplerate": 48000,
    }
    return (
        item
        if args or kwargs
        else [{**item, "name": f"Other microphone {i}"} for i in range(7)] + [item]
    )


async def test_handle_context_menu_dispatches_input_device():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        with patch("sounddevice.query_devices", side_effect=inventory):
            response = command(owner, "switch_input", device_id=7)
        assert response.ok and response.payload["result"]["device_id"] == 7
        assert owner.audio_recorder._opened_device_id == 7
        assert any(
            e.get("type") == "input_device_changed" and e["device_id"] == 7
            for e in persisted(owner)
        )


async def test_context_menu_switch_rebuilds_on_selected_input_device():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        original = owner.audio_recorder
        with patch("sounddevice.query_devices", side_effect=inventory):
            assert command(owner, "switch_input", device_id=7).ok
        assert owner.audio_recorder is not original
        assert (
            owner.audio_recorder._opened_device_id == 7 and original.is_durably_closed
        )
        successes = [
            e
            for e in owner._runtime.drain_events()
            if e.name is EventName.TRANSCRIPT
            and e.payload.get("source") == "event"
            and e.payload.get("text") == "Input device switched"
        ]
        assert len(successes) == 1


async def test_context_menu_switch_failure_clears_busy_without_native_success_event():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        opened_device = owner.audio_recorder._opened_device_id
        primary = RuntimeError("new recorder failed")
        requested = []
        factory = owner._factories.recorder_factory

        def fail(**kwargs):
            requested.append(kwargs["device"])
            raise primary

        owner._factories = replace(owner._factories, recorder_factory=fail)
        owner._runtime.drain_events()
        try:
            with patch("sounddevice.query_devices", side_effect=inventory):
                response = command(owner, "switch_input", device_id=7)
            assert not response.ok and requested == [7]
            assert owner._runtime.lifecycle.active is None
            stream = owner.audio_recorder._stream
            assert stream is not None and not stream.closed and stream.active
            assert stream.device == opened_device
            assert not any(
                e.get("type") == "input_device_changed" for e in persisted(owner)
            )
            events = owner._runtime.drain_events()
            assert response.error_code is RuntimeErrorCode.CAPTURE_FAILURE
            assert response.error == str(primary)
            assert all(e.payload.get("text") != "Input device switched" for e in events)
        finally:
            owner._factories = replace(owner._factories, recorder_factory=factory)


async def test_context_menu_switch_aborts_if_recording_stops_before_rebuild_admission():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        recorder = owner.audio_recorder
        assert command(owner, "stop").ok
        with patch.object(
            owner, "_input_switcher", wraps=owner._input_switcher
        ) as prepare:
            response = command(owner, "switch_input", device_id=7)
            assert not response.ok
            prepare.assert_not_called()
        assert owner._runtime.lifecycle.active is None
        assert recorder.is_durably_closed
        assert not any(
            e.get("type") == "input_device_changed" for e in persisted(owner)
        )


async def test_rebuild_busy_rejection_on_loop_delivers_error_once():
    async with native_pipeline(with_runtime=True) as owner:
        started, release = threading.Event(), threading.Event()

        def hold(_token):
            started.set()
            assert release.wait(2)

        holder = owner._runtime.dispatch_capture_operation(
            OperationKind.COMMAND, hold, operation_id="busy-holder"
        )
        assert started.wait(1)
        outcomes = []
        try:
            rejected = owner._runtime.dispatch_capture_operation(
                OperationKind.DEVICE_SWITCH,
                lambda _token: pytest.fail("busy rebuild admitted"),
                operation_id="busy-rebuild",
                on_complete=outcomes.append,
            )
            assert not rejected.wait(1).ok
            assert len(outcomes) == 1
        finally:
            release.set()
            holder.wait(2)
        assert len(outcomes) == 1


@pytest.mark.parametrize("failure", ["false", "exception"])
async def test_initial_mute_persistence_failure_prevents_recording_and_closes_sources(
    failure,
):
    async with native_pipeline(
        with_runtime=True, mic_muted=True, raw_only=True, start=False
    ) as owner:
        append = Session.append_event
        primary = OSError("initial policy write failed")
        seen = []

        def failed(session, event):
            if event.get("type") == "mute":
                seen.append(
                    (
                        session,
                        owner.audio_recorder,
                        owner.audio_recorder._stream,
                        owner.audio_recorder._stream.stop_count,
                    )
                )
                if failure == "exception":
                    raise primary
                return False
            return append(session, event)

        with patch.object(Session, "append_event", failed):
            response = command(owner, "start")
        assert not response.ok and owner._runtime.state is not RuntimeState.RECORDING
        assert len(seen) == 1
        session, recorder, stream, stopped_before = seen[0]
        assert recorder.is_durably_closed and recorder._writer_thread is None
        assert stream.stop_count == stopped_before + 1 and stream.close_count == 1
        assert not any(
            e.name is EventName.STATUS and e.payload.get("message") == "Recording"
            for e in owner._runtime.drain_events()
        )
        assert not session.active_marker_path.exists()
        assert owner.session is None


async def test_raw_only_input_switch_commits_real_recorder_and_persisted_identity():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        original = owner.audio_recorder
        assert owner.aec_capture is None and owner.sys_capture is None
        with patch("sounddevice.query_devices", side_effect=inventory):
            response = command(owner, "switch_input", device_id=7)
        assert response.ok and response.payload["result"]["device_id"] == 7
        assert (
            owner.audio_recorder is not original
            and owner.audio_recorder._opened_device_id == 7
        )
        assert original.is_durably_closed and original._writer_thread is None
        assert owner.aec_capture is None and owner.sys_capture is None
        events = [
            e for e in persisted(owner) if e.get("type") == "input_device_changed"
        ]
        assert len(events) == 1 and events[0]["device_id"] == 7


async def test_full_graph_input_switch_refuses_missing_fresh_aec():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        opened_device, old_aec, system = (
            owner.audio_recorder._opened_device_id,
            owner.aec_capture,
            owner.sys_capture,
        )
        constructor = owner._factories.recorder_factory
        built = []

        def track(**kwargs):
            recorder = constructor(**kwargs)
            built.append(recorder)
            return recorder

        owner._factories = replace(owner._factories, recorder_factory=track)
        aec_factory = owner._aec_factory
        owner._aec_factory = lambda **_kwargs: None
        try:
            with patch("sounddevice.query_devices", side_effect=inventory):
                response = command(owner, "switch_input", device_id=7)
            assert (
                not response.ok and "Replacement AEC is unavailable" in response.error
            )
            stream = owner.audio_recorder._stream
            assert stream is not None and not stream.closed and stream.active
            assert stream.device == opened_device
            assert owner.aec_capture is old_aec
            assert owner.sys_capture is system
            assert (
                len(built) == 1
                and built[0]._stream is None
                and built[0]._sound_file is None
                and built[0]._writer_thread is None
                and not built[0]._output_path.exists()
            )
            assert not any(
                e.get("type") == "input_device_changed" for e in persisted(owner)
            )
        finally:
            owner._aec_factory = aec_factory
            owner._factories = replace(owner._factories, recorder_factory=constructor)


async def test_initial_mute_write_primary_survives_independent_source_close_failure():
    async with native_pipeline(
        with_runtime=True, mic_muted=True, raw_only=True, start=False
    ) as owner:
        append = Session.append_event
        primary = OSError("initial mute write primary")
        cleanup_error = OSError("hardware stop secondary")
        retained = []

        def fail(session, event):
            if event.get("type") == "mute":
                stream = owner.audio_recorder._stream
                stop = stream.stop

                def failed_stop():
                    stop()
                    raise cleanup_error

                stream.stop = failed_stop
                retained.append((session, owner.audio_recorder, stream))
                raise primary
            return append(session, event)

        with patch.object(Session, "append_event", fail):
            response = command(owner, "start")
        session, recorder, stream = retained[0]
        try:
            assert not response.ok and owner._runtime.state is RuntimeState.ERROR
            assert owner._terminal_error is primary
            assert owner.session is session and owner.audio_recorder is recorder
            assert owner._resource_graph.quarantined()
            assert session.active_marker_path.exists()
            assert recorder.is_durably_closed and recorder._writer_thread is None
            assert stream.closed and stream.close_count == 1
            assert any("hardware stop secondary" in note for note in primary.__notes__)
            with pytest.raises(OSError) as replay:
                owner.stop()
            assert replay.value is primary and stream.close_count == 1
            assert not any(
                e.name is EventName.STATUS and e.payload.get("message") == "Recording"
                for e in owner._runtime.drain_events()
            )
        finally:
            # Dispose synthetic retained fixture bytes only after fail-closed proof;
            # this does not retire/retry the failed native terminal owner.
            session.finalize()
