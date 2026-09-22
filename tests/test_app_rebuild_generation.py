"""Lifecycle-lease stale-result coverage for migrated rebuilds.

``scarecrow/app.py`` dispatches rebuild teardown+rebuild work off the
Textual event loop via ``_run_teardown_off_loop`` at 5 call sites
(``_finalize_rotation``, ``_recover_aec_if_dead``, ``_switch_input_device``,
``_sync_audio_devices_if_stale``, and ``_execute_discard_quit``). A worker
builds a fresh audio resource, then a
``_done``/``_err`` callback installs it back onto the app. Without a guard, a
late ``_done`` — fired after state moved on (another rebuild started, or the
user quit) — would install a stale resource.

Migrated device/AEC workers instead receive an immutable
``RuntimeCoordinator`` operation token. Expiring that lease, including on a
quit path, must reject installation and close every prepared resource.

The legacy generation tests remain only for rotation/terminal compatibility;
the two migrated AEC stale-race tests below exercise the lifecycle seam.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from scarecrow.app import AppState, ScarecrowApp
from scarecrow.capture_devices import (
    DeviceRebuildTransaction,
    PreparedDeviceResources,
)
from scarecrow.capture_lifecycle import OperationKind, _dispatch_rebuild_operation
from tests.helpers import _app, _mock_recorder


def _mock_aec(
    *, is_alive: bool = True, has_received_callback: bool = True
) -> MagicMock:
    """Return a MagicMock standing in for EchoCancelledCapture's mic-slot surface.

    Mirrors ``tests/test_app_aec_routing.py``'s helper of the same name.
    """
    mock = MagicMock()
    mock.is_alive = is_alive
    mock.has_received_callback = has_received_callback
    mock.buffer_seconds = 0.0
    mock.drain_buffer.return_value = None
    mock.drain_to_silence.return_value = None
    mock.pause.return_value = None
    mock.resume.return_value = None
    mock.stop.return_value = None
    mock.restart_stream.return_value = None
    return mock


def _prime_dead_aec_app(app: ScarecrowApp) -> MagicMock:
    """Put ``app`` in a dead-AEC state that safely reaches tier 2.

    Tier 2 must transfer an existing aggregate handle; a missing AEC is a
    deliberate degraded state and no longer creates a fresh aggregate.
    """
    app._runtime_capture.update_resources(mic=_mock_recorder())
    dead_aec = _mock_aec(is_alive=False)
    dead_aec.restart_stream.side_effect = RuntimeError("no aggregate")
    dead_aec.detach_mic_tap_handle.return_value = object()
    app._runtime_capture.update_resources(aec=dead_aec)
    app._mic_muted = False
    app._capture_busy = False
    app._aec_policy.last_recovery_time = 0.0
    app._aec_policy.last_full_rebuild_time = 0.0
    app._aec_started_at = 0.0
    app.state = AppState.RECORDING
    return dead_aec


async def test_rebuild_generation_field_initialized_to_zero() -> None:
    """The shared lifecycle generation starts at zero on a fresh app."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._runtime_owner.lifecycle.generation == 0


async def test_action_quit_bumps_generation_synchronously_at_intent() -> None:
    """The bump must land the instant the 0.3s timer is ARMED (inside
    action_quit itself), not inside _deferred_quit after the delay — so no
    timer needs to fire for the generation to have moved on."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        before = app._lifecycle_epoch
        with patch.object(app, "_deferred_quit"):
            app.action_quit()
        assert app._lifecycle_epoch == before + 1


async def test_action_quick_quit_bumps_generation_synchronously_at_intent() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        before = app._lifecycle_epoch
        with patch.object(app, "_deferred_quit"):
            app.action_quick_quit()
        assert app._lifecycle_epoch == before + 1


# ---------------------------------------------------------------------------
# (a) A rebuild started mid-flight bumps the generation → the earlier
#     worker's late _done is a no-op install.
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_stale_generation_skips_aec_recovery_install(mock_aec_cls) -> None:
    """An expired AEC lease closes its prepared resource and cannot install."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        operation_id = "aec-stale-lease"

        def prepare():
            app._runtime_owner.lifecycle.expire(
                operation_id, reason="superseded AEC rebuild"
            )
            return PreparedDeviceResources(aec_capture=fresh_aec)

        transaction = DeviceRebuildTransaction(prepare=prepare, label="aec stale lease")
        installed: list[object] = []
        _dispatch_rebuild_operation(
            app,
            OperationKind.AEC_REPLACEMENT,
            transaction,
            installed.append,
            lambda _exc: None,
            operation_id=operation_id,
            label="aec stale lease",
        )
        await pilot.pause(0.1)

        assert installed == []
        fresh_aec.stop.assert_called_once()
        assert transaction.rolled_back


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_matching_generation_installs_normally(mock_aec_cls) -> None:
    """Control: with NO race, the same dispatch installs normally — proves
    the guard doesn't break the ordinary (non-stale) path."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        transaction = DeviceRebuildTransaction(
            prepare=lambda: PreparedDeviceResources(aec_capture=fresh_aec),
            label="matching AEC lease",
        )
        installed: list[object] = []

        def commit(prepared: object) -> None:
            transaction.commit()
            installed.append(prepared)

        _dispatch_rebuild_operation(
            app,
            OperationKind.AEC_REPLACEMENT,
            transaction,
            commit,
            lambda _exc: None,
            operation_id="aec-matching-lease",
            label="matching AEC lease",
        )
        await pilot.pause(0.1)

        assert installed == [transaction.prepared]
        assert transaction.committed


# ---------------------------------------------------------------------------
# (b) Quit-intent bump neutralizes a worker that completes during the 0.3s
#     window (§8 PW-3 / the plan's success criterion).
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_quit_intent_neutralizes_inflight_worker_during_window(
    mock_aec_cls,
) -> None:
    """Quit admission expires an in-flight AEC lease and closes its resource."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        operation_id = "aec-quit-lease"
        with patch.object(app, "_deferred_quit"):
            app.action_quit()

        def prepare():
            app._runtime_owner.lifecycle.stop_admission(expire_active=True)
            return PreparedDeviceResources(aec_capture=fresh_aec)

        transaction = DeviceRebuildTransaction(prepare=prepare, label="aec quit lease")
        installed: list[object] = []
        _dispatch_rebuild_operation(
            app,
            OperationKind.AEC_REPLACEMENT,
            transaction,
            installed.append,
            lambda _exc: None,
            operation_id=operation_id,
            label="aec quit lease",
        )
        await pilot.pause(0.1)

        assert installed == []
        fresh_aec.stop.assert_called_once()
        assert transaction.rolled_back
