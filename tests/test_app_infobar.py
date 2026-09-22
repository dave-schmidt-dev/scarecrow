"""InfoBar rendering and widget configuration tests."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from textual.containers import VerticalScroll

from scarecrow import config
from scarecrow.app import BATCH_INTERVAL_SECONDS, AppState, InfoBar, ScarecrowApp
from scarecrow.config import Config
from tests.helpers import _app, _mock_recorder

# ---------------------------------------------------------------------------
# 1. Grid scroll and overlay are present in two-column layout
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
async def test_mounting_app_never_writes_to_real_recordings(mock_recorder) -> None:
    """Regression: mounting the app must not create a session in ~/recordings.

    ``on_mount`` auto-starts recording once preflight passes, which builds a
    real ``Session`` under ``config.config.DEFAULT_RECORDINGS_DIR``. Before the
    conftest redirect fixture, that resolved to the user's real ~/recordings
    under the ``env -i`` suite runner, leaking abandoned session dirs. The
    recorder is mocked (no hardware) but ``Session`` stays real so this asserts
    the session lands inside the throwaway temp root, never the user's home.
    """
    mock_recorder.return_value = _mock_recorder()
    real = (Path.home() / "recordings").resolve()

    # The autouse guard must have steered the singleton away from ~/recordings.
    assert config.config.DEFAULT_RECORDINGS_DIR.resolve() != real

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause(delay=0.1)
        assert app._runtime_capture.resource_view.session is not None, (
            "on_mount auto-started a session"
        )
        session_dir = app._runtime_capture.resource_view.session.session_dir.resolve()
        assert real not in session_dir.parents
        assert config.config.DEFAULT_RECORDINGS_DIR.resolve() in session_dir.parents


async def test_grid_scroll_and_overlay_present() -> None:
    """The two-column layout must yield #grid-scroll and #overlay containers."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        grid_scroll = app.query_one("#grid-scroll", VerticalScroll)
        overlay = app.query_one("#overlay", VerticalScroll)
        assert grid_scroll is not None
        assert overlay is not None


# ---------------------------------------------------------------------------
# 4. Command palette is disabled
# ---------------------------------------------------------------------------


def test_enable_command_palette_is_false() -> None:
    """ENABLE_COMMAND_PALETTE must be False on ScarecrowApp."""
    assert ScarecrowApp.ENABLE_COMMAND_PALETTE is False


# ---------------------------------------------------------------------------
# 5. InfoBar shows word count, elapsed time, state, batch countdown
# ---------------------------------------------------------------------------


def test_info_bar_renders_idle_state() -> None:
    """InfoBar in IDLE renders the state label and time."""
    bar = InfoBar()
    bar._reactive_state = AppState.IDLE
    bar._reactive_elapsed = 0
    bar._reactive_word_count = 0
    bar._reactive_batch_countdown = BATCH_INTERVAL_SECONDS

    text = bar.render().plain
    assert "IDLE" in text
    assert "00:00:00" in text
    assert "0" in text  # word count
    assert "words" in text


def test_info_bar_renders_word_count() -> None:
    """InfoBar must display the current word count."""
    bar = InfoBar()
    bar._reactive_state = AppState.RECORDING
    bar._reactive_elapsed = 0
    bar._reactive_word_count = 42
    bar._reactive_batch_countdown = BATCH_INTERVAL_SECONDS
    bar._reactive_peak_level = 0.0

    text = bar.render().plain
    assert "42" in text
    assert "words" in text


def test_info_bar_renders_elapsed_time() -> None:
    """InfoBar must format elapsed seconds as HH:MM:SS."""
    bar = InfoBar()
    bar._reactive_state = AppState.IDLE
    bar._reactive_elapsed = 3661  # 1h 1m 1s
    bar._reactive_word_count = 0
    bar._reactive_batch_countdown = BATCH_INTERVAL_SECONDS

    text = bar.render().plain
    assert "01:01:01" in text


def test_info_bar_renders_batch_countdown_when_recording() -> None:
    """InfoBar shows the batch countdown as a distinct status chip."""
    bar = InfoBar()
    bar._reactive_state = AppState.RECORDING
    bar._reactive_elapsed = 0
    bar._reactive_word_count = 0
    bar._reactive_batch_countdown = 17
    bar._reactive_peak_level = 0.0

    text = bar.render().plain
    assert "[buf 17s]" in text


def test_info_bar_hides_batch_countdown_when_idle() -> None:
    """InfoBar must NOT show batch countdown when not recording."""
    bar = InfoBar()
    bar._reactive_state = AppState.IDLE
    bar._reactive_elapsed = 0
    bar._reactive_word_count = 0
    bar._reactive_batch_countdown = 17

    text = bar.render().plain
    assert "batch" not in text


