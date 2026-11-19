"""Tests for capture owner pause, resume, and paused input switch stream suspend."""

from __future__ import annotations

import time

from scarecrow.native_runtime import (
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    command,
)


class _SuspendableResource(_HeadlessResource):
    """Fake capture resource supporting suspend_stream and resume_stream."""

    def __init__(self, *, alive: bool = True) -> None:
        super().__init__(alive=alive)
        self.suspend_count = 0
        self.resume_stream_count = 0
        self.call_order: list[str] = []
        self.pause_flags: list[tuple[bool, bool]] = []
        self.suspend_error: Exception | None = None
        self.resume_stream_result: bool = True
        self.resume_stream_error: Exception | None = None
        self.pause_called_before_start = False

    def start(self) -> None:
        super().start()
        self.is_alive = True
        self.call_order.append("start")

    def stop(self) -> None:
        super().stop()
        self.call_order.append("stop")

    def pause(self, *, mic: bool = True, far: bool = False, **_kwargs) -> None:
        super().pause(**_kwargs)
        self.pause_flags.append((mic, far))
        self.call_order.append("pause")
        if not self.started:
            self.pause_called_before_start = True

    def resume(self, *, mic: bool = True, far: bool = False, **_kwargs) -> None:
        super().resume(**_kwargs)
        self.call_order.append("resume")

    def suspend_stream(self) -> bool:
        self.suspend_count += 1
        self.call_order.append("suspend_stream")
        if self.suspend_error is not None:
            raise self.suspend_error
        return True

    def resume_stream(self) -> bool:
        self.resume_stream_count += 1
        self.call_order.append("resume_stream")
        if self.resume_stream_error is not None:
            raise self.resume_stream_error
        return self.resume_stream_result

    def drain_buffer(self) -> None:
        pass

    def drain_buffer_with_spans(self):
        return None


class _CountingRecorder(_HeadlessResource):
    """Fake audio recorder tracking start/pause/resume parameters."""

    def __init__(self, *, alive: bool = True) -> None:
        super().__init__(alive=alive)
        self.start_paused_arg: bool | None = None
        self.pause_count = 0
        self.resume_count = 0

    def start(self, *, paused: bool = False) -> None:
        super().start()
        self.start_paused_arg = paused

    def pause(self, **_kwargs) -> None:
        super().pause(**_kwargs)
        self.pause_count += 1

    def resume(self, **_kwargs) -> None:
        super().resume(**_kwargs)
        self.resume_count += 1

    def drain_buffer(self) -> None:
        pass

    def drain_buffer_with_spans(self):
        return None


def _make_owner(
    tmp_path,
    *,
    mic=None,
    aec=None,
    switcher=None,
    device_entries=None,
    sys_audio=False,
):
    session = _HeadlessSession(tmp_path)
    mic_res = mic or _CountingRecorder()
    aec_res = aec if aec is not None else _SuspendableResource()
    batch = _HeadlessBatch()
    entries = device_entries or [
        {"name": "Default Mic", "id": 0, "max_input_channels": 1}
    ]

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic_res,
        sys_capture_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: aec_res,
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: entries,
        input_switcher=switcher,
        sys_audio=sys_audio,
    )
    return owner, session, mic_res, aec_res, batch


def test_done_when_pause_suspend_1_and_resume_stream_count_1_precedes_flags(
    tmp_path,
) -> None:
    """Done-when: After the owner's pause(), the echo-cancelled fake's suspend count

    equals 1; after resume(), its resume-stream count equals 1 and that call
    precedes the flag-clearing resume call.
    """
    owner, _session, _mic, aec, _batch = _make_owner(tmp_path, sys_audio=True)
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    assert runtime.dispatch(command("pause")).ok
    assert aec.suspend_count == 1

    assert runtime.dispatch(command("resume")).ok
    assert aec.resume_stream_count == 1
    # Check that resume_stream preceded resume
    idx_resume_stream = aec.call_order.index("resume_stream")
    idx_resume = aec.call_order.index("resume")
    assert idx_resume_stream < idx_resume


