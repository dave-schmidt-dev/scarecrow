"""Rotation interaction with pause/drain and discard/commit-failure paths."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeErrorCode,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    _rotating_owner,
    _unit_capture_factories,
    command,
)
from tests.helpers import timeout_scale, wait_until

# Success-path waits only need to be finite: they return as soon as the event
# fires, so a loaded host cannot turn a slow thread start into a failure.
_WAIT = 10.0 * timeout_scale()


class _BlockingPauseBatch(_HeadlessBatch):
    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.fail = fail
        self.pause_args: list[tuple[object, object, int]] = []

    def pause_drain(self, mic, system, elapsed) -> None:
        self.calls.append("pause-drain")
        self.pause_args.append((mic, system, elapsed))
        self.entered.set()
        assert self.release.wait(_WAIT)
        self.finished.set()
        if self.fail:
            raise RuntimeError("pause drain failed")


def test_pause_during_rotation_is_refused_so_replacements_never_run_unpaused(
    tmp_path,
) -> None:
    """Regression: pause() had no rebuild guard, so a pause landing inside the
    rotation's flush wait returned ok and flipped the UI to Paused while the
    rotation then committed fresh, running recorders — capture continued
    silently. The TUI refuses pause/resume during rotation (INV-3); so must
    the native owner."""
    fixture = _rotating_owner(tmp_path)
    fixture.batch.both_done_result = False
    assert fixture.runtime.dispatch(command("start")).ok

    poll_thread = threading.Thread(target=lambda: fixture.owner.poll(elapsed=30))
    poll_thread.start()
    wait_until(
        lambda: fixture.batch.boundary_drain_calls,
        _WAIT,
        message="rotation boundary drain",
    )

    paused = fixture.runtime.dispatch(command("pause", "pause-mid-rotation"))
    assert not paused.ok
    assert paused.error_code is RuntimeErrorCode.BUSY
    # Typed refusal, not a capture failure: the coordinator must stay RECORDING
    # rather than dropping into ERROR.
    assert fixture.runtime.state is RuntimeState.RECORDING
    assert fixture.owner._paused is False

    fixture.batch.both_done_result = True
    poll_thread.join(_WAIT)
    assert not poll_thread.is_alive()
    assert fixture.owner._segment == 2
    replacement_mic = fixture.mic_factory.made[1]
    replacement_sys = fixture.sys_factory.made[1]
    assert not replacement_mic.paused and not replacement_sys.paused

    # Once the boundary has committed, pause applies to the live replacements.
    assert fixture.runtime.dispatch(command("pause", "pause-after")).ok
    assert fixture.runtime.state is RuntimeState.PAUSED
    assert replacement_mic.paused and replacement_sys.paused


def test_pause_returns_after_hardware_pauses_while_drain_is_blocked(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    aec = _HeadlessResource()
    batch = _BlockingPauseBatch()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: batch,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    result = runtime.dispatch(command("pause", "pause-now"))

    assert result.ok
    assert result.state is RuntimeState.PAUSED
    assert batch.entered.wait(_WAIT)
    assert not batch.finished.is_set()
    assert mic.paused and system.paused and aec.paused
    assert batch.pause_args == [(aec, system, owner._elapsed)]

    batch.release.set()
    owner._pause_drain_thread.join(_WAIT)
    assert batch.finished.is_set()


@pytest.mark.parametrize("next_command", ["resume", "stop", "discard"])
def test_lifecycle_commands_wait_for_the_pause_drain(tmp_path, next_command) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    aec = _HeadlessResource()
    batch = _BlockingPauseBatch()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: batch,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("pause", "pause-first")).ok
    assert batch.entered.wait(_WAIT)

    result: list = []
    command_thread = threading.Thread(
        target=lambda: result.append(
            runtime.dispatch(command(next_command, f"{next_command}-after-pause"))
        )
    )
    command_thread.start()
    command_thread.join(0.05)

    assert command_thread.is_alive()
    assert mic.paused and system.paused and aec.paused
    assert not mic.stopped and not system.stopped and not aec.stopped
    assert session.session_dir.exists()

    batch.release.set()
    command_thread.join(_WAIT)
    assert not command_thread.is_alive()
    assert result[0].ok
    if next_command == "resume":
        assert runtime.state is RuntimeState.RECORDING
        assert not mic.paused and not system.paused and not aec.paused
    elif next_command == "stop":
        assert runtime.state is RuntimeState.PROCESSING
        assert mic.stopped and system.stopped and aec.stopped
    else:
        assert runtime.state is RuntimeState.DISCARDED
        assert mic.stopped and system.stopped and aec.stopped
        assert not session.session_dir.exists()


def test_pause_drain_failure_is_surfaced_without_leaving_paused(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    aec = _HeadlessResource()
    batch = _BlockingPauseBatch(fail=True)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: batch,
    )
    events = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)
    assert runtime.dispatch(command("start")).ok

    result = runtime.dispatch(command("pause", "pause-fails"))
    assert result.ok
    assert batch.entered.wait(_WAIT)
    batch.release.set()
    owner._pause_drain_thread.join(_WAIT)

    assert runtime.state is RuntimeState.PAUSED
    assert owner._paused is True
    assert mic.paused and system.paused and aec.paused
    assert any(
        event.name is EventName.ERROR
        and event.payload.get("message")
        == "Pause transcript drain failed: pause drain failed"
        for event in events
    )

    resume = runtime.dispatch(command("resume", "resume-after-failed-drain"))

    assert not resume.ok
    assert resume.error_code is RuntimeErrorCode.CAPTURE_FAILURE
    assert runtime.state is RuntimeState.PAUSED
    assert owner._paused is True
    assert mic.paused and system.paused and aec.paused


def test_discard_during_rotation_never_renames_an_active_writer(
    tmp_path, monkeypatch
) -> None:
    """Regression: discard() bypassed the capture operation owner. It tore down
    sources and renamed the session directory to .discarded while a rotation
    still held the recorders and was about to build replacements into that same
    directory, so the move could land on top of a live writer."""
    fixture = _rotating_owner(tmp_path)
    fixture.batch.both_done_result = False
    entered_flush = threading.Event()
    blocked_both_done = fixture.batch.both_done

    def both_done() -> bool:
        entered_flush.set()
        return blocked_both_done()

    fixture.batch.both_done = both_done

    observed: dict[str, object] = {}
    real_rename = Path.rename

    def observing_rename(self, target):
        observed["active_token"] = fixture.runtime.lifecycle.active is not None
        observed["live"] = [
            resource
            for resource in fixture.mic_factory.made + fixture.sys_factory.made
            if resource.started and not resource.stopped
        ]
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", observing_rename)
    assert fixture.runtime.dispatch(command("start")).ok

    poll_thread = threading.Thread(target=lambda: fixture.owner.poll(elapsed=30))
    poll_thread.start()
    assert entered_flush.wait(_WAIT)

    assert fixture.runtime.dispatch(command("discard", "discard-mid-rotation")).ok
    poll_thread.join(_WAIT)
    assert not poll_thread.is_alive()

    assert fixture.runtime.dispatch(command("discard", "discard-after-rotation")).ok

    # The rename is the destructive step: no rotation may still own the
    # recorders and no writer may still be open when the directory moves.
    assert observed["active_token"] is True
    assert observed["live"] == []
    built = fixture.mic_factory.made + fixture.sys_factory.made
    assert len(built) >= 2
    assert all(resource.stopped for resource in built)
    assert fixture.owner._segment == 1
    assert not (tmp_path / "session").exists()
    assert (tmp_path / ".discarded" / "session").exists()


def test_blocked_rotation_flush_still_reports_progress_and_meters(tmp_path) -> None:
    """Regression: poll() ran the whole rotation while holding the capture
    operation lock, so a flush that waited the full ten seconds emitted no
    meter and no status at all — the surface looked frozen (INV-1)."""
    fixture = _rotating_owner(tmp_path)
    blocked_polls = [3]

    def both_done() -> bool:
        fixture.batch.calls.append("both-done")
        if blocked_polls[0] > 0:
            blocked_polls[0] -= 1
            return False
        return True

    fixture.batch.both_done = both_done
    assert fixture.runtime.dispatch(command("start")).ok

    meter_busy: list[bool] = []
    status_busy: list[tuple[str, bool]] = []
    real_emit_meter = fixture.runtime.emit_meter
    real_emit_status = fixture.runtime.emit_status

    def emit_meter(*args, **kwargs):
        meter_busy.append(fixture.runtime.lifecycle.active is not None)
        return real_emit_meter(*args, **kwargs)

    def emit_status(message, **kwargs):
        status_busy.append((str(message), fixture.runtime.lifecycle.active is not None))
        return real_emit_status(message, **kwargs)

    fixture.runtime.emit_meter = emit_meter
    fixture.runtime.emit_status = emit_status

    fixture.owner.poll(elapsed=30)

    assert fixture.owner._segment == 2
    assert any(meter_busy), "no meter was emitted while the flush was blocked"
    during_flush = [
        message
        for message, busy in status_busy
        if busy
        and "Segment 2" not in message
        and message != "rotation operation admitted"
    ]
    # Bounded: one progress notice for the blocked flush, not one per poll.
    assert during_flush == ["Finishing segment 1"]
    warnings = [event for event in fixture.events if event.name is EventName.WARNING]
    assert warnings == []


def test_rotation_stops_replacements_when_the_commit_step_fails(tmp_path) -> None:
    """Regression: only the stale-generation branch stopped the recorders it
    built. An exception raised after the build — a session boundary write
    against a directory a concurrent discard had already moved — left both
    replacement writers running and unreferenced."""
    fixture = _rotating_owner(tmp_path)

    def failing_boundary(_segment: int, _elapsed: int) -> None:
        raise OSError("session directory moved")

    fixture.session.write_segment_boundary = failing_boundary
    assert fixture.runtime.dispatch(command("start")).ok

    fixture.owner.poll(elapsed=30)

    assert len(fixture.mic_factory.made) == 2
    assert len(fixture.sys_factory.made) == 2
    assert fixture.mic_factory.made[1].stopped
    assert fixture.sys_factory.made[1].stopped
    assert fixture.owner.audio_recorder is fixture.mic_factory.made[0]
    assert fixture.owner.sys_capture is fixture.sys_factory.made[0]
    assert fixture.owner._segment == 1
    assert fixture.session.boundaries == []
    assert fixture.owner.current_operation_token is None
    warnings = [event for event in fixture.events if event.name is EventName.WARNING]
    assert [event.payload["message"] for event in warnings] == [
        "Segment rotation failed"
    ]


def test_late_transcript_never_attaches_to_a_superseded_session(tmp_path) -> None:
    """Task 1.7 / contract §3.4.

    The owner outlives every session it opens, so a transcript that lands
    after a session ended must not be written into whichever session happens
    to be current. Binding the callback to the session that was live when the
    coordinator was built makes that structurally impossible; reading
    ``self._session`` at callback time would silently mis-file it.
    """
    sessions: list[_HeadlessSession] = []

    def _make_session(**_kwargs):
        root = tmp_path / f"run-{len(sessions)}"
        root.mkdir()
        session = _HeadlessSession(root)
        sessions.append(session)
        return session

    owner = ScarecrowHeadlessCaptureOwner(
        factories=_unit_capture_factories(),
        transcriber=_HeadlessTranscriber(),
        session_factory=_make_session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    # This unit targets session binding. Internal admitted operations keep
    # hardware authority real without adding a postprocessing decision fixture.
    runtime = RuntimeCoordinator(capture=owner)
    first_start = runtime.dispatch_capture_operation(
        OperationKind.START,
        lambda _token: owner.start({"surface": "native"}),
        operation_id="session-binding-first-start",
    ).wait(_WAIT)
    assert first_start.ok, first_start.error
    first = sessions[0]
    owner.stop()

    def start_second_session(_token):
        assert owner.reset_terminal_latch_for_new_session()
        return owner.start({"surface": "native"})

    second_start = runtime.dispatch_capture_operation(
        OperationKind.START,
        start_second_session,
        operation_id="session-binding-second-start",
    ).wait(_WAIT)
    assert second_start.ok, second_start.error
    second = sessions[1]
    assert first is not second

    # A worker from session one finally returns.
    owner._on_batch_transcript(
        "late words", 5, include_ui=False, source="mic", session=first
    )

    assert not any(event.get("type") == "transcript" for event in second.events), (
        "a superseded session's transcript was written into the live one"
    )
    # The live session still accepts its own results.
    owner._on_batch_transcript(
        "live words", 6, include_ui=False, source="mic", session=second
    )
    assert [e["text"] for e in second.events if e.get("type") == "transcript"] == [
        "live words"
    ]
