"""Signal-level AEC (Stage C, Step 3.3) routing-chokepoint tests.

Covers the app.py wiring added on top of the already-tested
``EchoCancelledCapture`` (``scarecrow/aec_capture.py``, tests in
``tests/test_aec_capture.py``): the ``_stt_mic_source`` selection primitive
every mic drain routes through, the per-tick raw-buffer discard guard
(PM-3), ``_shutdown_context``'s resolved-source field, and final AEC
teardown (CR-4). See the integration contract at
``~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-stepC-integration-contract.md``.

AEC is default-on (``Config.AEC_ENABLED`` / ``SCARECROW_AEC``) since
2026-07-19; every test here drives ``_aec_enabled``/``_aec_capture`` directly
rather than relying on environment state, so these tests are independent of
whatever ``SCARECROW_AEC`` happens to be set to. (The shared ``_neutralize_aec``
autouse fixture in ``conftest.py`` stubs the hardware-touching capture class
for the rest of the suite; these tests override it per-test as noted above.)
"""

from __future__ import annotations

import time
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import _app, _mock_recorder, _mock_sys_capture


def _mock_aec(*, is_alive: bool = True) -> MagicMock:
    """Return a MagicMock standing in for EchoCancelledCapture's mic-slot surface."""
    mock = MagicMock()
    mock.is_alive = is_alive
    mock.buffer_seconds = 0.0
    mock.drain_buffer.return_value = None
    mock.drain_to_silence.return_value = None
    mock.pause.return_value = None
    mock.resume.return_value = None
    mock.stop.return_value = None
    return mock


def _install_sync_teardown(app: ScarecrowApp) -> None:
    """Monkeypatch ``_run_teardown_off_loop`` to run inline, synchronously.

    The real method is ``@work(thread=True)`` — it dispatches ``blocking_fn``
    to a worker thread and marshals ``on_complete``/``on_error`` back to the
    loop via ``call_from_thread``. Overriding the bound method on the
    instance (per ``tests/test_app_shutdown.py``'s technique) bypasses the
    worker queue entirely so rebuild-path tests (``_switch_input_device``,
    ``_sync_audio_devices_if_stale``, ``_finalize_rotation``) can be driven
    to completion in a single synchronous call, in the same order the real
    off-loop dispatch would run them.
    """

    def _sync(self, blocking_fn, on_complete, *, on_error=None, label=""):
        try:
            result = blocking_fn()
        except Exception as exc:
            if on_error is not None:
                on_error(exc)
        else:
            on_complete(result)

    app._run_teardown_off_loop = types.MethodType(_sync, app)  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# _stt_mic_source — the routing chokepoint (CR-3)
# ---------------------------------------------------------------------------


async def test_stt_mic_source_returns_raw_when_aec_disabled() -> None:
    """Even an alive AEC capture must not be selected when the feature is off."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._audio_recorder = recorder
        app._aec_capture = aec
        app._aec_enabled = False

        assert app._stt_mic_source() is recorder


async def test_stt_mic_source_returns_aec_when_enabled_and_alive() -> None:
    """The primary path: enabled + alive AEC becomes the STT mic source."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._audio_recorder = recorder
        app._aec_capture = aec
        app._aec_enabled = True

        assert app._stt_mic_source() is aec


async def test_stt_mic_source_falls_back_to_raw_when_aec_dead() -> None:
    """INV-4/INV-6: a dead/rebuilding AEC capture must fall back to raw."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=False)
        app._audio_recorder = recorder
        app._aec_capture = aec
        app._aec_enabled = True

        assert app._stt_mic_source() is recorder


async def test_stt_mic_source_falls_back_to_raw_when_aec_capture_is_none() -> None:
    """AEC enabled but never constructed/already torn down -> raw fallback."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        app._audio_recorder = recorder
        app._aec_capture = None
        app._aec_enabled = True

        assert app._stt_mic_source() is recorder


# ---------------------------------------------------------------------------
# _discard_raw_if_aec_alive — PM-3 bounded raw buffer while AEC is live
# ---------------------------------------------------------------------------


async def test_discard_raw_calls_drain_buffer_once_when_aec_alive() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._audio_recorder = recorder
        app._aec_capture = aec
        app._aec_enabled = True
        app._mic_muted = False

        app._discard_raw_if_aec_alive()

        assert recorder.drain_buffer.call_count == 1


