"""Context menu, click-to-mute, and mute transcript event tests."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from textual.widgets import OptionList

from scarecrow.app import AppState, ContextMenuScreen, InfoBar, ScarecrowApp
from scarecrow.audio_tap import AudioProcess
from tests.helpers import _mock_recorder, _mock_sys_capture, _sys_app


@pytest.fixture(autouse=True)
def _stable_device_topology():
    """Freeze the live CoreAudio device count for every test in this file.

    ``ScarecrowApp._snapshot_device_count`` / ``_sync_audio_devices_if_stale``
    call the real ``scarecrow._coreaudio.list_device_ids`` — it is not mocked
    anywhere in this file — and baseline against however many audio devices
    the host happens to report at that instant. On real hardware that count
    can drift by one within milliseconds (Bluetooth/AirPlay reconnects,
    Continuity Camera, etc.), which intermittently trips the tick-driven
    staleness-refresh path in ``_check_device_loss``. That refresh then calls
    the real (also unmocked) ``sounddevice.query_devices()`` to re-resolve the
    sys-tap device; since no device is ever literally named "scarecrow tap" on
    the test host, ``_find_tap_index`` returns ``None``, the refresh drops
    ``_tap_handle``, and the sys-source menu section vanishes out from under
    assertions in this file — a flake driven by host hardware state, not
    application logic (see HISTORY 2026-07-18).

    No test in this file exercises the staleness-refresh mechanism on
    purpose, so pinning the reported device count to a fixed value keeps
    ``_sync_audio_devices_if_stale`` a deterministic no-op here.
    """
    with patch("scarecrow._coreaudio.list_device_ids", return_value=[0, 1, 2, 3]):
        yield


def _option_list_ids(option_list: OptionList) -> list[str]:
    """Return the IDs of every option in an OptionList (skipping None ids).

    Uses Textual's public ``get_option_at_index`` / ``option_count`` rather
    than the private ``_options`` attribute, so this stays stable across
    Textual upgrades.
    """
    return [
        opt.id
        for opt in (
            option_list.get_option_at_index(i) for i in range(option_list.option_count)
        )
        if opt.id
    ]


# ---------------------------------------------------------------------------
# InfoBar click-to-mute
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_infobar_click_mic_region_toggles_mute(
    mock_session, mock_rec, mock_sac
) -> None:
    """Clicking the mic region of the InfoBar toggles mic mute."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._mic_muted is False
        bar = app.query_one("#info-bar", InfoBar)
        # Regions are set during render; mic region should be non-empty
        mic_s, mic_e = bar._mic_region
        assert mic_e > mic_s, "mic region should be non-empty after render"
        # Simulate click in the mic region
        bar.on_click(MagicMock(x=mic_s, y=0, button=1))
        assert app._mic_muted is True


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_infobar_click_sys_region_toggles_mute(
    mock_session, mock_rec, mock_sac
) -> None:
    """Clicking the sys region of the InfoBar toggles sys mute."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test(size=(120, 24)) as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._sys_muted is False
        bar = app.query_one("#info-bar", InfoBar)
        sys_s, sys_e = bar._sys_region
        assert sys_e > sys_s, "sys region should be non-empty with wide terminal"
        bar.on_click(MagicMock(x=sys_s, y=0, button=1))
        assert app._sys_muted is True


# ---------------------------------------------------------------------------
# Mute/unmute transcript events
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_mic_writes_transcript_event(
    mock_session, mock_rec, mock_sac
) -> None:
    """action_mute_mic() writes a mute event to the session transcript."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        session.append_event.reset_mock()
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app.action_mute_mic()
        # Find the mute event among calls
        mute_calls = [
            c
            for c in session.append_event.call_args_list
            if c[0][0].get("type") == "mute" and c[0][0].get("source") == "mic"
        ]
        assert len(mute_calls) == 1


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_unmute_sys_writes_transcript_event(
    mock_session, mock_rec, mock_sac
) -> None:
    """Unmuting sys writes an unmute event to the session transcript."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app.action_mute_sys()  # mute
        session.append_event.reset_mock()
        app.action_mute_sys()  # unmute
        unmute_calls = [
            c
            for c in session.append_event.call_args_list
            if c[0][0].get("type") == "unmute" and c[0][0].get("source") == "sys"
        ]
        assert len(unmute_calls) == 1


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_launch_flag_mute_writes_transcript_event(
    mock_session, mock_rec, mock_sac
) -> None:
    """--sys-only flag writes initial mute event for mic at recording start."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session

    async with _sys_app(mic_muted=True).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        mute_calls = [
            c
            for c in session.append_event.call_args_list
            if c[0][0].get("type") == "mute" and c[0][0].get("source") == "mic"
        ]
        assert len(mute_calls) == 1


