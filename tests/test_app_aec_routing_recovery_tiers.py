"""
_recover_aec_if_dead's tier-1 in-place restart and tier-2 full-replacement mechanics:
no-ops, backoff, fallback-on-raise, closed-lifecycle admission, tee-gap accounting,
replacement backoff, and give-up thresholds.
"""

from __future__ import annotations

import math
import time
from unittest.mock import MagicMock, patch

from scarecrow import (
    capture,
    capture_aec,
)
from scarecrow.app import ScarecrowApp
from scarecrow.sys_audio import SystemAudioCapture
from tests._app_aec_routing_support import _mock_aec, _prime_dead_aec_app
from tests.helpers import (
    _app,
    _install_sync_teardown,
)


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_tier1_restarts_in_place_not_full_rebuild(
    mock_aec_cls,
) -> None:
    """Primary path: a dead capture recovers via the lightweight tier-1
    restart_stream(), NOT an AEC-instance replacement.

    Without the fix, the dead capture persists forever (no recovery path) —
    ``_stt_mic_source`` stays on the raw recorder for the whole session (the
    observed bleed). With the OLD (reverted) fix, this would instead go
    straight to an AEC replacement (EchoCancelledCapture constructed fresh) even
    though the existing aggregate was still perfectly good to restart against
    — exactly the unnecessary churn that caused the regression.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        dead_aec.restart_stream.assert_called_once()
        mock_aec_cls.assert_not_called()
        dead_aec.stop.assert_not_called()
        assert app._runtime_capture.resource_view.aec is dead_aec, (
            "same object — not replaced"
        )
        assert app._capture_busy is False  # tier 1 never touches it


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_noop_when_alive_and_warmed_up(mock_aec_cls) -> None:
    """A healthy, warmed-up AEC capture is never touched."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        live_aec = _mock_aec(is_alive=True, has_received_callback=True)
        app._runtime_capture.update_resources(aec=live_aec)
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        live_aec.restart_stream.assert_not_called()
        live_aec.stop.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is live_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_noop_when_muted(mock_aec_cls) -> None:
    """Muted mic: the AEC stream is intentionally paused — do not recover."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._mic_muted = True
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        dead_aec.restart_stream.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is dead_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_noop_when_rotation_pending(mock_aec_cls) -> None:
    """A teardown/rebuild already owns the recorders — must not race it."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._capture_busy = True
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        dead_aec.restart_stream.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is dead_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_backoff_blocks_immediate_second_attempt(
    mock_aec_cls,
) -> None:
    """Backoff: a persistently-dead capture must not retry every tick."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)
        assert dead_aec.restart_stream.call_count == 1

        # Still dead immediately after (a genuine wedge). The next tick is
        # inside the backoff window -- no second attempt is dispatched.
        capture_aec.recover_aec_if_dead(app)

        assert dead_aec.restart_stream.call_count == 1
        mock_aec_cls.assert_not_called()


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_falls_back_to_tier2_when_tier1_raises(
    mock_aec_cls,
) -> None:
    """When restart_stream() itself raises (the aggregate is truly gone, not
    just stalled), tier 2 replaces the AEC instance off-loop while reusing the
    old aggregate handle."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        dead_aec.restart_stream.side_effect = RuntimeError("no aggregate")
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        dead_aec.restart_stream.assert_called_once()
        mock_aec_cls.assert_called_once()
        assert app._runtime_capture.resource_view.aec is fresh_aec
        assert app._capture_busy is False
        assert capture._stt_mic_source(app) is fresh_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_aec_replacement_respects_closed_lifecycle_admission(
    mock_aec_cls,
) -> None:
    """AEC tier 2 must not prepare a replacement after admission closes.

    This exercises the shared lifecycle rather than a monkeypatched teardown
    worker: a closed lifecycle rejects the replacement before its blocking
    factory can run.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        dead_aec.restart_stream.side_effect = RuntimeError("no aggregate")
        _install_sync_teardown(app)
        app._runtime_owner.lifecycle.stop_admission(expire_active=False)

        capture_aec.recover_aec_if_dead(app)

        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is None
        assert app._capture_busy is False


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_tier2_used_when_aec_is_none(mock_aec_cls) -> None:
    """Without an old aggregate, recovery stays raw and leaves sys audio gapped."""

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        app._runtime_capture.update_resources(aec=None)
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        mock_aec_cls.assert_not_called()
        assert app._runtime_capture.resource_view.aec is None
        assert app._aec_policy.abandoned is True
        assert capture._stt_mic_source(app) is app._runtime_capture.resource_view.mic
        assert any(
            "system audio remains unavailable" in str(line)
            for line in app._overlay_lines
        )


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_tier2_accounts_for_tee_gap(
    mock_aec_cls, tmp_path
) -> None:
    """Tier 2 preserves unknown sample bounds without estimating lost frames."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec
    sys_capture = SystemAudioCapture(tmp_path / "audio_sys.wav", sample_rate=48_000)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        # Force the full-rebuild tier so this test exercises the tee-gap
        # accounting rather than the in-place tier-1 restart path.
        app._runtime_capture.resource_view.aec.restart_stream.side_effect = (
            RuntimeError("no aggregate")
        )
        app._sys_tee_active = True
        app._runtime_capture.update_resources(system=sys_capture)
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)

        events = sys_capture.aec_gap_events
        assert [event["phase"] for event in events] == ["start", "end"]
        end = events[-1]
        assert end["outcome"] == "completed"
        assert end["sample_rate"] == 48_000
        for field in ("expected_frames", "missed_frames", "start_sample", "end_sample"):
            assert end[field] is None
        assert sys_capture.aec_gap_expected_frames == 0
        assert sys_capture.aec_gap_missed_frames == 0
        assert math.isfinite(end["gap_duration_seconds"])
        assert end["gap_duration_seconds"] >= 0
        assert sys_capture.aec_gap_active is False
        assert app._runtime_capture.resource_view.aggregate.target is not None


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_tier2_replacement_backoff_blocks_second_attempt(
    mock_aec_cls,
) -> None:
    """Tier 2's long backoff still limits repeated handle-reuse attempts."""
    first = _mock_aec(is_alive=True)
    first.restart_stream.side_effect = RuntimeError("no aggregate")
    first.detach_mic_tap_handle.return_value = object()
    second = _mock_aec(is_alive=False)
    second.restart_stream.side_effect = RuntimeError("no aggregate")
    second.detach_mic_tap_handle.return_value = object()
    mock_aec_cls.side_effect = [first, second]

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        old = _prime_dead_aec_app(app)
        old.restart_stream.side_effect = RuntimeError("no aggregate")
        old.detach_mic_tap_handle.return_value = object()
        _install_sync_teardown(app)

        capture_aec.recover_aec_if_dead(app)
        assert mock_aec_cls.call_count == 1
        assert app._runtime_capture.resource_view.aec is first

        first.is_alive = False
        app._aec_policy.last_recovery_time = 0.0
        app._aec_started_at = time.monotonic() - 20.0

        capture_aec.recover_aec_if_dead(app)

        assert mock_aec_cls.call_count == 1
        assert app._runtime_capture.resource_view.aec is first
        assert app._capture_busy is False


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_gives_up_after_max_replacement_attempts(
    mock_aec_cls,
) -> None:
    """Repeated failed handle-reuse replacements eventually give up."""
    replacements = []
    for _ in range(ScarecrowApp._AEC_MAX_REBUILD_ATTEMPTS):
        replacement = _mock_aec(is_alive=True)
        replacement.restart_stream.side_effect = RuntimeError("no aggregate")
        replacement.detach_mic_tap_handle.return_value = object()
        replacements.append(replacement)
    mock_aec_cls.side_effect = replacements

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        old = _prime_dead_aec_app(app)
        old.restart_stream.side_effect = RuntimeError("no aggregate")
        old.detach_mic_tap_handle.return_value = object()
        app._warn_transcript = MagicMock()
        _install_sync_teardown(app)

        for _ in range(app._AEC_MAX_REBUILD_ATTEMPTS):
            if app._runtime_capture.resource_view.aec is not None:
                app._runtime_capture.resource_view.aec.is_alive = False
            app._aec_started_at = time.monotonic() - 20.0
            app._aec_policy.last_recovery_time = 0.0
            app._aec_policy.last_full_rebuild_time = 0.0
            capture_aec.recover_aec_if_dead(app)

        assert mock_aec_cls.call_count == app._AEC_MAX_REBUILD_ATTEMPTS
        assert app._aec_policy.full_rebuild_failures == app._AEC_MAX_REBUILD_ATTEMPTS
        assert app._aec_policy.abandoned is False

        app._runtime_capture.resource_view.aec.is_alive = False
        app._aec_started_at = time.monotonic() - 20.0
        app._aec_policy.last_recovery_time = 0.0
        app._aec_policy.last_full_rebuild_time = 0.0
        capture_aec.recover_aec_if_dead(app)

        assert mock_aec_cls.call_count == app._AEC_MAX_REBUILD_ATTEMPTS
        assert app._aec_policy.abandoned is True
        assert app._capture_busy is False
        degraded_warnings = [
            call
            for call in app._warn_transcript.call_args_list
            if "failed to recover after multiple attempts" in call.args[0]
        ]
        assert len(degraded_warnings) == 1

        app._aec_started_at = time.monotonic() - 20.0
        app._aec_policy.last_recovery_time = 0.0
        app._aec_policy.last_full_rebuild_time = 0.0
        capture_aec.recover_aec_if_dead(app)

        assert mock_aec_cls.call_count == app._AEC_MAX_REBUILD_ATTEMPTS
        degraded_warnings = [
            call
            for call in app._warn_transcript.call_args_list
            if "failed to recover after multiple attempts" in call.args[0]
        ]
        assert len(degraded_warnings) == 1


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_gives_up_when_tier1_flaps(mock_aec_cls) -> None:
    """Flap give-up for tier 1 (2026-07-23 BT-output-switch storm).

    The reverted-then-fixed storms all lived in tier 2; this one lives ENTIRELY
    in tier 1. After a Bluetooth output switch, ``restart_stream()`` kept
    briefly reviving the capture (real callbacks resume) only for it to die
    again ~2s later -- sys and AEC recovery killing each other's Process-Tap
    aggregate stream in a ping-pong. Each brief revival reset the give-up
    budget on the pre-fix code, so recovery never gave up and tier 2 (the only
    path that HAD a give-up counter) was never reached: a warning storm with
    no natural end.

    This drives that exact flap -- dead -> tier-1 restart -> brief revival that
    never lasts ``_RECOVERY_STABLE_SECONDS`` -> dead again -- and asserts
    recovery is now abandoned via the tier-1 counter, WITHOUT ever escalating
    to a tier-2 AEC replacement. Against the pre-fix code (no tier-1 give-up at
    all, instant reset on any alive tick) ``_aec_recovery_abandoned`` never
    becomes True and this fails.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(
            app
        )  # is_alive=False, has_received_callback=True
        _install_sync_teardown(app)
        app._warn_transcript = MagicMock()

        # More cycles than the cap so the loop covers the give-up tick; it
        # breaks as soon as recovery is abandoned.
        for _ in range(app._AEC_MAX_RECOVERY_ATTEMPTS + 2):
            if app._aec_policy.abandoned:
                break
            # Dead -> a real tier-1 restart is dispatched (restart_stream is a
            # no-op mock that returns without raising).
            dead_aec.is_alive = False
            app._aec_policy.last_recovery_time = 0.0  # clear the tier-1 entry backoff
            app._aec_started_at = time.monotonic() - 20.0  # past warm-up grace
            capture_aec.recover_aec_if_dead(app)
            # Brief revival: alive, but for far less than _RECOVERY_STABLE_SECONDS
            # (test time barely advances), so the stability clock never matures
            # and the give-up budget is NOT reset.
            dead_aec.is_alive = True
            capture_aec.recover_aec_if_dead(app)

        assert app._aec_policy.abandoned is True
        # The flap must give up within tier 1 -- it must NEVER escalate to a
        # tier-2 AEC replacement (the repeated recovery this whole design
        # exists to avoid).
        mock_aec_cls.assert_not_called()
        give_up_warnings = [
            call
            for call in app._warn_transcript.call_args_list
            if "kept dropping" in call.args[0]
        ]
        assert len(give_up_warnings) == 1