async def test_discard_raw_noop_when_aec_dead() -> None:
    """Dead/rebuilding AEC: the raw recorder IS the fallback, keep its buffer."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=False)
        app._audio_recorder = recorder
        app._aec_capture = aec
        app._aec_enabled = True
        app._mic_muted = False

        app._discard_raw_if_aec_alive()

        assert recorder.drain_buffer.call_count == 0


async def test_discard_raw_noop_when_aec_disabled() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._audio_recorder = recorder
        app._aec_capture = aec
        app._aec_enabled = False
        app._mic_muted = False

        app._discard_raw_if_aec_alive()

        assert recorder.drain_buffer.call_count == 0


async def test_discard_raw_noop_when_mic_muted() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._audio_recorder = recorder
        app._aec_capture = aec
        app._aec_enabled = True
        app._mic_muted = True

        app._discard_raw_if_aec_alive()

        assert recorder.drain_buffer.call_count == 0


# ---------------------------------------------------------------------------
# _shutdown_context — stt_mic_source resolution (CR-4)
# ---------------------------------------------------------------------------


async def test_shutdown_context_stt_mic_source_is_aec_when_live() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._audio_recorder = recorder
        app._aec_capture = aec
        app._aec_enabled = True

        ctx = app._shutdown_context(include_ui=False)

        assert ctx.stt_mic_source is aec


async def test_shutdown_context_stt_mic_source_is_raw_when_aec_dead() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=False)
        app._audio_recorder = recorder
        app._aec_capture = aec
        app._aec_enabled = True

        ctx = app._shutdown_context(include_ui=False)

        assert ctx.stt_mic_source is recorder


async def test_shutdown_context_stt_mic_source_is_raw_when_aec_disabled() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = _mock_recorder()
        aec = _mock_aec(is_alive=True)
        app._audio_recorder = recorder
        app._aec_capture = aec
        app._aec_enabled = False

        ctx = app._shutdown_context(include_ui=False)

        assert ctx.stt_mic_source is recorder


# ---------------------------------------------------------------------------
# _cleanup_clear_recorder — final AEC teardown (CR-4)
# ---------------------------------------------------------------------------


async def test_cleanup_clear_recorder_stops_and_clears_aec() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        aec = _mock_aec(is_alive=True)
        app._aec_capture = aec
        app._audio_recorder = _mock_recorder()
        app._sys_capture = _mock_sys_capture()

        app._cleanup_clear_recorder()

        aec.stop.assert_called_once()
        assert app._aec_capture is None
        assert app._audio_recorder is None
        assert app._sys_capture is None


async def test_cleanup_clear_recorder_tolerates_no_aec() -> None:
    """Default-off / never-constructed AEC must not raise (feature is inert)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._aec_capture = None
        app._audio_recorder = _mock_recorder()

        app._cleanup_clear_recorder()  # must not raise

        assert app._aec_capture is None
        assert app._audio_recorder is None


