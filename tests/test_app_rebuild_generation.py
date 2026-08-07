"""A.1a — rebuild generation/epoch guard (hermetic).

``scarecrow/app.py`` dispatches rebuild teardown+rebuild work off the
Textual event loop via ``_run_teardown_off_loop`` at 5 call sites
(``_finalize_rotation``, ``_recover_aec_if_dead``, ``_switch_input_device``,
``_sync_audio_devices_if_stale``, and ``_execute_discard_quit``). A worker
builds a fresh audio resource, then a
``_done``/``_err`` callback installs it back onto the app. Without a guard, a
late ``_done`` — fired after state moved on (another rebuild started, or the
user quit) — would install a stale resource.

``_rebuild_generation`` is a monotonic counter bumped at every dispatch site
and at quit *intent* (``action_quit``/``action_quick_quit``, the instant the
0.3s teardown timer is armed — NOT inside ``_deferred_quit``). Each
dispatched worker snapshots the generation at dispatch time; the on-loop
completion installs the built resource only if the snapshot still matches —
otherwise the install is a no-op (A.1b, a later task, handles discarding the
built-but-not-installed resource itself).

These tests drive ``_recover_aec_if_dead``'s REAL ``_done``/``_err``
closures (the simplest one-liner install of the dispatch sites) via a monkeypatched
``_run_teardown_off_loop`` that runs the worker body inline and lets the test
inject a generation-bumping action between "worker computed its result" and
"on-loop install runs" — the exact race window the guard exists to close.
"""

from __future__ import annotations

import types
from unittest.mock import MagicMock, patch

from scarecrow.app import AppState, ScarecrowApp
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
    app._audio_recorder = _mock_recorder()
    dead_aec = _mock_aec(is_alive=False)
    dead_aec.restart_stream.side_effect = RuntimeError("no aggregate")
    dead_aec.detach_mic_tap_handle.return_value = object()
    app._aec_capture = dead_aec
    app._mic_muted = False
    app._rotation_pending = False
    app._last_aec_recovery_time = 0.0
    app._last_aec_full_rebuild_time = 0.0
    app._aec_started_at = 0.0
    app.state = AppState.RECORDING
    return dead_aec


def _install_racing_teardown(app: ScarecrowApp, inject) -> None:
    """Monkeypatch ``_run_teardown_off_loop`` to run ``blocking_fn`` inline,
    call ``inject()`` (simulating whatever lands during the real in-flight
    worker's window), THEN run the on-loop completion — reproducing the
    exact race the generation guard exists to close, without any real
    threading.
    """

    def _sync(self, blocking_fn, on_complete, *, on_error=None, discard=None, label=""):
        try:
            result = blocking_fn()
        except Exception as exc:
            inject()
            if on_error is not None:
                on_error(exc)
        else:
            inject()
            on_complete(result)

    app._run_teardown_off_loop = types.MethodType(_sync, app)  # type: ignore[method-assign]


async def test_rebuild_generation_field_initialized_to_zero() -> None:
    """The new field exists and starts at 0 on a fresh app."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._rebuild_generation == 0


async def test_action_quit_bumps_generation_synchronously_at_intent() -> None:
    """The bump must land the instant the 0.3s timer is ARMED (inside
    action_quit itself), not inside _deferred_quit after the delay — so no
    timer needs to fire for the generation to have moved on."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        before = app._rebuild_generation
        with patch.object(app, "_deferred_quit"):
            app.action_quit()
        assert app._rebuild_generation == before + 1


async def test_action_quick_quit_bumps_generation_synchronously_at_intent() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        before = app._rebuild_generation
        with patch.object(app, "_deferred_quit"):
            app.action_quick_quit()
        assert app._rebuild_generation == before + 1


# ---------------------------------------------------------------------------
# (a) A rebuild started mid-flight bumps the generation → the earlier
#     worker's late _done is a no-op install.
# ---------------------------------------------------------------------------


@patch("scarecrow.app.EchoCancelledCapture")
async def test_stale_generation_skips_aec_recovery_install(mock_aec_cls) -> None:
    """A fake in-flight aec_recovery worker whose generation is bumped mid-
    flight (simulating another rebuild dispatch, or quit) must NOT install
    its freshly-built capture when its _done finally runs."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        generation_before = app._rebuild_generation

        # Simulate state moving on WHILE the worker is in flight: another
        # rebuild dispatch bumps the generation between the worker computing
        # its result and the on-loop _done running.
        _install_racing_teardown(
            app,
            inject=lambda: setattr(
                app, "_rebuild_generation", app._rebuild_generation + 1
            ),
        )

        app._recover_aec_if_dead()

        # Dispatch itself bumped once; the injected race bumped again.
        assert app._rebuild_generation == generation_before + 2
        # The install must be a no-op: _aec_capture must NOT become the
        # freshly-built capture (it was forced to None before dispatch and
        # must stay that way — a real install would set it to fresh_aec).
        assert app._aec_capture is None
        assert app._aec_capture is not fresh_aec
        # Housekeeping (_rotation_pending) must still clear even on the
        # stale/no-op path — otherwise the app would wedge in "rotation
        # pending" forever.
        assert app._rotation_pending is False


@patch("scarecrow.app.EchoCancelledCapture")
async def test_matching_generation_installs_normally(mock_aec_cls) -> None:
    """Control: with NO race, the same dispatch installs normally — proves
    the guard doesn't break the ordinary (non-stale) path."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        _install_racing_teardown(app, inject=lambda: None)

        app._recover_aec_if_dead()

        assert app._aec_capture is fresh_aec
        assert app._rotation_pending is False


# ---------------------------------------------------------------------------
# (b) Quit-intent bump neutralizes a worker that completes during the 0.3s
#     window (§8 PW-3 / the plan's success criterion).
# ---------------------------------------------------------------------------


@patch("scarecrow.app.EchoCancelledCapture")
async def test_quit_intent_neutralizes_inflight_worker_during_window(
    mock_aec_cls,
) -> None:
    """action_quit landing WHILE a rebuild worker is in flight (the 0.3s
    quit window) must neutralize that worker's install — action_quit's
    generation bump happens synchronously at intent, so no timer needs to
    fire for this to take effect."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        generation_before = app._rebuild_generation

        with patch.object(app, "_deferred_quit"):
            # Quit intent lands mid-flight: after the worker has computed
            # its result, but before the on-loop _done install runs.
            _install_racing_teardown(app, inject=app.action_quit)

            app._recover_aec_if_dead()

        # aec_recovery's own dispatch bump + action_quit's quit-intent bump.
        assert app._rebuild_generation == generation_before + 2
        # The rebuild worker's install must be neutralized.
        assert app._aec_capture is None
        assert app._aec_capture is not fresh_aec
        assert app._rotation_pending is False
