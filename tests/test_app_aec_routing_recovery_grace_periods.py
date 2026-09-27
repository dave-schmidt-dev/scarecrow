"""
_recover_aec_if_dead's grace-period and settling edge cases: deferred/still-runs-when-
unsettled, persistent-failure warn-once, cold-start grace, masked/stale stuck-capture
recovery, and the tick-driven recovery entry point.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

from scarecrow import (
    capture,
    capture_aec,
)
from scarecrow.app import ScarecrowApp
from tests._app_aec_routing_support import _mock_aec, _prime_dead_aec_app
from tests.helpers import (
    _app,
    _install_sync_teardown,
)


async def test_recover_aec_if_dead_tier2_deferred_when_raw_recorder_unsettled() -> None:
    """THE CRITICAL NEGATIVE CONTROL for the 2026-07-22 regression.

    Reproduces the exact confirmed feedback-loop precondition: tier 2 (the
    disruptive aggregate replacement) is about to run (aec is None — tier 1
    unavailable) at the SAME moment the raw recorder's own stream also looks
    stale enough that ``_check_device_loss`` would independently restart it
    on the SAME physical mic this aggregate shares. Without this guard, tier 2
    would replace the AEC right then — the exact churn that disrupted
    the raw recorder's stream and re-killed the freshly-rebuilt AEC capture in
    the reverted fix, a self-sustaining loop (continuous warning storm,
    near-total transcription outage) confirmed by owner hardware re-test.

    With the guard, tier 2 must be deferred (skipped) for this tick — no
    replacement, no aggregate churn, no race with the raw recorder's own
    watchdog. A later tick, once the raw recorder has settled again, retries.
    """
    with patch("scarecrow.capture_factories.fresh_aec_factory") as mock_aec_cls:
        async with _app().run_test() as pilot:
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            await pilot.pause()

            _prime_dead_aec_app(app)
            app._runtime_capture.update_resources(
                aec=None
            )  # tier 1 unavailable -> would reach tier 2
            # Past the 10s session cold-start grace, so the fixed 3.0s
            # _DEVICE_LOSS_THRESHOLD (not the widened 10s one) governs both
            # this check and the raw recorder's own _check_device_loss.
            app._elapsed = 15
            # The raw recorder's stream also looks stale enough that its own
            # watchdog would restart it around now.
            app._runtime_capture.resource_view.mic.seconds_since_last_callback = 3.5
            _install_sync_teardown(app)

            capture_aec.recover_aec_if_dead(app)

            mock_aec_cls.assert_not_called()
            assert app._runtime_capture.resource_view.aec is None
            assert app._capture_busy is False


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_tier1_still_runs_when_raw_recorder_unsettled(
    mock_aec_cls,
) -> None:
    """Companion to the critical negative control above: tier 1 is safe to
    run even while the raw recorder's stream also looks unsettled, because it
    never touches the shared aggregate — only tier 2's AEC replacement needs
    to be deferred in that situation."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._elapsed = 15
        app._runtime_capture.resource_view.mic.seconds_since_last_callback = 3.5
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        dead_aec.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is dead_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_warns_once_across_persistent_failure(
    mock_aec_cls,
) -> None:
    """A persistently-dead aggregate must warn once per failure episode, not
    once per retry — and only a later tick observing REAL liveness (is_alive
    AND has_received_callback) clears the latch."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)
        app._warn_transcript = MagicMock()

        capture_aec.recover_aec_if_dead(app)
        assert app._warn_transcript.call_count == 1
        assert app._aec_policy.recovery_failing is True
        assert dead_aec.restart_stream.call_count == 1

        # Second attempt, a LATER tick: both the entry backoff AND this
        # instance's own warm-up grace (reset by tier 1's restart_stream()
        # above -- a fresh restart gets a fresh warm-up window, same as any
        # other (re)start) have elapsed. Still dead -> must NOT re-warn.
        app._aec_policy.last_recovery_time = 0.0
        app._aec_started_at = time.monotonic() - 20.0
        capture_aec.recover_aec_if_dead(app)
        assert dead_aec.restart_stream.call_count == 2
        assert app._warn_transcript.call_count == 1

        # Recovery actually lands and HOLDS: the capture stays alive past
        # _RECOVERY_STABLE_SECONDS (a sustained recovery, not a brief flap),
        # so the warn-once latch clears. A brief revival would NOT clear it —
        # see test_recover_aec_if_dead_gives_up_when_tier1_flaps.
        dead_aec.is_alive = True
        dead_aec.has_received_callback = True
        app._aec_policy.alive_since = time.monotonic() - (
            app._RECOVERY_STABLE_SECONDS + 1.0
        )
        capture_aec.recover_aec_if_dead(app)
        assert app._aec_policy.recovery_failing is False

        # New episode: dead again -> warns again (latch was cleared above).
        # Grace must be past again too (same reasoning as above).
        dead_aec.is_alive = False
        app._aec_policy.last_recovery_time = 0.0
        app._aec_started_at = time.monotonic() - 20.0
        capture_aec.recover_aec_if_dead(app)
        assert app._warn_transcript.call_count == 2


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_no_recovery_within_cold_start_grace(
    mock_aec_cls,
) -> None:
    """A capture that looks alive (is_alive True) but has never produced a
    callback yet is a normal cold start within the grace window — must not
    be touched."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        warming_up = _mock_aec(is_alive=True, has_received_callback=False)
        app._runtime_capture.update_resources(aec=warming_up)
        app._aec_started_at = time.monotonic()  # just started
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        warming_up.restart_stream.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is warming_up


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_treats_silent_start_as_idle_with_live_raw_mic(
    mock_aec_cls,
) -> None:
    """A silent tap is idle, not dead, when the physical mic is healthy.

    The AEC's ``seconds_since_last_callback`` 0.0 sentinel makes
    ``is_alive`` look fresh before the first far-end callback. At the 10s
    warm-up boundary that used to trigger a spurious tier-1 restart even
    though the raw mic was already delivering callbacks.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        idle_aec = _mock_aec(is_alive=True, has_received_callback=False)
        app._runtime_capture.update_resources(aec=idle_aec)
        app._elapsed = 15
        app._aec_started_at = time.monotonic() - 15.0
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        idle_aec.restart_stream.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._aec_policy.recovery_failing is False


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_recovers_masked_stuck_capture_past_grace(
    mock_aec_cls,
) -> None:
    """The masked-liveness case: is_alive reads True purely because
    seconds_since_last_callback's 0.0 sentinel never went stale (zero
    callbacks ever) -- once the cold-start grace has elapsed with STILL no
    callback, this must be treated as dead and recovered, not left alone
    forever."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        stuck = _mock_aec(is_alive=True, has_received_callback=False)
        app._runtime_capture.update_resources(aec=stuck)
        # The raw mic is also unproven, so the healthy-sibling idle guard must
        # not mask recovery of a genuinely dead-from-birth capture.
        app._runtime_capture.resource_view.mic.has_received_callback = False
        app._elapsed = 15  # past the session cold-start window
        # Past the per-instance warm-up grace (not merely the 3s loss
        # threshold); this remains a recovery assertion after anchoring the
        # grace to each capture's own start clock.
        app._aec_started_at = time.monotonic() - 15.0
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        stuck.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_no_recovery_when_stale_within_warm_up_grace(
    mock_aec_cls,
) -> None:
    """Regression (bug-hunter finding, medium-high severity): the cold-start
    grace was ASYMMETRIC. It only applied inside the ``if aec.is_alive:``
    branch, so a capture that WAS alive (received a real callback) and then
    went stale -- ``is_alive`` reading False, the FAR more common
    one-callback-then-stall warm-up pattern that trips
    ``EchoCancelledCapture``'s own fixed ``STALENESS_THRESHOLD_SECONDS``
    (which has no cold-start widening) -- skipped the grace entirely and was
    recovered almost immediately (first call has ``_last_aec_recovery_time
    == 0.0``, so even the 3.0s entry backoff doesn't block it).

    ``_check_device_loss`` already documents and tolerates this exact
    pattern for the raw recorder for the first 10s of a session ("CoreAudio/
    Bluetooth mics can yield one callback then stall for seconds while
    warming up"). Without this fix, the AEC path would fire tier 1 within
    ~2s of a completely normal warm-up, resetting the capture's own warm-up
    clock and emitting a false "Echo cancellation dropped" warning -- and on
    slow-warming hardware, repeated restarts could prevent AEC from ever
    finishing warm-up for the whole session.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        # _prime_dead_aec_app already builds is_alive=False,
        # has_received_callback=True -- the "was alive, got a callback, then
        # stalled" shape this test targets.
        stalled = _prime_dead_aec_app(app)
        app._aec_started_at = time.monotonic()  # just (re)started -- within grace
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        stalled.restart_stream.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is stalled


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_recovers_stale_capture_past_warm_up_grace(
    mock_aec_cls,
) -> None:
    """Companion to the warm-up-grace test above: the grace only DELAYS
    recovery of a genuine mid-session death, it doesn't mask it forever --
    once this instance's own warm-up grace has elapsed, the SAME
    ``is_alive=False, has_received_callback=True`` capture must still be
    recovered via tier 1."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        stalled = _prime_dead_aec_app(app)
        app._elapsed = 15  # past the session cold-start window
        # Past the per-instance warm-up grace; session elapsed no longer
        # selects the threshold for a mid-session capture.
        app._aec_started_at = time.monotonic() - 15.0
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        stalled.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()