async def test_cleanup_clear_recorder_swallows_stop_exception() -> None:
    """A raising aec.stop() must not prevent _aec_capture from being cleared."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        aec = _mock_aec(is_alive=True)
        aec.stop.side_effect = RuntimeError("aggregate teardown failed")
        app._aec_capture = aec
        app._audio_recorder = _mock_recorder()

        app._cleanup_clear_recorder()  # must not raise

        assert app._aec_capture is None


# ---------------------------------------------------------------------------
# _build_fresh_aec — rebuild/fallback identity (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.app.EchoCancelledCapture")
def test_build_fresh_aec_disabled_stops_old_and_builds_nothing(mock_aec_cls) -> None:
    """AEC disabled: the old capture is torn down but nothing new is built."""
    old = _mock_aec(is_alive=True)
    cfg = MagicMock()

    result = ScarecrowApp._build_fresh_aec(old, False, cfg, False)

    assert result is None
    old.stop.assert_called_once()
    mock_aec_cls.assert_not_called()


@patch("scarecrow.app.EchoCancelledCapture")
def test_build_fresh_aec_enabled_no_old_builds_and_starts(mock_aec_cls) -> None:
    """AEC enabled, nothing to tear down, mic unmuted: build + start; no pause."""
    fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()

    result = ScarecrowApp._build_fresh_aec(None, True, cfg, False)

    mock_aec_cls.assert_called_once_with(cfg=cfg)
    fresh.start.assert_called_once()
    fresh.pause.assert_not_called()
    assert result is fresh


@patch("scarecrow.app.EchoCancelledCapture")
def test_build_fresh_aec_enabled_with_old_and_muted_stops_builds_pauses(
    mock_aec_cls,
) -> None:
    """AEC enabled, an old capture present, mic muted: stop the old capture,
    build a fresh one, and start AND pause it — mute state must carry across
    a rebuild rather than resetting to unmuted."""
    old = _mock_aec(is_alive=True)
    fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()

    result = ScarecrowApp._build_fresh_aec(old, True, cfg, True)

    old.stop.assert_called_once()
    mock_aec_cls.assert_called_once_with(cfg=cfg)
    fresh.start.assert_called_once()
    fresh.pause.assert_called_once()
    assert result is fresh


# ---------------------------------------------------------------------------
# INV-4 fallback — _start_recording's AEC construction (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_start_recording_aec_dead_falls_back_to_raw(
    mock_session_cls, mock_recorder_cls, mock_aec_cls
) -> None:
    """INV-4: EchoCancelledCapture.start() never raises — on failure is_alive
    stays False. Recording must proceed anyway (AEC never blocks recording),
    ``_aec_capture`` holds the dead instance, and ``_stt_mic_source`` must
    fall back to the raw recorder for the whole session."""
    mock_session_cls.return_value = MagicMock()
    raw = _mock_recorder()
    mock_recorder_cls.return_value = raw
    dead_aec = _mock_aec(is_alive=False)
    mock_aec_cls.return_value = dead_aec

    # on_mount() auto-calls _start_recording() (guarded by _preflight_check,
    # which _app(with_transcriber=True) overrides to True) BEFORE the pilot
    # yields, so _aec_enabled must be set pre-mount for the auto-start to
    # pick it up — setting it post-mount would be a no-op against the
    # already-RECORDING guard in _start_recording().
    app = _app(with_transcriber=True)
    app._aec_enabled = True
    async with app.run_test() as pilot:
        app = pilot.app  # type: ignore[assignment]
        app._start_recording()  # no-op: on_mount already started it
        await pilot.pause(delay=0.3)

        assert app.state is AppState.RECORDING
        assert app._aec_capture is dead_aec
        assert app._stt_mic_source() is raw


@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_start_recording_aec_alive_becomes_stt_source(
    mock_session_cls, mock_recorder_cls, mock_aec_cls
) -> None:
    """Primary path: the AEC capture _start_recording constructs, once alive,
    IS the STT mic source (routed through the real construction call, not a
    hand-assigned mock)."""
    mock_session_cls.return_value = MagicMock()
    raw = _mock_recorder()
    mock_recorder_cls.return_value = raw
    live_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = live_aec

    # See test_start_recording_aec_dead_falls_back_to_raw: _aec_enabled must
    # be set pre-mount so on_mount()'s auto _start_recording() picks it up.
    app = _app(with_transcriber=True)
    app._aec_enabled = True
    async with app.run_test() as pilot:
        app = pilot.app  # type: ignore[assignment]
        app._start_recording()  # no-op: on_mount already started it
        await pilot.pause(delay=0.3)

        assert app.state is AppState.RECORDING
        assert app._aec_capture is live_aec
        assert app._stt_mic_source() is live_aec


# ---------------------------------------------------------------------------
# CV-1 — rebuild-path identity changes across switch/refresh (Step 3.4)
# ---------------------------------------------------------------------------


@patch("sounddevice.query_devices", return_value={"name": "Test Mic"})
@patch("scarecrow.devices.switch_input_device")
@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_switch_input_device_rebuilds_aec_with_new_identity(
    mock_session_cls,
    mock_recorder_cls,
    mock_aec_cls,
    mock_switch,
    _mock_query_devices,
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
        app._aec_capture = old_mock
        app._aec_enabled = True
        app._rotation_pending = False
        # Distinct from the device_id passed below so the no-op guard
        # (`_opened_device_id == device_id`) doesn't short-circuit the switch.
        app._audio_recorder._opened_device_id = 1
        _install_sync_teardown(app)

        app._switch_input_device(2)

        assert app._aec_capture is not old_mock
        assert app._aec_capture is fresh_aec
        old_mock.stop.assert_called_once()


@patch("scarecrow.devices.device_name")
@patch("scarecrow._coreaudio.list_device_ids")
@patch("scarecrow.devices.refresh_devices")
@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sync_audio_devices_stale_rebuilds_aec_with_new_identity(
    mock_session_cls,
    mock_recorder_cls,
    mock_aec_cls,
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

    new_mic_recorder = _mock_recorder()
    mock_refresh.return_value = MagicMock(
        new_tap_idx=None,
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
        app._aec_capture = old_mock
        app._aec_enabled = True
        app._rotation_pending = False
        # Baseline vs. a lower live count is what _sync_audio_devices_if_stale
        # reads as a topology change (device unplugged) — the trigger for the
        # refresh-and-rebuild path.
        app._ca_device_count = 4
        mock_list_ids.return_value = [1, 2, 3]
        _install_sync_teardown(app)

        refreshed = app._sync_audio_devices_if_stale()

        assert refreshed is True
        assert app._aec_capture is not old_mock
        assert app._aec_capture is fresh_aec
        old_mock.stop.assert_called_once()


@patch("scarecrow.devices.switch_input_device")
@patch("scarecrow.app.EchoCancelledCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_switch_input_device_disabled_never_touches_aec(
    mock_session_cls, mock_recorder_cls, mock_aec_cls, mock_switch
) -> None:
    """AEC disabled: a device switch must not construct or otherwise touch
    AEC at all — ``_aec_capture`` stays None and EchoCancelledCapture is
    never instantiated."""
    mock_session = MagicMock()
    mock_session.audio_path_for_segment.return_value = Path("/tmp/switch-seg-off.wav")
    mock_session_cls.return_value = mock_session
    mock_recorder_cls.return_value = _mock_recorder()

    new_recorder = _mock_recorder()
    mock_switch.return_value = MagicMock(mic_recorder=new_recorder)

    # See test_start_recording_aec_dead_falls_back_to_raw: on_mount()
    # auto-calls _start_recording() before the pilot yields, so
    # _aec_enabled must be set pre-mount for this "AEC disabled" scenario to
    # actually exercise AEC never being constructed — setting it post-mount
    # would be a no-op against the already-RECORDING guard in
    # _start_recording().
    app = _app(with_transcriber=True)
    app._aec_enabled = False
    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()  # no-op: on_mount already started it
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        app._aec_capture = None
        app._aec_enabled = False
        app._rotation_pending = False
        app._audio_recorder._opened_device_id = 1
        _install_sync_teardown(app)

        app._switch_input_device(2)

        assert app._aec_capture is None
        mock_aec_cls.assert_not_called()


# ---------------------------------------------------------------------------
# SR-4 — the AEC singleton survives segment rotation unchanged (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.capture.finalize_rotation_worker")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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

        app._session = mock_session
        sentinel = MagicMock()
        app._aec_capture = sentinel
        _install_sync_teardown(app)

        app._rotation_pending = True
        app._finalize_rotation()

        assert app._aec_capture is sentinel
        sentinel.stop.assert_not_called()
        # Confirms the rotation itself actually completed (not a no-op that
        # would trivially leave _aec_capture alone too).
        assert app._audio_recorder is rotated_recorder


# ---------------------------------------------------------------------------
# _recover_aec_if_dead — mid-session AEC recovery (regression)
#
# Root-cause regression for the 2026-07-22 mic-bleed session: a dead AEC
# capture (aggregate stream stalled by a cold-start mic warm-up, device COUNT
# unchanged) had no recovery path. _switch_input_device and
# _sync_audio_devices_if_stale only rebuild AEC on a device switch / count
# change; a plain callback-staleness stall left the capture dead and
# _stt_mic_source silently fell back to the raw (uncancelled) mic — the near-
# total sys/mic duplication observed 12-52s. These drive _recover_aec_if_dead
# directly; the primary test's post-condition (STT routes back to a fresh AEC)
# is exactly what fails without the fix.
# ---------------------------------------------------------------------------


def _prime_dead_aec_app(app: ScarecrowApp) -> MagicMock:
    """Put ``app`` in the dead-AEC state _recover_aec_if_dead must recover.

    Returns the dead capture so tests can assert it gets stopped/replaced.
    """
    app._audio_recorder = _mock_recorder()
    dead_aec = _mock_aec(is_alive=False)
    app._aec_capture = dead_aec
    app._aec_enabled = True
    app._mic_muted = False
    app._rotation_pending = False
    app._last_aec_rebuild_time = 0.0
    app.state = AppState.RECORDING
    return dead_aec


@patch("scarecrow.app.EchoCancelledCapture")
async def test_recover_aec_if_dead_rebuilds_and_reroutes_stt(mock_aec_cls) -> None:
    """A dead AEC capture is rebuilt fresh and STT routes back to it.

    Without the fix ``_recover_aec_if_dead`` doesn't exist and the dead capture
    persists, so ``_stt_mic_source`` keeps returning the raw uncancelled
    recorder for the whole session — the observed bleed.
    """
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)

        # Pre-condition: dead AEC -> STT is silently on the raw mic (the bug).
        assert app._stt_mic_source() is app._audio_recorder

        app._recover_aec_if_dead()

        dead_aec.stop.assert_called_once()
        assert app._aec_capture is fresh_aec
        assert app._rotation_pending is False
        # Post-condition (only holds with the fix): STT is back on cleaned mic.
        assert app._stt_mic_source() is fresh_aec


@patch("scarecrow.app.EchoCancelledCapture")
async def test_recover_aec_if_dead_noop_when_alive(mock_aec_cls) -> None:
    """A healthy AEC capture is never torn down or rebuilt."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        live_aec = _mock_aec(is_alive=True)
        app._aec_capture = live_aec
        _install_sync_teardown(app)

        app._recover_aec_if_dead()

        live_aec.stop.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._aec_capture is live_aec


