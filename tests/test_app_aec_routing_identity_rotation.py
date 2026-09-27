"""
CV-1 rebuild-path identity changes across device switch/refresh, and SR-4: the AEC
singleton survives segment rotation unchanged.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock, patch

from scarecrow import (
    audio_plane,
    capture_aec,
    capture_rotation,
    devices,
)
from scarecrow.app import AppState, ScarecrowApp
from tests._app_aec_routing_support import _mock_aec
from tests.helpers import (
    _app,
    _install_sync_teardown,
    _mock_recorder,
)

# ---------------------------------------------------------------------------
# CV-1 — rebuild-path identity changes across switch/refresh (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.devices.start_input_device", return_value=2)
@patch("sounddevice.query_devices", return_value={"name": "Test Mic"})
@patch("scarecrow.devices.switch_input_device")
@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_switch_input_device_rebuilds_aec_with_new_identity(
    mock_session_cls,
    mock_recorder_cls,
    mock_aec_cls,
    mock_switch,
    _mock_query_devices,
    _mock_start_input,
) -> None:
    """CV-1: an input-device switch must STOP the pre-switch AEC capture and
    construct a BRAND-NEW instance — never reuse/resurrect it. The resampler
    and AEC3 adaptive-filter state are stale for the newly opened device."""
    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = Path("/tmp/switch-seg.wav")
    mock_session_cls.return_value = mock_session
    mock_recorder_cls.return_value = _mock_recorder()

    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    new_recorder = _mock_recorder()
    mock_switch.return_value = MagicMock(mic_recorder=new_recorder)

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        old_mock = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(aec=old_mock)
        app._capture_busy = False
        # Distinct from the device_id passed below so the no-op guard
        # (`_opened_device_id == device_id`) doesn't short-circuit the switch.
        app._runtime_capture.resource_view.mic._opened_device_id = 1
        _install_sync_teardown(app)

        devices.switch_input_device_for_app(app, 2)
        # Rebuild admission is deferred past the caller's inline lease.
        await pilot.pause()

        assert app._runtime_capture.resource_view.aec is not old_mock
        assert app._runtime_capture.resource_view.aec is fresh_aec
        old_mock.stop.assert_called_once()


@patch("scarecrow.devices.start_input_device", return_value=2)
@patch("sounddevice.query_devices", return_value={"name": "Test Mic"})
@patch("scarecrow.devices.switch_input_device")
@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_switch_input_device_clears_maturity_clock_for_fresh_aec(
    mock_session_cls,
    mock_recorder_cls,
    mock_aec_cls,
    mock_switch,
    _mock_query_devices,
    _mock_start_input,
) -> None:
    """Finding 1 (2026-07-23 review), AEC side: an input-device switch installs
    a FRESH AEC capture, so its maturity clock (``_aec_alive_since``) must be
    nulled at the install site. Otherwise the fresh instance inherits the old
    capture's already-matured stamp, and its very first alive tick zeroes the
    tier-1 flap give-up budget (``_aec_recovery_failures``) — re-arming the
    never-give-up storm the flap-aware reset exists to end.

    Mirror of ``test_refresh_clears_maturity_clock_for_fresh_sys_capture`` for
    the AEC watchdog. Negative-controlled: removing the input-switch reset
    (``app.py`` line 2395) makes this fail — a matured clock survives the swap.
    """
    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = Path("/tmp/switch-seg.wav")
    mock_session_cls.return_value = mock_session
    mock_recorder_cls.return_value = _mock_recorder()

    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec
    mock_switch.return_value = MagicMock(mic_recorder=_mock_recorder())

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        app._runtime_capture.update_resources(aec=_mock_aec(is_alive=True))
        app._capture_busy = False
        # Distinct from the switch target so the no-op guard doesn't short it.
        app._runtime_capture.resource_view.mic._opened_device_id = 1
        _install_sync_teardown(app)

        # Recovery storm in flight: the give-up budget is partly consumed (2 of
        # 3) and the OLD instance's maturity clock is a stale, already-matured
        # leftover about to be carried across the rebuild.
        app._aec_policy.recovery_failing = True
        app._aec_policy.recovery_failures = 2
        app._aec_policy.alive_since = time.monotonic() - (
            app._RECOVERY_STABLE_SECONDS + 5.0
        )

        devices._switch_input_device_for_app(app, 2)
        # Rebuild admission is deferred past the caller's inline lease.
        await pilot.pause()
        assert app._runtime_capture.resource_view.aec is fresh_aec

        # Invariant: the fresh instance carries no matured clock — either cleared
        # (None) or freshly restarted by a watchdog tick, never still matured.
        ais = app._aec_policy.alive_since
        assert ais is None or (time.monotonic() - ais) < app._RECOVERY_STABLE_SECONDS

        # Behavioral consequence: a single alive tick on the fresh instance must
        # NOT reset the tier-1 flap give-up budget — it only STARTS a new clock.
        # (Pre-fix, the inherited matured clock zeroed failures here.)
        capture_aec.recover_aec_if_dead(app)
        assert app._aec_policy.recovery_failures == 2
        assert app._aec_policy.recovery_failing is True


@patch("scarecrow.devices.switching.device_name")
@patch("scarecrow._coreaudio.list_device_ids")
@patch("scarecrow.devices.switching.refresh_devices")
@patch("scarecrow.capture_factories.aggregate_factory")
@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_sync_audio_devices_stale_rebuilds_aec_with_new_identity(
    mock_session_cls,
    mock_recorder_cls,
    mock_aec_cls,
    mock_create_mta,
    mock_refresh,
    mock_list_ids,
    mock_device_name,
) -> None:
    """CV-1: a stale-PortAudio device refresh (hot-plug recovery) must also
    rebuild AEC fresh — same identity-change invariant as an explicit input
    switch, just triggered by ``_sync_audio_devices_if_stale`` instead."""
    mock_session_cls.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()
    mock_device_name.return_value = "Test Mic"

    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    # Task B.3: create_mic_tap_aggregate is now called inside _blocking()
    # before refresh_devices.  Return a preset handle so the CV-2 guard
    # doesn't prevent AEC construction.
    mock_create_mta.return_value = MagicMock()

    new_mic_recorder = _mock_recorder()
    mock_refresh.return_value = MagicMock(
        new_mic_device_id=7,
        mic_recorder=new_mic_recorder,
        sys_capture=None,
    )

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        old_mock = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(aec=old_mock)
        app._capture_busy = False
        # Baseline vs. a lower live count is what _sync_audio_devices_if_stale
        # reads as a topology change (device unplugged) — the trigger for the
        # refresh-and-rebuild path.
        app._ca_device_count = 4
        # Keep this regression focused on the count-triggered path. UID
        # identity coverage lives in the topology tests; an unknown UID
        # baseline is also the fail-safe state during startup/rebuild.
        app._ca_device_uids = None
        mock_list_ids.return_value = [1, 2, 3]
        _install_sync_teardown(app)

        refreshed = devices.sync_audio_devices_if_stale(app)

        assert refreshed is True
        assert app._runtime_capture.resource_view.aec is not old_mock
        assert app._runtime_capture.resource_view.aec is fresh_aec
        old_mock.stop.assert_called_once()


async def test_sync_audio_devices_if_stale_with_non_none_aggregate_uid() -> None:
    """Both UID-baseline branches use the live aggregate identity."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app_uid = "com.scarecrow.mictap-test-uid"
        mock_aec = _mock_aec(is_alive=True)
        mock_aec.aggregate_uid = app_uid
        mock_aec._handle.aggregate_id = 42
        app._runtime_capture.update_resources(session=MagicMock(), aec=mock_aec)
        assert app._plane.self_aggregate_uid() == app_uid

        topo = devices.DeviceTopology(
            count=2, uids=frozenset({app_uid, "external-uid"})
        )
        baseline_uids = audio_plane.self_excluded_uids(topo, app_uid, 42)
        external_count = audio_plane.external_device_count(topo, 42)

        with patch("scarecrow.devices.snapshot_device_topology", return_value=topo):
            app.state = AppState.RECORDING
            try:
                app._ca_device_count = external_count
                app._ca_device_uids = baseline_uids
                assert devices._sync_audio_devices_if_stale(app) is False

                app._ca_device_count = None
                app._ca_device_uids = None
                assert devices._sync_audio_devices_if_stale(app) is False
                assert app._ca_device_count == external_count
                assert app._ca_device_uids == baseline_uids
                assert app_uid not in app._ca_device_uids
            finally:
                app.state = AppState.IDLE