# ---------------------------------------------------------------------------
# Context menu — _handle_context_menu unit tests
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_context_menu_toggle_mute_mic(mock_session, mock_rec, mock_sac) -> None:
    """Context menu 'toggle_mute' for mic calls action_mute_mic."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._mic_muted is False
        app._handle_context_menu("mic:toggle_mute")
        assert app._mic_muted is True


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_context_menu_toggle_mute_sys(mock_session, mock_rec, mock_sac) -> None:
    """Context menu 'toggle_mute' for sys calls action_mute_sys."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._sys_muted is False
        app._handle_context_menu("sys:toggle_mute")
        assert app._sys_muted is True


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_context_menu_vad_presets_mic(mock_session, mock_rec, mock_sac) -> None:
    """Each VAD preset mutates the correct mic config fields."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        for preset, gain in ScarecrowApp._MIC_PRESETS.items():
            app._handle_context_menu(f"mic:vad_{preset}")
            assert app._vad_sensitivity == preset
            assert gain == app._cfg.MIC_GAIN


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_context_menu_vad_presets_sys(mock_session, mock_rec, mock_sac) -> None:
    """Each VAD preset mutates the correct sys config fields."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        for preset, gain in ScarecrowApp._SYS_PRESETS.items():
            app._handle_context_menu(f"sys:vad_{preset}")
            assert app._sys_vad_sensitivity == preset
            assert gain == app._cfg.SYS_GAIN


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_context_menu_dismiss_no_action(mock_session, mock_rec, mock_sac) -> None:
    """Dismissing the context menu (None result) does nothing."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        original_threshold = app._cfg.VAD_SILENCE_THRESHOLD
        app._handle_context_menu(None)
        assert original_threshold == app._cfg.VAD_SILENCE_THRESHOLD
        assert app._mic_muted is False


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_context_menu_push_select_dismiss(
    mock_session, mock_rec, mock_sac
) -> None:
    """Pushing the context menu, selecting an option, and dismissing does not crash."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._mic_muted is False

        # Open the combined menu via action (same as Ctrl+V binding)
        app.action_vad_menu()
        await pilot.pause(delay=0.3)
        assert any(isinstance(s, ContextMenuScreen) for s in app.screen_stack), (
            "ContextMenuScreen should be on the stack"
        )

        # Move past the header and select Mute Mic
        option_list = app.screen.query_one(OptionList)
        option_list.action_cursor_down()
        option_list.action_select()
        await pilot.pause(delay=0.3)

        # Screen should be dismissed without crash
        assert not any(isinstance(s, ContextMenuScreen) for s in app.screen_stack), (
            "ContextMenuScreen should be dismissed"
        )


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_context_menu_escape_dismiss(mock_session, mock_rec, mock_sac) -> None:
    """Pressing Escape dismisses the context menu without action."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        app.action_vad_menu()
        await pilot.pause(delay=0.3)
        assert any(isinstance(s, ContextMenuScreen) for s in app.screen_stack)

        await pilot.press("escape")
        await pilot.pause(delay=0.3)
        assert not any(isinstance(s, ContextMenuScreen) for s in app.screen_stack), (
            "Escape should dismiss the menu"
        )
        assert app._mic_muted is False  # no action taken


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_click_inputs_chip_opens_menu(mock_session, mock_rec, mock_sac) -> None:
    """Left-click on the `[⚙ Inputs]` chip opens the combined context menu.

    This replaces the right-click affordance, which iTerm2 and other terminals
    intercept before passing mouse-reporting events to the app. The chip is
    the discoverable, terminal-portable way to reach the Input picker.
    """
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        bar = app.query_one("#info-bar", InfoBar)
        in_s, in_e = bar._inputs_region
        assert in_e > in_s, "inputs region should be non-empty while recording"
        bar.on_click(MagicMock(x=in_s, y=0, button=1))
        await pilot.pause(delay=0.3)
        assert app._mic_muted is False, "inputs click must not mute"
        assert any(isinstance(s, ContextMenuScreen) for s in app.screen_stack), (
            "click on Inputs chip should open ContextMenuScreen"
        )


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_right_click_is_noop(mock_session, mock_rec, mock_sac) -> None:
    """Right-click is a silent no-op; menu is reached via the Inputs chip or Ctrl+V.

    iTerm2 intercepts right-click before mouse-reporting forwards it, so the
    prior handler fired inconsistently. Regression-guards that we don't
    accidentally resurrect a partially-working path.
    """
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        bar = app.query_one("#info-bar", InfoBar)
        mic_s, _mic_e = bar._mic_region
        bar.on_click(MagicMock(x=mic_s, y=0, button=3))
        await pilot.pause(delay=0.1)
        assert app._mic_muted is False
        assert not any(isinstance(s, ContextMenuScreen) for s in app.screen_stack), (
            "right-click must not open the menu"
        )


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_middle_click_mic_region_ignored(
    mock_session, mock_rec, mock_sac
) -> None:
    """Middle-click (button=2) on the mic region is a no-op."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        bar = app.query_one("#info-bar", InfoBar)
        mic_s, mic_e = bar._mic_region
        assert mic_e > mic_s
        bar.on_click(MagicMock(x=mic_s, y=0, button=2))
        await pilot.pause(delay=0.1)
        assert app._mic_muted is False
        assert not any(isinstance(s, ContextMenuScreen) for s in app.screen_stack), (
            "middle-click should not open the menu"
        )