@patch("scarecrow.app.EchoCancelledCapture")
async def test_recover_aec_if_dead_noop_when_muted(mock_aec_cls) -> None:
    """Muted mic: the AEC stream is intentionally paused — do not rebuild."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._mic_muted = True
        _install_sync_teardown(app)

        app._recover_aec_if_dead()

        dead_aec.stop.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._aec_capture is dead_aec


@patch("scarecrow.app.EchoCancelledCapture")
async def test_recover_aec_if_dead_noop_when_rotation_pending(mock_aec_cls) -> None:
    """A teardown/rebuild already owns the recorders — must not race it."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._rotation_pending = True
        _install_sync_teardown(app)

        app._recover_aec_if_dead()

        dead_aec.stop.assert_not_called()
        mock_aec_cls.assert_not_called()
        assert app._aec_capture is dead_aec


@patch("scarecrow.app.EchoCancelledCapture")
async def test_recover_aec_if_dead_noop_when_disabled(mock_aec_cls) -> None:
    """AEC feature off: never construct or touch AEC."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._aec_enabled = False
        _install_sync_teardown(app)

        app._recover_aec_if_dead()

        dead_aec.stop.assert_not_called()
        mock_aec_cls.assert_not_called()


@patch("scarecrow.app.EchoCancelledCapture")
async def test_recover_aec_if_dead_backoff_blocks_immediate_second_rebuild(
    mock_aec_cls,
) -> None:
    """Backoff: a persistently-dead aggregate must not churn a rebuild per tick.

    After one rebuild, a still-dead capture within _DEVICE_LOSS_THRESHOLD is
    left alone — the fresh CoreAudio aggregate build is expensive.
    """
    first_fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = first_fresh

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        _install_sync_teardown(app)

        app._recover_aec_if_dead()
        assert app._aec_capture is first_fresh
        assert mock_aec_cls.call_count == 1

        # Simulate the fresh capture also going dead immediately; the next tick
        # is inside the backoff window, so no second rebuild is dispatched.
        first_fresh.is_alive = False
        mock_aec_cls.reset_mock()
        second_fresh = _mock_aec(is_alive=True)
        mock_aec_cls.return_value = second_fresh

        app._recover_aec_if_dead()

        mock_aec_cls.assert_not_called()
        assert app._aec_capture is first_fresh


@patch("scarecrow.app.EchoCancelledCapture")
async def test_recover_aec_if_dead_retries_after_failed_rebuild_left_none(
    mock_aec_cls,
) -> None:
    """A failed rebuild (``_err`` sets ``_aec_capture=None``) must not
    permanently disable recovery: a later tick past the backoff rebuilds a
    fresh capture rather than short-circuiting on ``aec is None`` forever."""
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        # Post-_err state: no capture at all, backoff already elapsed.
        app._aec_capture = None
        app._last_aec_rebuild_time = 0.0
        _install_sync_teardown(app)

        app._recover_aec_if_dead()

        mock_aec_cls.assert_called_once()
        assert app._aec_capture is fresh_aec
        assert app._stt_mic_source() is fresh_aec


@patch("scarecrow.app.EchoCancelledCapture")
async def test_recover_aec_if_dead_none_still_respects_backoff(mock_aec_cls) -> None:
    """A None capture (post-_err) is still throttled by the backoff window —
    a just-failed rebuild does not immediately re-dispatch the next tick."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        app._aec_capture = None
        app._last_aec_rebuild_time = time.monotonic()  # within backoff window
        _install_sync_teardown(app)

        app._recover_aec_if_dead()

        mock_aec_cls.assert_not_called()
        assert app._aec_capture is None


