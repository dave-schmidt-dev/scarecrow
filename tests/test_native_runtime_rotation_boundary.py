"""
Timed segment rotation at the poll-thread boundary, including input switch and reopen
failures.
"""

from __future__ import annotations

import threading
import time

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import (
    EventName,
)
from tests._native_runtime_support import _HeadlessResource, _rotating_owner, command


def test_timed_boundary_rotates_capture_segment_on_the_poll_thread(tmp_path) -> None:
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start", session_name="rotate")).ok
    old_mic = fixture.mic_factory.made[0]
    old_sys = fixture.sys_factory.made[0]

    fixture.owner.poll(elapsed=29)
    assert fixture.owner._segment == 1
    assert fixture.batch.boundary_drain_calls == []
    assert fixture.session.boundaries == []
    assert len(fixture.mic_factory.made) == 1
    assert len(fixture.sys_factory.made) == 1
    assert not old_mic.stopped

    fixture.owner.poll(elapsed=30)

    assert [call[2] for call in fixture.batch.boundary_drain_calls] == [30]
    assert fixture.batch.boundary_drain_calls[0][1] is old_sys
    assert fixture.batch.reap_count == 1
    assert fixture.batch.reset_windows_calls == [30]
    assert old_mic.stopped and old_sys.stopped

    new_mic = fixture.mic_factory.made[1]
    new_sys = fixture.sys_factory.made[1]
    assert fixture.mic_factory.paths[1] == fixture.session.audio_path_for_segment(2)
    assert fixture.sys_factory.paths[1] == fixture.session.audio_sys_path_for_segment(2)
    assert new_mic.started and new_sys.started
    assert fixture.owner.audio_recorder is new_mic
    assert fixture.owner.sys_capture is new_sys
    assert fixture.session.boundaries == [
        {"type": "segment_boundary", "segment": 1, "elapsed": 30}
    ]
    assert fixture.owner._segment == 2
    assert fixture.owner._far_sink_holder.target == new_sys.ingest_frames

    banners = [
        event
        for event in fixture.events
        if event.name is EventName.TRANSCRIPT and event.payload["source"] == "event"
    ]
    assert [event.payload["text"] for event in banners] == ["segment 2 (0m)"]
    assert banners[0].payload["elapsed"] == 30.0

    fixture.owner.poll(elapsed=31)
    assert fixture.owner._segment == 2
    assert len(fixture.mic_factory.made) == 2
    assert len(fixture.sys_factory.made) == 2
    assert fixture.batch.reap_count == 1
    assert fixture.batch.reset_windows_calls == [30]
    assert len(fixture.session.boundaries) == 1


def test_paused_capture_does_not_rotate_at_the_timed_boundary(tmp_path) -> None:
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start")).ok
    assert fixture.runtime.dispatch(command("pause", "pause")).ok

    fixture.owner.poll(elapsed=30)
    fixture.owner.poll(elapsed=61)

    assert fixture.owner._segment == 1
    assert fixture.batch.boundary_drain_calls == []
    assert fixture.batch.reap_count == 0
    assert fixture.session.boundaries == []
    assert len(fixture.mic_factory.made) == 1
    assert len(fixture.sys_factory.made) == 1


def test_segment_banner_transcript_does_not_add_to_word_count(tmp_path) -> None:
    """The rotation's own "segment N (Mm)" banner is an event-lane transcript
    line, not spoken content -- it must not inflate the running word count
    that flows into ``session_metrics`` and the live meter.
    """
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start", session_name="rotate")).ok

    fixture.owner._on_batch_transcript(
        "hello world", 10, include_ui=False, source="mic"
    )
    assert fixture.owner.word_count == 2

    fixture.owner.poll(elapsed=30)

    assert fixture.owner._segment == 2
    banners = [
        event
        for event in fixture.events
        if event.name is EventName.TRANSCRIPT and event.payload["source"] == "event"
    ]
    assert banners and banners[0].payload["text"] == "segment 2 (0m)"
    # "segment 2 (0m)" is 3 whitespace-separated tokens -- if the banner were
    # routed through _on_batch_transcript like real speech, the count would
    # jump to 5.
    assert fixture.owner.word_count == 2