@patch("scarecrow._coreaudio.list_device_ids")
@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_tick_drives_aec_recovery_via_tier1_for_dead_capture(
    mock_aec_cls, mock_list_ids
) -> None:
    """Wiring guard: the live poll loop ``_tick`` must invoke recovery.

    All the other recover tests call ``_recover_aec_if_dead`` directly, so
    they stay green even if the ``self._recover_aec_if_dead()`` call is
    dropped from ``_tick`` — leaving the fix dead code and the bleed silently
    restored. This test drives the real ``_tick`` in the exact 12-52s failure
    shape: device topology stable (so ``_sync_audio_devices_if_stale``
    returns False) and the raw recorder healthy (so ``_check_device_loss``
    early-returns without restarting), with only the AEC capture dead.
    Recovery must still fire, via tier 1 (no AEC replacement).
    """
    mock_list_ids.return_value = [0, 1, 2, 3, 4]

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._recording_start_time = time.monotonic()  # _elapsed ~= 0
        app._ca_device_count = 5  # matches len(mock_list_ids) -> topology unchanged
        session = MagicMock()
        session.write_failed = False
        app._runtime_capture.update_resources(session=session)
        _install_sync_teardown(app)

        # Pre-condition: dead AEC -> STT silently on the raw mic (the bug).
        assert capture._stt_mic_source(app) is app._runtime_capture.resource_view.mic

        app._tick()

        # _check_device_loss took the healthy-recorder early return (no
        # restart) and recovery still ran off the same tick, via tier 1.
        app._runtime_capture.resource_view.mic.restart_stream.assert_not_called()
        dead_aec.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is dead_aec
