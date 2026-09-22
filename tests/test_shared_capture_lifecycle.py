"""Shared executor/resource projection contracts for both adapters."""

from __future__ import annotations

from scarecrow.capture_executor import CaptureExecutor, HeadlessCaptureExecutor
from scarecrow.capture_factories import CaptureFactories
from scarecrow.capture_resources import ResourceState
from scarecrow.native_runtime import ScarecrowHeadlessCaptureOwner


def test_surface_and_headless_graphs_share_the_capture_executor_contract() -> None:
    callback = CaptureExecutor(
        start=lambda _payload: "started",
        pause=lambda: None,
        resume=lambda: None,
        stop=lambda: "closed",
    )
    headless = ScarecrowHeadlessCaptureOwner()

    assert isinstance(callback, CaptureExecutor)
    assert isinstance(headless, CaptureExecutor)
    assert callback.resource_snapshot.state is ResourceState.EMPTY
    assert headless.resource_snapshot.state is ResourceState.EMPTY


def test_executor_publishes_immutable_snapshot_and_keeps_prepared_resources_local() -> (
    None
):
    executor = CaptureExecutor()
    executor.prepare_resources("rotation-1", {"mic": "prepared"})
    assert executor.prepared_resources("rotation-1") == {"mic": "prepared"}
    assert executor.resource_snapshot.state is ResourceState.EMPTY

    snapshot = executor.commit_resources(
        generation=4,
        session_id="session-1",
        segment=2,
        mic="mic-resource",
        state=ResourceState.LIVE,
    )
    assert snapshot.is_live
    assert executor.snapshot() is snapshot
    assert snapshot.as_dict()["has_mic"] is True
    executor.quarantine_resource(
        "old-mic", operation_id="rotation-1", generation=4, reason="close timeout"
    )
    executor.release_operation("rotation-1")


def test_headless_projection_tracks_live_handles_and_clears_after_teardown() -> None:
    factories = CaptureFactories(
        session_factory=lambda **_kwargs: object(),
        recorder_factory=lambda **_kwargs: object(),
        system_capture_factory=lambda **_kwargs: object(),
        aec_factory=lambda **_kwargs: object(),
        aggregate_factory=lambda **_kwargs: object(),
        batch_factory=lambda **_kwargs: object(),
        device_provider=lambda: [],
        input_switcher=lambda **_kwargs: object(),
        destroy_aggregate_factory=lambda *_args, **_kwargs: None,
    )
    executor = HeadlessCaptureExecutor(factories=factories)
    session, mic, system, aec, aggregate, topology = (object() for _ in range(6))
    executor._capture_generation = 7
    executor._recording = True
    executor._segment = 4
    executor._session = session
    executor._audio_recorder = mic
    executor._sys_capture = system
    executor._aec_capture = aec
    executor._far_sink_holder = aggregate
    executor._mic_tap_handle = topology
    executor._sync_resource_projection(state=ResourceState.LIVE)

    live_view = executor.resource_view
    live_snapshot = executor.resource_snapshot
    assert live_view.session is session
    assert live_view.mic is live_snapshot.mic is mic
    assert live_view.system is live_snapshot.system is system
    assert live_view.aec is live_snapshot.aec is aec
    assert live_view.aggregate is live_snapshot.aggregate is aggregate
    assert live_view.topology is topology
    assert live_view.generation == live_snapshot.generation == 7
    assert live_view.segment == live_snapshot.segment == 4
    assert live_snapshot.state is ResourceState.LIVE

    executor._recording = False
    executor._audio_recorder = None
    executor._sys_capture = None
    executor._aec_capture = None
    executor._far_sink_holder = None
    executor._mic_tap_handle = None
    executor._sync_resource_projection(state=ResourceState.CLOSED)

    closed_view = executor.resource_view
    closed_snapshot = executor.resource_snapshot
    assert closed_view.session is session
    assert closed_view.mic is closed_snapshot.mic is None
    assert closed_view.system is closed_snapshot.system is None
    assert closed_view.aec is closed_snapshot.aec is None
    assert closed_view.aggregate is closed_snapshot.aggregate is None
    assert closed_view.topology is None
    assert closed_view.generation == closed_snapshot.generation == 7
    assert closed_snapshot.state is ResourceState.CLOSED

    executor._session = None
    executor._sync_resource_projection(state=ResourceState.EMPTY)
    assert executor.resource_view.session is None
    assert executor.resource_snapshot.session_id == ""
    assert executor.resource_snapshot.state is ResourceState.EMPTY