def test_lifecycle_admission_blocks_rotation_at_the_timed_boundary(tmp_path) -> None:
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start")).ok

    entered = threading.Event()
    release = threading.Event()
    handle = fixture.runtime.lifecycle.dispatch_operation(
        OperationKind.ROTATION,
        lambda _token: (entered.set(), release.wait(1.0))[1],
        operation_id="rotation-blocker",
    )
    assert entered.wait(1.0)
    fixture.owner.poll(elapsed=30)

    assert fixture.owner._segment == 1
    assert fixture.batch.boundary_drain_calls == []
    assert fixture.batch.reap_count == 0
    assert fixture.session.boundaries == []
    assert len(fixture.mic_factory.made) == 1

    release.set()
    assert handle.wait(1.0).ok
    fixture.owner.poll(elapsed=30)

    assert fixture.owner._segment == 2
    assert len(fixture.mic_factory.made) == 2
    assert fixture.session.boundaries == [
        {"type": "segment_boundary", "segment": 1, "elapsed": 30}
    ]


def test_rotation_reapplies_mute_state_to_replacement_recorders(tmp_path) -> None:
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start")).ok
    assert fixture.runtime.dispatch(
        command("mute", "mute-mic", source="mic", muted=True)
    ).ok
    assert fixture.runtime.dispatch(
        command("mute", "mute-sys", source="sys", muted=True)
    ).ok

    fixture.owner.poll(elapsed=30)

    new_mic = fixture.mic_factory.made[1]
    new_sys = fixture.sys_factory.made[1]
    assert fixture.owner._segment == 2
    assert fixture.owner.audio_recorder is new_mic
    assert fixture.owner.sys_capture is new_sys
    assert new_mic.started and new_mic.paused
    assert new_sys.started and new_sys.paused