# ---------------------------------------------------------------------------
# SR-4 — the AEC singleton survives segment rotation unchanged (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.capture.finalize_rotation_worker")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_finalize_rotation_leaves_aec_singleton_untouched(
    mock_session_cls, mock_recorder_cls, mock_finalize_worker
) -> None:
    """SR-4: segment rotation rebuilds the mic/sys recorders every segment,
    but the AEC singleton must survive unchanged across the boundary — it is
    NOT stopped, replaced, or otherwise referenced by the rotation path."""
    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = Path("/tmp/rotate-seg.wav")
    mock_session_cls.return_value = mock_session
    mock_recorder_cls.return_value = _mock_recorder()

    rotated_recorder = _mock_recorder()
    mock_finalize_worker.return_value = MagicMock(
        mic_recorder=rotated_recorder, sys_capture=None
    )

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        app._runtime_capture.update_resources(session=mock_session)
        # _mock_aec, not a bare MagicMock: the sentinel is the live STT mic
        # source while the app is RECORDING, and a 150 ms VAD poll tick that
        # lands during this test drains it. A bare mock returns a MagicMock
        # from drain_to_silence, which _soft_drain_mic cannot unpack — a
        # failure that only appears when the host is loaded enough for a tick
        # to land between _finalize_rotation and teardown.
        sentinel = _mock_aec()
        app._runtime_capture.update_resources(aec=sentinel)
        app._capture_busy = True
        capture_rotation.finalize_rotation(app)
        for _ in range(20):
            await pilot.pause(delay=0.01)
            if not app._capture_busy:
                break

        assert app._runtime_capture.resource_view.aec is sentinel
        sentinel.stop.assert_not_called()
        # Confirms the rotation itself actually completed (not a no-op that
        # would trivially leave _aec_capture alone too).
        assert app._runtime_capture.resource_view.mic is rotated_recorder
