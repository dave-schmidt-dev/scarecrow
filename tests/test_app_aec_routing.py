"""Signal-level AEC (Stage C, Step 3.3) routing-chokepoint tests.

Covers the app.py wiring added on top of the already-tested
``EchoCancelledCapture`` (``scarecrow/aec_capture.py``, tests in
``tests/test_aec_capture.py``): the ``_stt_mic_source`` selection primitive
every mic drain routes through, the per-tick raw-buffer discard guard
(PM-3), ``_shutdown_context``'s resolved-source field, and final AEC
teardown (CR-4). See the integration contract at
``~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-stepC-integration-contract.md``.

The feature is additive and default-off (``Config.AEC_ENABLED`` /
``SCARECROW_AEC``); every test here drives ``_aec_enabled``/``_aec_capture``
directly rather than relying on environment state, so these tests are
independent of whatever ``SCARECROW_AEC`` happens to be set to in CI.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from scarecrow.app import ScarecrowApp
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