def test_switch_input_after_rotation_advances_segment_and_carries_device_id(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import capture as capture_module
    from scarecrow.native_runtime import _PreparedInputSwitch

    original_worker = capture_module.finalize_rotation_worker
    worker_calls: list[tuple[int, int | None]] = []

    def recording_worker(old_mic, old_sys, build_recorders, next_seg, mic_device_id):
        worker_calls.append((next_seg, mic_device_id))
        return original_worker(
            old_mic, old_sys, build_recorders, next_seg, mic_device_id
        )

    monkeypatch.setattr(capture_module, "finalize_rotation_worker", recording_worker)

    switched_mic = _HeadlessResource()
    switched_aec = _HeadlessResource()
    fixture = _rotating_owner(
        tmp_path,
        device_provider=lambda: [{"name": "USB Mic", "max_input_channels": 1}],
        input_switcher=lambda _device_id: _PreparedInputSwitch(
            switched_mic, switched_aec, 7
        ),
    )
    assert fixture.runtime.dispatch(command("start")).ok

    fixture.owner.poll(elapsed=30)
    assert fixture.owner._segment == 2
    assert worker_calls == [(2, None)]

    switch = fixture.runtime.dispatch(command("switch_input", "switch", device_id=0))
    assert switch.ok and switch.payload["result"]["device_id"] == 7
    assert fixture.owner._segment == 3
    assert fixture.owner._mic_device_id == 7
    assert fixture.owner.audio_recorder is switched_mic

    fixture.owner.poll(elapsed=90)

    assert fixture.owner._segment == 4
    assert worker_calls == [(2, None), (4, 7)]
    assert switched_mic.stopped
    assert fixture.mic_factory.paths[2] == fixture.session.audio_path_for_segment(4)
    assert fixture.mic_factory.kwargs[2]["device"] == 7
    assert fixture.session.boundaries == [
        {"type": "segment_boundary", "segment": 1, "elapsed": 30},
        {"type": "segment_boundary", "segment": 3, "elapsed": 90},
    ]


def test_failed_rotation_reopen_warns_and_switch_input_recovers_microphone(
    tmp_path,
) -> None:
    from scarecrow.native_runtime import _PreparedInputSwitch

    replacement_mic = _HeadlessResource()
    replacement_aec = _HeadlessResource()
    fixture = _rotating_owner(
        tmp_path,
        device_provider=lambda: [{"name": "USB Mic", "max_input_channels": 1}],
        input_switcher=lambda _device_id: _PreparedInputSwitch(
            replacement_mic, replacement_aec, 7
        ),
    )
    fixture.mic_factory.raise_on_call = 2
    assert fixture.runtime.dispatch(command("start")).ok

    fixture.owner.poll(elapsed=30)

    assert fixture.owner.audio_recorder is None
    warnings = [event for event in fixture.events if event.name is EventName.WARNING]
    assert any(
        "reopened without microphone" in event.payload["message"] for event in warnings
    )

    switch = fixture.runtime.dispatch(command("switch_input", "recover", device_id=0))

    assert switch.ok and switch.payload["result"]["device_id"] == 7
    assert fixture.owner.audio_recorder is replacement_mic


def test_rotation_result_is_discarded_when_the_generation_advances(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import capture as capture_module

    fixture = _rotating_owner(tmp_path)
    rollback_done = threading.Event()
    original_factory = fixture.owner._sys_capture_factory

    def observed_system_factory(**kwargs):
        resource = original_factory(**kwargs)
        original_stop = resource.stop

        def stop():
            original_stop()
            rollback_done.set()

        resource.stop = stop
        return resource

    original_worker = capture_module.finalize_rotation_worker

    def advancing_worker(old_mic, old_sys, build_recorders, next_seg, mic_device_id):
        result = original_worker(
            old_mic, old_sys, build_recorders, next_seg, mic_device_id
        )
        # Expire after admitted construction but before commit: new hardware
        # opens after an expired token are correctly denied by production.
        fixture.runtime.lifecycle.stop_admission(expire_active=True)
        return result

    monkeypatch.setattr(capture_module, "finalize_rotation_worker", advancing_worker)
    assert fixture.runtime.dispatch(command("start")).ok

    fixture.owner._sys_capture_factory = observed_system_factory
    fixture.owner.poll(elapsed=30)
    # Lease expiration completes the public handle before rollback finishes.
    assert rollback_done.wait(1), "expired worker did not close its sys resource"

    assert len(fixture.mic_factory.made) == 2
    assert len(fixture.sys_factory.made) == 2
    assert fixture.mic_factory.made[1].stopped
    assert fixture.sys_factory.made[1].stopped
    assert fixture.owner.audio_recorder is fixture.mic_factory.made[0]
    assert fixture.owner.sys_capture is fixture.sys_factory.made[0]
    assert fixture.owner._segment == 1
    assert fixture.session.boundaries == []
    assert fixture.owner.current_operation_token is None


def test_failed_rotation_build_keeps_recorders_and_warns_once(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import capture as capture_module

    def failing_worker(*_args, **_kwargs):
        raise RuntimeError("replacement device unavailable")

    monkeypatch.setattr(capture_module, "finalize_rotation_worker", failing_worker)

    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start")).ok

    fixture.owner.poll(elapsed=30)

    assert fixture.owner.audio_recorder is fixture.mic_factory.made[0]
    assert fixture.owner.sys_capture is fixture.sys_factory.made[0]
    assert len(fixture.mic_factory.made) == 1
    assert len(fixture.sys_factory.made) == 1
    assert fixture.owner._segment == 1
    assert fixture.session.boundaries == []
    assert fixture.owner.current_operation_token is None
    warnings = [event for event in fixture.events if event.name is EventName.WARNING]
    assert [event.payload["message"] for event in warnings] == [
        "Segment rotation failed"
    ]


def test_stop_during_rotation_releases_the_poll_thread_without_committing(
    tmp_path,
) -> None:
    fixture = _rotating_owner(tmp_path)
    fixture.batch.both_done_result = False
    assert fixture.runtime.dispatch(command("start")).ok

    poll_thread = threading.Thread(target=lambda: fixture.owner.poll(elapsed=30))
    poll_thread.start()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and not fixture.batch.boundary_drain_calls:
        time.sleep(0.01)
    assert fixture.batch.boundary_drain_calls

    assert fixture.runtime.dispatch(command("stop", "stop")).ok
    poll_thread.join(2.0)
    assert not poll_thread.is_alive()

    assert fixture.owner._segment == 1
    assert fixture.session.boundaries == []
    assert len(fixture.mic_factory.made) == 1
    assert len(fixture.sys_factory.made) == 1
    assert fixture.mic_factory.made[0].stopped
    assert fixture.sys_factory.made[0].stopped
    assert not any(
        event.name is EventName.TRANSCRIPT
        and str(event.payload["text"]).startswith("segment 2")
        for event in fixture.events
    )
