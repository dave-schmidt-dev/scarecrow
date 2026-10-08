"""Dead-AEC detection, tiered restart/replacement, and flap-cap backoff."""

from __future__ import annotations

import time

from scarecrow.aec_recovery import (
    FLAP_ABANDON_WARNING,
    MAX_RECOVERY_ATTEMPTS,
    UNAVAILABLE_WARNING,
)
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    _unit_capture_factories,
    command,
)


class _RestartSensitiveAEC(_HeadlessResource):
    def __init__(self) -> None:
        super().__init__(alive=False)
        self.restart_count = 0

    def restart_stream(self) -> None:
        self.restart_count += 1


def _warmed_up_dead_aec_owner(tmp_path):
    """Owner whose AEC is past its warm-up and delivering nothing."""
    session = _HeadlessSession(tmp_path)
    raw_mic = _HeadlessResource()
    aec = _RestartSensitiveAEC()
    owner = ScarecrowHeadlessCaptureOwner(
        factories=_unit_capture_factories(),
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: raw_mic,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    owner._started_at = time.monotonic() - owner._WARMUP_SECONDS - 0.1
    # AEC warmup is measured from its own start so a resumed or switched
    # capture gets a fresh cold-start allowance.
    owner._aec_liveness_started_at = owner._started_at
    return owner, runtime, raw_mic, aec


def _age_dead_aec(owner) -> None:
    """Advance past both gates a real session crosses by simply waiting.

    Tier 1 re-stamps the warm-up clock on every restart (that is the point),
    so a test that only clears the entry backoff sees exactly one restart and
    would pass a give-up assertion for the wrong reason.
    """
    owner._aec_policy.last_recovery_time = 0.0
    owner._aec_liveness_started_at = time.monotonic() - owner._WARMUP_SECONDS - 0.1


def test_dead_aec_restarts_in_place_before_degrading(tmp_path) -> None:
    """TASKS.md row 0a: the native owner used to give up on the FIRST dead
    observation, making the Mac app strictly worse than the TUI on the same
    hardware. Tier 1 must reopen the existing stream instead."""
    owner, runtime, raw_mic, aec = _warmed_up_dead_aec_owner(tmp_path)

    assert owner.recover_aec_if_dead() is True
    assert aec.restart_count == 1
    # STT stays on the durable raw archive while the AEC is not delivering.
    assert owner._stt_source() is raw_mic
    assert raw_mic.started and not raw_mic.stopped
    messages = [
        event.payload["message"]
        for event in runtime.drain_events()
        if event.name is EventName.WARNING
    ]
    assert "Echo cancellation dropped — recovering cleaned mic" in messages
    assert "AEC unavailable; continuing with raw mic" not in messages


def test_dead_aec_warns_once_per_episode_not_once_per_tick(tmp_path) -> None:
    owner, runtime, _raw_mic, _aec = _warmed_up_dead_aec_owner(tmp_path)
    for _ in range(2):
        _age_dead_aec(owner)
        owner.recover_aec_if_dead()
    messages = [
        event.payload["message"]
        for event in runtime.drain_events()
        if event.name is EventName.WARNING
    ]
    assert messages.count("Echo cancellation dropped — recovering cleaned mic") == 1


def test_dead_aec_stops_restarting_after_the_flap_cap(tmp_path) -> None:
    """The 2026-07-23 BT-switch storm: a capture that keeps dying seconds
    after each restart must stop churning the shared aggregate."""
    owner, runtime, _raw_mic, aec = _warmed_up_dead_aec_owner(tmp_path)
    for _ in range(MAX_RECOVERY_ATTEMPTS + 1):
        _age_dead_aec(owner)
        owner.recover_aec_if_dead()

    assert aec.restart_count == MAX_RECOVERY_ATTEMPTS
    assert owner._aec_policy.abandoned is True
    messages = [
        event.payload["message"]
        for event in runtime.drain_events()
        if event.name is EventName.WARNING
    ]
    assert FLAP_ABANDON_WARNING in messages

    # Latched: further ticks are silent no-ops for the rest of the session.
    _age_dead_aec(owner)
    assert owner.recover_aec_if_dead() is False
    assert aec.restart_count == MAX_RECOVERY_ATTEMPTS


def test_aec_recovery_backoff_rate_limits_restarts(tmp_path) -> None:
    owner, _runtime, _raw_mic, aec = _warmed_up_dead_aec_owner(tmp_path)
    assert owner.recover_aec_if_dead() is True
    # Same tick window: the entry backoff must swallow the second attempt.
    assert owner.recover_aec_if_dead() is False
    assert aec.restart_count == 1


def test_aec_recovery_is_a_noop_while_muted_or_paused(tmp_path) -> None:
    owner, _runtime, _raw_mic, aec = _warmed_up_dead_aec_owner(tmp_path)
    owner._mic_muted = True
    assert owner.recover_aec_if_dead() is False
    owner._mic_muted = False
    owner._paused = True
    assert owner.recover_aec_if_dead() is False
    assert aec.restart_count == 0


def test_tier1_restart_rearms_the_warmup_clock(tmp_path) -> None:
    """Otherwise the next tick judges the reopened stream against the dead
    instance's age and restarts it again immediately."""
    owner, _runtime, _raw_mic, _aec = _warmed_up_dead_aec_owner(tmp_path)
    before = owner._aec_liveness_started_at
    assert owner.recover_aec_if_dead() is True
    assert owner._aec_liveness_started_at > before

    owner._aec_policy.last_recovery_time = 0.0
    assert owner.recover_aec_if_dead() is False, "fresh stream is still warming up"


def test_absent_aec_replaces_the_instance_on_the_existing_handle(tmp_path) -> None:
    """Tier 2 must transfer the live aggregate handle, never build a second
    aggregate while the raw recorder is open (reverted 8ea48bd/c1b65b3)."""
    session = _HeadlessSession(tmp_path)
    raw_mic = _HeadlessResource()
    handle = object()
    built: list[object] = []

    class _DetachableAEC(_HeadlessResource):
        def __init__(self) -> None:
            super().__init__(alive=True)
            self.detached = False

        def detach_mic_tap_handle(self):
            self.detached = True
            return handle

    def _factory(**kwargs):
        capture = _DetachableAEC()
        built.append(kwargs.get("mic_tap_handle"))
        return capture

    owner = ScarecrowHeadlessCaptureOwner(
        factories=_unit_capture_factories(),
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: raw_mic,
        aec_factory=_factory,
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    original = owner._aec_capture
    owner._started_at = time.monotonic() - owner._WARMUP_SECONDS - 0.1
    owner._aec_liveness_started_at = owner._started_at

    assert owner._aec_tier2_replace() is True
    assert original.detached is True
    assert built[-1] is handle, "the replacement reused the live handle"
    assert owner._aec_capture is not original
    assert owner.current_operation_token is None
    assert raw_mic.started and not raw_mic.stopped, "raw-mic fallback survived tier 2"


def test_tier2_with_no_handle_abandons_with_the_unavailable_message(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)

    class _HandlelessAEC(_HeadlessResource):
        def detach_mic_tap_handle(self):
            return None

    owner = ScarecrowHeadlessCaptureOwner(
        factories=_unit_capture_factories(),
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HandlelessAEC(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    assert owner._aec_tier2_replace() is False
    assert owner._aec_policy.abandoned is True
    assert owner.current_operation_token is None
    messages = [
        event.payload["message"]
        for event in runtime.drain_events()
        if event.name is EventName.WARNING
    ]
    assert UNAVAILABLE_WARNING in messages


def test_a_transient_tier2_failure_does_not_abandon_the_session(tmp_path) -> None:
    """A rebuild that raises must stay retryable.

    Abandoning on the first transient failure makes MAX_REBUILD_ATTEMPTS
    unreachable and reproduces the single-shot degrade this row replaced.
    """
    session = _HeadlessSession(tmp_path)

    class _ExplodingAEC(_HeadlessResource):
        def detach_mic_tap_handle(self):
            raise OSError("device busy")

    owner = ScarecrowHeadlessCaptureOwner(
        factories=_unit_capture_factories(),
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _ExplodingAEC(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    assert owner._aec_tier2_replace() is False
    assert owner._aec_policy.abandoned is False, "a retryable failure gave up"
    assert owner.current_operation_token is None
    messages = [
        event.payload["message"]
        for event in runtime.drain_events()
        if event.name is EventName.WARNING
    ]
    assert UNAVAILABLE_WARNING not in messages


def test_a_replacement_that_opens_dead_stays_retryable(tmp_path) -> None:
    """A fresh instance that starts but never goes alive is transient too."""
    session = _HeadlessSession(tmp_path)
    handle = object()

    class _DeadOnArrivalAEC(_HeadlessResource):
        def __init__(self, alive: bool) -> None:
            super().__init__(alive=alive)

        def detach_mic_tap_handle(self):
            return handle

    dead = _DeadOnArrivalAEC(False)
    captures = [_DeadOnArrivalAEC(True), dead]

    owner = ScarecrowHeadlessCaptureOwner(
        factories=_unit_capture_factories(),
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: captures.pop(0),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    assert owner._aec_tier2_replace() is False
    assert dead.stopped is True, "the replacement branch under test never ran"
    assert owner._aec_policy.abandoned is False
    assert owner.current_operation_token is None


def test_new_session_clears_a_previous_sessions_abandon_latch(tmp_path) -> None:
    owner, runtime, _raw_mic, _aec = _warmed_up_dead_aec_owner(tmp_path)
    owner._aec_policy.abandoned = True
    owner.stop()

    def start_new_session(_token):
        assert owner.reset_terminal_latch_for_new_session()
        return owner.start({})

    outcome = runtime.dispatch_capture_operation(
        OperationKind.START,
        start_new_session,
        operation_id="new-session-after-abandon",
    ).wait(1)
    assert outcome.ok and outcome.result is not None, outcome.error
    assert owner._aec_policy.abandoned is False