def test_ctrl_v_binding_label_advertises_menu() -> None:
    """The Ctrl+V binding label must signal that it opens a menu, not only mute/gain.

    Regression: users searching the footer for an input-device picker found only
    'Mute/Gain' and assumed no such feature existed (HISTORY 2026-05-13).
    """
    bindings = {b.key: b for b in ScarecrowApp.BINDINGS}
    assert "ctrl+v" in bindings, "ctrl+v binding must exist"
    label = bindings["ctrl+v"].description
    assert label == "Audio menu", (
        f"Expected ctrl+v footer label to be 'Audio menu', got {label!r}"
    )


# ---------------------------------------------------------------------------
# Context menu — sys-source section (Task 2.2)
# ---------------------------------------------------------------------------


def _fake_processes() -> list[AudioProcess]:
    return [
        AudioProcess(
            pid=1234,
            bundle_id="us.zoom.xos",
            display_name="Xos",
            is_running_output=True,
            audio_object_id=101,
        ),
        AudioProcess(
            pid=5678,
            bundle_id="com.tinyspeck.slack",
            display_name="Slack",
            is_running_output=False,
            audio_object_id=202,
        ),
    ]


@patch("scarecrow.audio_tap.list_audio_processes", side_effect=_fake_processes)
@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_context_menu_sys_source_section_present_when_capture_active(
    mock_session, mock_rec, mock_sac, mock_list
) -> None:
    """Sys-source section appears when both _sys_capture and _tap_handle are set."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._sys_capture is not None and app._tap_handle is not None

        app.action_vad_menu()
        await pilot.pause(delay=0.3)
        screen = app.screen
        assert isinstance(screen, ContextMenuScreen)

        option_list = screen.query_one(OptionList)
        ids = _option_list_ids(option_list)
        # Header + System-wide + 2 processes
        assert "_header_sys_source" in ids
        assert "sys_focus:none" in ids
        assert "sys_focus:1234" in ids
        assert "sys_focus:5678" in ids


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_context_menu_sys_source_section_absent_without_tap(
    mock_session, mock_rec, mock_sac
) -> None:
    """Sys-source section hidden when _tap_handle is None (no sys audio at launch)."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    # _sys_app default passes a tap_handle; override to None.
    async with _sys_app(tap_handle=None).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._tap_handle is None

        app.action_vad_menu()
        await pilot.pause(delay=0.3)
        screen = app.screen
        assert isinstance(screen, ContextMenuScreen)

        option_list = screen.query_one(OptionList)
        ids = _option_list_ids(option_list)
        assert "_header_sys_source" not in ids
        assert "sys_focus:none" not in ids


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_context_menu_sys_source_section_absent_when_capture_none_with_tap(
    mock_session, mock_rec, mock_sac
) -> None:
    """CR-2 regression: section hidden when tap exists but _sys_capture is None."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        # Force the CR-2 state: tap exists but capture went None
        app._sys_capture = None
        assert app._tap_handle is not None and app._sys_capture is None

        app.action_vad_menu()
        await pilot.pause(delay=0.3)
        screen = app.screen
        assert isinstance(screen, ContextMenuScreen)

        option_list = screen.query_one(OptionList)
        ids = _option_list_ids(option_list)
        assert "_header_sys_source" not in ids


# ---------------------------------------------------------------------------
# Context menu — sys_focus dispatch
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_handle_context_menu_dispatches_sys_focus_pid(
    mock_session, mock_rec, mock_sac
) -> None:
    """Selecting 'sys_focus:1234' calls action_sys_focus(1234)."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        with patch.object(app, "action_sys_focus") as mock_action:
            app._handle_context_menu("sys_focus:1234")
        mock_action.assert_called_once_with(1234)


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_handle_context_menu_dispatches_sys_focus_none(
    mock_session, mock_rec, mock_sac
) -> None:
    """Selecting 'sys_focus:none' calls action_sys_focus(None)."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        with patch.object(app, "action_sys_focus") as mock_action:
            app._handle_context_menu("sys_focus:none")
        mock_action.assert_called_once_with(None)


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_handle_context_menu_malformed_sys_focus_is_silent_noop(
    mock_session, mock_rec, mock_sac
) -> None:
    """'sys_focus:abc' (non-integer PID) logs a warning; action_sys_focus not called.

    Regression guard: a badly-formed option ID must not crash the app or
    trigger a focus rotation.
    """
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        with patch.object(app, "action_sys_focus") as mock_action:
            app._handle_context_menu("sys_focus:abc")
        mock_action.assert_not_called()


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_handle_context_menu_dispatches_input_device(
    mock_session, mock_rec, mock_sac
) -> None:
    """Selecting 'input_device:7' calls _switch_input_device(7)."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        with patch.object(app, "_switch_input_device") as mock_switch:
            app._handle_context_menu("input_device:7")
        mock_switch.assert_called_once_with(7)