async def test_tick_does_not_decrement_batch_countdown() -> None:
    """_tick must not decrement _batch_countdown — only the VAD poll sets it.

    Regression: BUG-20260328-buffer-time-jitter. The 1-second tick was
    decrementing the countdown independently, fighting the VAD poll and
    causing visible jitter in the buffer time display.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._batch_countdown = 10
        app._recording_start_time = None
        app._runtime_capture.update_resources(mic=None)
        app._tick()
        assert app._batch_countdown == 10


def test_info_bar_renders_recording_state_label() -> None:
    """InfoBar in RECORDING state must show 'REC' label."""
    bar = InfoBar()
    bar._reactive_state = AppState.RECORDING
    bar._reactive_elapsed = 0
    bar._reactive_word_count = 0
    bar._reactive_batch_countdown = BATCH_INTERVAL_SECONDS
    bar._reactive_peak_level = 0.0

    text = bar.render().plain
    assert "REC" in text


def test_info_bar_renders_paused_state_label() -> None:
    """InfoBar in PAUSED state must show 'PAUSED' label."""
    bar = InfoBar()
    bar._reactive_state = AppState.PAUSED
    bar._reactive_elapsed = 0
    bar._reactive_word_count = 0
    bar._reactive_batch_countdown = BATCH_INTERVAL_SECONDS

    text = bar.render().plain
    assert "PAUSED" in text


def test_info_bar_peak_level_renders() -> None:
    """InfoBar in RECORDING state must render an audio level bar character."""
    bar = InfoBar()
    bar._reactive_state = AppState.RECORDING
    bar._reactive_elapsed = 0
    bar._reactive_word_count = 0
    bar._reactive_batch_countdown = BATCH_INTERVAL_SECONDS
    bar._reactive_peak_level = 0.5

    text = bar.render().plain
    bars = "▁▂▃▄▅▆▇█"
    assert any(ch in text for ch in bars)


# ---------------------------------------------------------------------------
# M1: daemon Busy skip counter (INV-6) — visible only once a skip has happened,
# so the default (no backpressure) bar stays unchanged.
# ---------------------------------------------------------------------------


def test_info_bar_hides_busy_indicator_by_default() -> None:
    """No daemon Busy skip has happened — the bar renders no busy marker."""
    bar = InfoBar()
    bar._reactive_state = AppState.IDLE
    bar._reactive_elapsed = 0
    bar._reactive_word_count = 0
    bar._reactive_batch_countdown = BATCH_INTERVAL_SECONDS

    text = bar.render().plain
    assert "busy" not in text


def test_info_bar_shows_busy_indicator_after_skip() -> None:
    """A recorded daemon Busy skip renders a visible counter chip."""
    bar = InfoBar()
    bar._reactive_state = AppState.IDLE
    bar._reactive_elapsed = 0
    bar._reactive_word_count = 0
    bar._reactive_batch_countdown = BATCH_INTERVAL_SECONDS
    bar._reactive_daemon_busy_count = 3

    text = bar.render().plain
    assert "[daemon busy x3]" in text


@pytest.mark.parametrize("terminal_width", (60, 120))
async def test_info_bar_status_chips_render_at_narrow_and_wide_widths(
    terminal_width: int,
) -> None:
    """Both transient recorder signals remain visible in responsive layouts."""
    app = ScarecrowApp(cfg=Config())
    async with app.run_test(size=(terminal_width, 24)) as pilot:
        bar = app.query_one(InfoBar)
        bar.state = AppState.RECORDING
        bar.batch_countdown = 17
        bar.daemon_busy_count = 3
        await pilot.pause()

        text = bar.render().plain
        assert "[buf 17s]" in text
        assert "[daemon busy x3]" in text


async def test_daemon_busy_tick_is_visible_in_info_bar() -> None:
    """A daemon Busy skip must reach the InfoBar as a visible counter (INV-6).

    Busy is intentionally not a failure (PM-3 tick-skip), but it must not be
    silently invisible either. This drives the skip through the same
    call_from_thread marshaling as _on_batch_result/_on_transcriber_error
    (INV-3) and asserts the render — not a grep.
    """
    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause(delay=0.1)
        bar = app.query_one(InfoBar)
        assert bar.daemon_busy_count == 0
        assert "busy" not in bar.render().plain

        thread = threading.Thread(target=app._on_daemon_busy, args=("mic",))
        thread.start()
        await pilot.pause(delay=0.1)
        thread.join(timeout=1)

        assert bar.daemon_busy_count == 1
        assert "busy" in bar.render().plain


# ---------------------------------------------------------------------------
# Task 1.3(d): _sync_info_bar wiring — drive app state THROUGH the method
# ---------------------------------------------------------------------------


async def test_sync_info_bar_wires_app_state_through_method() -> None:
    """_sync_info_bar must be the wiring point from app state to InfoBar
    reactives.

    The render tests above set InfoBar reactives directly, bypassing
    _sync_info_bar entirely. This test instead sets APP state and calls
    _sync_info_bar() itself, then asserts the InfoBar reflects it — so a
    regression that drops or misroutes a field inside _sync_info_bar fails
    here even though the render-level tests above would still pass.
    """
    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause(delay=0.1)

        bar = app.query_one(InfoBar)

        app._reactive_state = AppState.RECORDING
        app._elapsed = 321
        app._word_count = 55
        app._batch_countdown = 9
        app._status_message = "wired"
        app._status_is_error = True
        app._mic_muted = True
        app._sys_muted = True
        app._daemon_busy_count = 6
        app._runtime_capture.update_resources(mic=MagicMock(peak_level=0.42))
        app._runtime_capture.update_resources(system=MagicMock(rms_level=0.24))

        app._sync_info_bar()

        assert bar.state is AppState.RECORDING
        assert bar.elapsed == 321
        assert bar.word_count == 55
        assert bar.batch_countdown == 9
        assert bar.status_message == "wired"
        assert bar.status_is_error is True
        assert bar.peak_level == 0.42
        assert bar.sys_peak_level == 0.24
        assert bar.has_sys_audio is True
        assert bar.mic_muted is True
        assert bar.sys_muted is True
        assert bar.daemon_busy_count == 6