def test_done_when_after_set_muted_for_mic_sys_and_both_suspend_count_0(
    tmp_path,
) -> None:
    """Done-when: After set_muted for mic, for system, and for both, the fake's

    suspend count equals 0.
    """
    owner, _session, _mic, aec, _batch = _make_owner(tmp_path, sys_audio=True)
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    # Mute mic
    assert runtime.dispatch(command("mute", "mute", source="mic", muted=True)).ok
    assert aec.suspend_count == 0

    # Unmute mic
    assert runtime.dispatch(command("mute", "mute", source="mic", muted=False)).ok
    assert aec.suspend_count == 0

    # Mute sys
    assert runtime.dispatch(command("mute", "mute", source="sys", muted=True)).ok
    assert aec.suspend_count == 0

    # Unmute sys
    assert runtime.dispatch(command("mute", "mute", source="sys", muted=False)).ok
    assert aec.suspend_count == 0

    # Mute both
    assert runtime.dispatch(command("mute", "mute", source="mic", muted=True)).ok
    assert runtime.dispatch(command("mute", "mute", source="sys", muted=True)).ok
    assert aec.suspend_count == 0


def test_done_when_with_suspend_stream_raising_owner_pause_returns_and_reports_paused(
    tmp_path,
) -> None:
    """Done-when: With suspend_stream raising, the owner's pause() returns and the

    owner reports paused.
    """
    aec = _SuspendableResource()
    aec.suspend_error = RuntimeError("PortAudio stop exploded")
    owner, _session, _mic, aec, _batch = _make_owner(tmp_path, aec=aec)
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    # pause() should return without raising and owner should report paused
    resp = runtime.dispatch(command("pause"))
    assert resp.ok
    assert owner._paused is True
    assert runtime.state is RuntimeState.PAUSED


def test_done_when_resume_stream_false_dead_warning_and_stt_raw(
    tmp_path,
) -> None:
    """Done-when: With resume_stream returning false on a capture whose is_alive

    is false, the owner's resume() returns, the fake runtime receives one
    warning status containing "did not restart after pause", and _stt_source()
    returns the raw recorder.
    """
    aec = _SuspendableResource(alive=True)
    owner, _session, mic, aec, _batch = _make_owner(tmp_path, aec=aec)
    statuses: list[str] = []
    owner._runtime_status = lambda msg, **kw: (
        statuses.append(msg) if kw.get("warning") else None
    )

    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    assert runtime.dispatch(command("pause")).ok
    assert owner._paused is True

    # Make capture dead and resume_stream fail
    aec.is_alive = False
    aec.resume_stream_result = False

    # resume() returns without raising
    assert runtime.dispatch(command("resume")).ok
    assert owner._paused is False

    # Check fake runtime status
    warning_statuses = [msg for msg in statuses if "did not restart after pause" in msg]
    assert len(warning_statuses) == 1
    assert "did not restart after pause" in warning_statuses[0]

    # _stt_source() returns the raw recorder
    source = owner._stt_source()
    assert source is mic


def test_done_when_after_pause_then_resume_healthy_capture_stt_aec_flush_false(
    tmp_path,
) -> None:
    """Done-when: After pause() then resume() with a healthy fake capture,

    _stt_source() returns the echo-cancelled capture and _pending_raw_flush
    equals false.
    """
    aec = _SuspendableResource(alive=True)
    owner, _session, _mic, aec, _batch = _make_owner(tmp_path, aec=aec)
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    # Initial resolve
    assert owner._stt_source() is aec

    assert runtime.dispatch(command("pause")).ok
    assert runtime.dispatch(command("resume")).ok

    assert owner._stt_source() is aec
    assert owner._pending_raw_flush is False