@patch("scarecrow.app.EchoCancelledCapture")
async def test_recover_aec_if_dead_warns_once_across_persistent_failure(
    mock_aec_cls,
) -> None:
    """A persistently-dead aggregate must warn once per failure episode, not
    once per retry.

    Without the fix, ``_done`` resets the warn latch on every rebuild whose
    *construction* didn't raise — but a genuinely wedged device (bad driver,
    no real callbacks) constructs fine each time and simply goes dead again
    a tick later, so the naive reset would re-fire ``_warn_transcript`` every
    backoff window for the rest of the session. The latch must only clear
    when a later tick observes the capture ACTUALLY alive.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        _install_sync_teardown(app)
        app._warn_transcript = MagicMock()

        # First retry: dead -> rebuild "succeeds" (no exception) but the
        # fresh object is immediately dead too (the wedge survives rebuild).
        mock_aec_cls.return_value = _mock_aec(is_alive=False)
        app._recover_aec_if_dead()
        assert app._warn_transcript.call_count == 1
        assert app._aec_recovery_failing is True

        # Second retry, backoff elapsed: still dead -> must NOT re-warn.
        app._last_aec_rebuild_time = 0.0
        mock_aec_cls.return_value = _mock_aec(is_alive=False)
        app._recover_aec_if_dead()
        assert mock_aec_cls.call_count == 2
        assert app._warn_transcript.call_count == 1

        # Recovery actually lands: a later tick observes the capture alive,
        # clearing the latch so a FUTURE episode can warn again.
        app._aec_capture.is_alive = True
        app._recover_aec_if_dead()
        assert app._aec_recovery_failing is False

        # New episode: dead again -> warns again (latch was cleared above).
        app._aec_capture.is_alive = False
        app._last_aec_rebuild_time = 0.0
        mock_aec_cls.return_value = _mock_aec(is_alive=True)
        app._recover_aec_if_dead()
        assert app._warn_transcript.call_count == 2


@patch("scarecrow._coreaudio.list_device_ids")
@patch("scarecrow.app.EchoCancelledCapture")
async def test_tick_drives_aec_recovery_for_dead_capture(
    mock_aec_cls, mock_list_ids
) -> None:
    """Wiring guard: the live poll loop ``_tick`` must invoke recovery.

    All the other recover tests call ``_recover_aec_if_dead`` directly, so they
    stay green even if the ``self._recover_aec_if_dead()`` call is dropped from
    ``_tick`` — leaving the fix dead code and the bleed silently restored. This
    test drives the real ``_tick`` in the exact 12-52s failure shape: device
    topology stable (so ``_sync_audio_devices_if_stale`` returns False) and the
    raw recorder healthy (so ``_check_device_loss`` early-returns without
    restarting), with only the AEC capture dead. Recovery must still fire.
    Deleting the ``_tick`` call regresses this test.
    """
    fresh_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh_aec
    # Stable CoreAudio topology: live count == cached count -> no device refresh.
    mock_list_ids.return_value = [0, 1, 2, 3, 4]

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        app._recording_start_time = time.monotonic()  # _elapsed ~= 0
        app._ca_device_count = 5  # matches len(mock_list_ids) -> topology unchanged
        session = MagicMock()
        session.write_failed = False
        app._session = session
        _install_sync_teardown(app)

        # Pre-condition: dead AEC -> STT silently on the raw mic (the bug).
        assert app._stt_mic_source() is app._audio_recorder

        app._tick()

        # _check_device_loss took the healthy-recorder early return (no restart)
        # and recovery still ran off the same tick.
        app._audio_recorder.restart_stream.assert_not_called()
        dead_aec.stop.assert_called_once()
        assert app._aec_capture is fresh_aec
        assert app._stt_mic_source() is fresh_aec
