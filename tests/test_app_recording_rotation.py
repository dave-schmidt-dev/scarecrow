"""
Divider throttling across batches, and segment-rotation mechanics: device preservation,
the finalize_rotation internal step order, and per-slot mic/sys recorder-build failure
tolerance.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from scarecrow import capture_rotation
from scarecrow.app import AppState, ScarecrowApp
from scarecrow.batch_policy import BatchWindowPolicy
from tests.helpers import (
    _app,
    _mock_recorder,
    _mock_sys_capture,
    _mock_transcriber,
)

# ---------------------------------------------------------------------------
# Divider throttle tests
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_divider_throttle_skips_intermediate_batches(
    mock_session_cls, mock_recorder_cls
) -> None:
    """Only batches >= DIVIDER_INTERVAL apart should emit a JSONL divider event."""
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session = MagicMock()
    mock_session.transcript_path = Path("/tmp/test_throttle.txt")
    mock_session_cls.return_value = mock_session

    divider_event_calls: list[dict] = []
    mock_session.append_event.side_effect = lambda ev: (
        divider_event_calls.append(ev) if ev.get("type") == "divider" else None
    )

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: True  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)

        # Call _record_transcript at elapsed values 0..60 in steps of 10
        # DIVIDER_INTERVAL=60: dividers expected at elapsed=0 and elapsed=60
        for elapsed in [0, 10, 20, 30, 40, 50, 60]:
            app._record_transcript("word", batch_elapsed=elapsed)
        await pilot.pause()

        assert len(divider_event_calls) == 2, (
            f"Expected 2 divider events (at elapsed=0 and elapsed=60), "
            f"got {len(divider_event_calls)}: {divider_event_calls}"
        )


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_divider_appears_after_pause_resume(
    mock_session_cls, mock_recorder_cls
) -> None:
    """After resume, _last_divider_elapsed resets so the next batch emits a divider."""
    from scarecrow import config

    mock_recorder_cls.return_value = _mock_recorder()
    mock_session = MagicMock()
    mock_session.transcript_path = Path("/tmp/test_resume.txt")
    mock_session_cls.return_value = mock_session

    divider_event_calls: list[dict] = []
    mock_session.append_event.side_effect = lambda ev: (
        divider_event_calls.append(ev) if ev.get("type") == "divider" else None
    )

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: True  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)

        # First transcript at elapsed=0 — should get a divider event
        app._record_transcript("first", batch_elapsed=0)
        await pilot.pause()

        assert len(divider_event_calls) >= 1, (
            "Expected a divider event after first transcript"
        )
        divider_count_after_first = len(divider_event_calls)

        # Simulate pause then resume (resets _last_divider_elapsed)
        app.state = AppState.PAUSED
        app._last_divider_elapsed = (
            -config.DIVIDER_INTERVAL
        )  # mirrors pause/resume reset

        # Now at elapsed=5 — should get a divider because timer was reset
        app._record_transcript("second", batch_elapsed=5)
        await pilot.pause()

        assert len(divider_event_calls) > divider_count_after_first, (
            "Expected a divider event after resume at elapsed=5"
        )


# ---------------------------------------------------------------------------
# F7: Segment rotation preserves user-selected input device
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.segment_recorder_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_finalize_rotation_passes_mic_device_to_new_recorder(
    mock_session_cls, mock_recorder_cls, mock_capture_recorder_cls
) -> None:
    """Segment rotation must forward _mic_device_id to the replacement AudioRecorder.

    The initial and rotation recorders use separate typed seams so the
    assertion below targets the latter.
    """
    device_id = 7

    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = Path("/tmp/seg2.wav")
    mock_session.audio_sys_path_for_segment.return_value = Path("/tmp/seg2_sys.wav")
    mock_session_cls.return_value = mock_session
    mock_recorder_cls.return_value = _mock_recorder()

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        app._mic_device_id = device_id
        app._runtime_capture.update_resources(session=mock_session)
        mock_capture_recorder_cls.return_value = _mock_recorder()

        app._capture_busy = True
        capture_rotation.finalize_rotation(app)
        # The recorder stop/build now runs in a worker thread; wait for the
        # dispatched worker (and its on-loop completion callback, which the
        # worker blocks on via call_from_thread) to finish before asserting.
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()

        mock_capture_recorder_cls.assert_called()
        call_kw = mock_capture_recorder_cls.call_args.kwargs
        assert call_kw.get("device") == device_id, (
            f"Expected device={device_id}, "
            f"got call_args={mock_capture_recorder_cls.call_args}"
        )


# ---------------------------------------------------------------------------
# Task 1.3(b): _finalize_rotation internal step order pin
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.segment_recorder_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_finalize_rotation_internal_step_order(
    mock_session_cls, mock_recorder_cls, mock_capture_recorder_cls, monkeypatch
) -> None:
    """Pin _finalize_rotation's internal step order: the old recorder must
    stop, the replacement recorders must be built, the boundary event must
    be written, the segment must bump (new recorders swapped in), current
    mute state must be re-applied, and finally the batch/divider windows
    reset — in that exact order.

    Verified-against-source note: the true order is old-stop -> build ->
    boundary-event -> bump -> mute-reapply -> window-reset. "build" runs
    off-loop inside the same worker closure as old-stop
    (``_build_recorders_for_segment`` is called from ``_blocking()``) and
    necessarily completes before the on-loop ``_done`` callback — which owns
    boundary-event/bump/mute-reapply/window-reset — ever runs.

    Rotation and initial recording use separate typed seams, so their mocks
    cannot alias one another.
    """
    order: list[str] = []

    # ``_current_segment`` is a plain attribute assignment inside ``_done``
    # (no method call to spy on), so the bump step is captured via a scoped
    # __setattr__ tap on ScarecrowApp. ``monkeypatch`` restores the real
    # ``__setattr__`` at teardown; the tap only records once
    # `watch_target["app"]` is armed below, so it can never pick up
    # unrelated startup attribute sets.
    #
    # The window-reset step used to be a plain `self._batch_window_start =
    # ...` assignment on the app instance too, but Phase 2 (BatchCoordinator
    # extraction) moved it into `self._batch.reset_windows(...)`, which sets
    # policy state through `BatchWindowPolicy.reset`. Observe that delegated
    # policy operation directly so the test tracks the real reset seam.
    original_setattr = ScarecrowApp.__setattr__
    original_window_reset = BatchWindowPolicy.reset
    watch_target: dict[str, object | None] = {"app": None}

    def tracking_setattr(instance, name, value):
        if instance is watch_target["app"] and name == "_current_segment":
            order.append("bump")
        original_setattr(instance, name, value)

    def tracking_window_reset(instance, elapsed):
        if watch_target["app"] is not None:
            order.append("window-reset")
        original_window_reset(instance, elapsed)

    monkeypatch.setattr(ScarecrowApp, "__setattr__", tracking_setattr)
    monkeypatch.setattr(BatchWindowPolicy, "reset", tracking_window_reset)

    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = Path("/tmp/step-order-seg.wav")
    mock_session.write_segment_boundary.side_effect = lambda *a, **kw: order.append(
        "boundary-event"
    )
    mock_session_cls.return_value = mock_session

    new_recorder = _mock_recorder()
    new_recorder.pause.side_effect = lambda: order.append("mute-reapply")
    # Recorder #1 (constructed by _start_recording, below) — must be a
    # well-formed mock (real recorder stub, not a bare MagicMock) or the
    # InfoBar's periodic render chokes comparing MagicMock < float.
    mock_recorder_cls.return_value = _mock_recorder()

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        app._runtime_capture.update_resources(session=mock_session)
        app._mic_muted = True  # arms the mute-reapply step

        old_recorder = app._runtime_capture.resource_view.mic
        old_recorder.stop.side_effect = lambda: order.append("old-stop")

        # The replacement recorder uses a separate typed seam from
        # mock_recorder_cls, which is used only by the initial recording, so
        # old-stop and mute-reapply
        # can't alias the same object.
        mock_capture_recorder_cls.return_value = new_recorder

        original_build = app._build_recorders_for_segment

        def tracked_build(*args, **kwargs):
            order.append("build")
            return original_build(*args, **kwargs)

        app._build_recorders_for_segment = tracked_build  # type: ignore[method-assign]

        watch_target["app"] = app  # arm the __setattr__ tap

        app._capture_busy = True
        capture_rotation.finalize_rotation(app)
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    assert order == [
        "old-stop",
        "build",
        "boundary-event",
        "bump",
        "mute-reapply",
        "window-reset",
    ], f"_finalize_rotation step order regressed: {order}"


# ---------------------------------------------------------------------------
# Task 1.3(c): _build_recorders_for_segment per-slot failure tolerance
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.segment_system_capture_factory")
@patch("scarecrow.capture_factories.segment_recorder_factory")
def test_build_recorders_for_segment_mic_failure_still_builds_sys(
    mock_recorder_cls, mock_sac_cls, tmp_path: Path
) -> None:
    """Real builder: a mic construction failure must not stop sys from
    building.

    This also pins the CURRENT mic=None-on-failure behavior ahead of Task
    2.3, which will intentionally change the mic-None teardown path — this
    test makes that future change visible as a deliberate diff here rather
    than an unnoticed regression.

    The builder uses the segment recorder seam, matching the device-switch
    seam used in ``test_devices.py``.
    """
    mock_recorder_cls.side_effect = RuntimeError("mic hardware unavailable")
    mock_sac_cls.return_value = _mock_sys_capture()

    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = tmp_path / "seg2.wav"
    mock_session.audio_sys_path_for_segment.return_value = tmp_path / "seg2_sys.wav"

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._runtime_capture.update_resources(session=mock_session)

    mic_recorder, sys_capture = app._build_recorders_for_segment(
        2, mic_device_id=7, aggregate_sample_rate=48000
    )

    assert mic_recorder is None, (
        "Mic construction failure must yield mic=None (pinned pre-Task-2.3)"
    )
    assert sys_capture is not None, "Sys must still build when only mic fails"


@patch("scarecrow.capture_factories.segment_system_capture_factory")
@patch("scarecrow.capture_factories.segment_recorder_factory")
def test_build_recorders_for_segment_sys_failure_still_builds_mic(
    mock_recorder_cls, mock_sac_cls, tmp_path: Path
) -> None:
    """Real builder: a sys construction failure must not stop mic from
    building.

    The segment recorder seam is shared with the mic-failure sibling test.
    """
    mock_recorder_cls.return_value = _mock_recorder()
    mock_sac_cls.side_effect = RuntimeError("sys tap unavailable")

    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = tmp_path / "seg2.wav"
    mock_session.audio_sys_path_for_segment.return_value = tmp_path / "seg2_sys.wav"

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._runtime_capture.update_resources(session=mock_session)

    mic_recorder, sys_capture = app._build_recorders_for_segment(
        2, mic_device_id=7, aggregate_sample_rate=48000
    )

    assert mic_recorder is not None, "Mic must still build when only sys fails"
    assert sys_capture is None, "Sys construction failure must yield sys=None"