def test_done_when_after_input_switch_while_paused_replacement_state(
    tmp_path,
    monkeypatch,
) -> None:
    """Done-when: After an input switch while paused, the replacement recorder's

    start received paused=True, its pause count equals 1, the replacement
    capture's pause flags were set before its start, and its suspend count
    equals 1; after the next resume(), the recorder's resume count equals 1.
    """
    from scarecrow import devices

    new_mic = _CountingRecorder()
    new_aec = _SuspendableResource(alive=True)
    original_mic = _CountingRecorder()
    original_aec = _SuspendableResource(alive=True)
    aec_values = iter((original_aec, new_aec))

    monkeypatch.setattr(
        devices,
        "input_device_uid",
        lambda *args: "fake-mic-uid",
    )
    monkeypatch.setattr(
        devices,
        "switch_input_device",
        lambda **_kwargs: (
            original_mic.stop(),
            type("Switch", (), {"mic_recorder": new_mic})(),
        )[-1],
    )
    monkeypatch.setattr(
        devices,
        "start_input_device",
        lambda rec, **kw: (
            rec.start(paused=kw.get("mic_muted", False)),
            rec.pause() if kw.get("mic_muted", False) else None,
            1,
        )[-1],
    )

    session = _HeadlessSession(tmp_path)
    batch = _HeadlessBatch()

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: original_mic,
        aec_factory=lambda **_kwargs: next(aec_values),
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: [
            {"name": "Mic 0", "id": 0, "max_input_channels": 1},
            {"name": "Mic 1", "id": 1, "max_input_channels": 1},
        ],
        sys_audio=False,
    )

    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    # Pause owner
    assert runtime.dispatch(command("pause")).ok
    assert owner._paused is True

    # Perform switch via runtime command while paused
    resp = runtime.dispatch(command("switch_input", "switch-1", device_id=1))
    assert resp.ok
    assert owner.audio_recorder is new_mic
    assert owner.aec_capture is new_aec

    assert new_mic.start_paused_arg is True
    assert new_mic.pause_count == 1
    assert new_aec.pause_called_before_start is True
    assert new_aec.suspend_count == 1

    # Next resume
    assert runtime.dispatch(command("resume")).ok
    assert new_mic.resume_count == 1


def test_done_when_paused_switch_callback_true_stt_returns_replacement_and_flush_false(
    tmp_path,
    monkeypatch,
) -> None:
    """Done-when: After an input switch while paused whose replacement capture

    reports has_received_callback true, the first _stt_source() after resume()
    returns the replacement capture and _pending_raw_flush equals false.

    The fake reports the callback as already received. A real capture reports
    it false after Resume until its first callback (hardware, 2026-11-19), and
    the owner reads the raw microphone until then.
    """
    from scarecrow import devices

    new_mic = _CountingRecorder()
    new_aec = _SuspendableResource(alive=True)
    new_aec.has_received_callback = True
    original_mic = _CountingRecorder()
    original_aec = _SuspendableResource(alive=True)
    aec_values = iter((original_aec, new_aec))

    monkeypatch.setattr(
        devices,
        "input_device_uid",
        lambda *args: "fake-mic-uid",
    )
    monkeypatch.setattr(
        devices,
        "switch_input_device",
        lambda **_kwargs: (
            original_mic.stop(),
            type("Switch", (), {"mic_recorder": new_mic})(),
        )[-1],
    )
    monkeypatch.setattr(
        devices,
        "start_input_device",
        lambda rec, **kw: 1,
    )

    session = _HeadlessSession(tmp_path)
    batch = _HeadlessBatch()

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: original_mic,
        aec_factory=lambda **_kwargs: next(aec_values),
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: [
            {"name": "Mic 0", "id": 0, "max_input_channels": 1},
            {"name": "Mic 1", "id": 1, "max_input_channels": 1},
        ],
        sys_audio=False,
    )

    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    # Start source resolves old AEC
    assert owner._stt_source() is original_aec

    # Pause owner
    assert runtime.dispatch(command("pause")).ok

    # Perform switch while paused
    resp = runtime.dispatch(command("switch_input", "switch-1", device_id=1))
    assert resp.ok
    assert owner.audio_recorder is new_mic
    assert owner.aec_capture is new_aec

    assert runtime.dispatch(command("resume")).ok

    first_source = owner._stt_source()
    assert first_source is new_aec
    assert owner._pending_raw_flush is False


def test_done_when_replacement_never_reports_callback_returns_within_2s_suspend_1(
    tmp_path,
    monkeypatch,
) -> None:
    """Done-when: With a replacement capture that never reports a callback, the

    paused switch returns within 2 s and the capture's suspend count equals 1.
    """
    from scarecrow import devices

    new_mic = _CountingRecorder()
    new_aec = _SuspendableResource(alive=True)
    new_aec.has_received_callback = False  # never receives callback
    original_mic = _CountingRecorder()
    original_aec = _SuspendableResource(alive=True)
    aec_values = iter((original_aec, new_aec))

    monkeypatch.setattr(
        devices,
        "input_device_uid",
        lambda *args: "fake-mic-uid",
    )
    monkeypatch.setattr(
        devices,
        "switch_input_device",
        lambda **_kwargs: (
            original_mic.stop(),
            type("Switch", (), {"mic_recorder": new_mic})(),
        )[-1],
    )
    monkeypatch.setattr(
        devices,
        "start_input_device",
        lambda rec, **kw: 1,
    )

    session = _HeadlessSession(tmp_path)
    batch = _HeadlessBatch()

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: original_mic,
        aec_factory=lambda **_kwargs: next(aec_values),
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: [
            {"name": "Mic 0", "id": 0, "max_input_channels": 1},
            {"name": "Mic 1", "id": 1, "max_input_channels": 1},
        ],
        sys_audio=False,
    )

    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("pause")).ok

    t0 = time.monotonic()
    resp = runtime.dispatch(command("switch_input", "switch-1", device_id=1))
    duration = time.monotonic() - t0

    assert resp.ok
    assert duration < 2.0
    assert new_aec.suspend_count == 1


def test_done_when_after_failed_input_switch_while_paused_restored_capture_suspend_1(
    tmp_path,
    monkeypatch,
) -> None:
    """Done-when: After a failed input switch while paused, the restored capture's

    suspend count equals 1.
    """
    from scarecrow import devices

    new_mic = _CountingRecorder()
    new_aec = _SuspendableResource(alive=True)
    original_mic = _CountingRecorder()
    original_aec = _SuspendableResource(alive=True)
    aec_values = iter((original_aec, new_aec))

    monkeypatch.setattr(
        devices,
        "input_device_uid",
        lambda *args: "fake-mic-uid",
    )
    monkeypatch.setattr(
        devices,
        "switch_input_device",
        lambda **_kwargs: (
            original_mic.stop(),
            type("Switch", (), {"mic_recorder": new_mic})(),
        )[-1],
    )
    monkeypatch.setattr(
        devices,
        "start_input_device",
        lambda rec, **kw: (_ for _ in ()).throw(RuntimeError("device open failed")),
    )

    session = _HeadlessSession(tmp_path)
    batch = _HeadlessBatch()

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: original_mic,
        aec_factory=lambda **_kwargs: next(aec_values),
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: [
            {"name": "Mic 0", "id": 0, "max_input_channels": 1},
            {"name": "Mic 1", "id": 1, "max_input_channels": 1},
        ],
        sys_audio=False,
    )

    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("pause")).ok

    # Before switch rollback, original_aec was suspended by the owner's pause()
    # Reset original_aec's suspend_count so we only measure the restore path
    original_aec.suspend_count = 0

    resp = runtime.dispatch(command("switch_input", "switch-1", device_id=1))
    assert not resp.ok

    # Restored capture should have been suspended because owner was paused
    assert original_aec.suspend_count == 1


def test_done_when_resource_lacking_suspend_and_resume_owner_pause_and_resume_return(
    tmp_path,
) -> None:
    """Done-when: With a resource lacking suspend_stream and resume_stream, the

    owner's pause() and resume() return.
    """
    # Plain _HeadlessResource lacks suspend_stream and resume_stream
    aec = _HeadlessResource(alive=True)
    assert not hasattr(aec, "suspend_stream")
    assert not hasattr(aec, "resume_stream")

    owner, _session, _mic, aec, _batch = _make_owner(tmp_path, aec=aec)
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    resp_pause = runtime.dispatch(command("pause"))
    assert resp_pause.ok
    assert owner._paused is True

    resp_resume = runtime.dispatch(command("resume"))
    assert resp_resume.ok
    assert owner._paused is False


def test_resume_leaves_aec_stream_suspended_when_raw_mic_fails_first(
    tmp_path,
) -> None:
    """A raw mic that fails to resume leaves the echo-cancelled stream stopped.

    The raw mic resumes first, so a failure there never restarts the stream
    Pause suspended and the microphone is not reopened behind a failed Resume.
    """
    aec = _SuspendableResource()
    mic = _CountingRecorder()

    def _failing_resume(**_kwargs) -> None:
        raise RuntimeError("device open failed")

    mic.resume = _failing_resume
    owner, _session, _mic, _aec, _batch = _make_owner(tmp_path, mic=mic, aec=aec)
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("pause")).ok

    assert not runtime.dispatch(command("resume")).ok
    assert aec.suspend_count == 1
    assert aec.resume_stream_count == 0
    assert "resume" not in aec.call_order
