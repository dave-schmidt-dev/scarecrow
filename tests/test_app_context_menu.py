"""Context menu, click-to-mute, and mute transcript event tests."""

from __future__ import annotations

import threading
from dataclasses import replace
from unittest.mock import MagicMock, patch

from textual.widgets import OptionList

from scarecrow.app import AppState, ContextMenuScreen, InfoBar, ScarecrowApp
from scarecrow.capture_devices import DeviceRebuildTransaction
from scarecrow.capture_lifecycle import OperationKind, _dispatch_rebuild_operation
from tests.helpers import _mock_recorder, _mock_sys_capture, _sys_app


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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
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


# ---------------------------------------------------------------------------
# Context menu — sys_focus dispatch
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_handle_context_menu_dispatches_input_device(
    mock_session, mock_rec, mock_sac
) -> None:
    """Selecting 'input_device:7' routes through the supported device helper."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        with patch("scarecrow.devices._switch_input_device_for_app") as mock_switch:
            app._handle_context_menu("input_device:7")
            await pilot.pause()
        mock_switch.assert_called_once_with(app, 7)


def _input_device_query(index=None):
    """Return a stable device table containing the requested test microphone."""
    if index is not None:
        return {"name": "Test microphone", "max_input_channels": 1}
    return [
        *[{"name": "Output only", "max_input_channels": 0} for _ in range(7)],
        {"name": "Test microphone", "max_input_channels": 1},
    ]


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_context_menu_switch_rebuilds_on_selected_input_device(
    mock_session, mock_rec, mock_sac
) -> None:
    """The deferred rebuild opens the recorder on the selected device."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()
    replacement = _mock_recorder()
    replacement_devices: list[int] = []
    # The healthy fresh AEC becomes the STT mic source after the switch, so
    # it needs the same inert drain surface as the capture mocks.
    fresh_aec = _mock_sys_capture()
    fresh_aec._handle = None

    def recorder_factory(**kwargs):
        replacement_devices.append(kwargs["device"])
        return replacement

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._factories = replace(
            app._factories,
            recorder_factory=recorder_factory,
            aec_factory=lambda **_kwargs: fresh_aec,
        )
        app.notify = MagicMock()

        with patch("sounddevice.query_devices", side_effect=_input_device_query):
            app._handle_context_menu("input_device:7")
            await pilot.pause(delay=0.3)

        assert replacement_devices == [7]
        assert app._capture_busy is False
        app.notify.assert_called_once_with("Input switched: Test microphone", timeout=4)


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_context_menu_switch_failure_clears_busy_without_native_success_event(
    mock_session, mock_rec, mock_sac
) -> None:
    """A failed deferred rebuild reaches the TUI error callback exactly once."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()
    requested_devices: list[int] = []

    def failing_recorder_factory(**kwargs):
        requested_devices.append(kwargs["device"])
        raise RuntimeError("new recorder failed")

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._factories = replace(
            app._factories,
            recorder_factory=failing_recorder_factory,
        )
        app._runtime_owner.drain_events()

        with patch("sounddevice.query_devices", side_effect=_input_device_query):
            app._handle_context_menu("input_device:7")
            await pilot.pause(delay=0.3)

        assert requested_devices == [7]
        assert app._capture_busy is False
        assert app._status_is_error is True
        assert "Failed to switch to Test microphone" in app._status_message
        assert all(
            event.payload.get("text") != "Input device switched"
            for event in app._runtime_owner.drain_events()
        )


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_context_menu_switch_aborts_if_recording_stops_before_rebuild_admission(
    mock_session, mock_rec, mock_sac
) -> None:
    """A deferred switch must not admit a rebuild after recording has stopped."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    session = MagicMock()
    mock_session.return_value = session

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        with patch("sounddevice.query_devices", side_effect=_input_device_query):
            app._handle_context_menu("input_device:7")
            admitted_generation = app._runtime_owner.lifecycle.generation
            app.state = AppState.IDLE
            await pilot.pause()

        assert app._capture_busy is False
        assert app._runtime_owner.lifecycle.generation == admitted_generation
        assert any(
            call.args[0].get("type") == "device_switch_gap"
            and call.args[0].get("phase") == "end"
            and call.args[0].get("outcome") == "aborted"
            for call in session.append_event.call_args_list
        )


async def test_rebuild_busy_rejection_on_loop_delivers_error_once() -> None:
    """Busy admission reports through the loop without call_from_thread."""
    from tests.helpers import _app

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        blocker = threading.Event()
        started = threading.Event()

        def hold_lease(_token) -> None:
            started.set()
            blocker.wait(timeout=1)

        app._runtime_owner.dispatch_capture_operation(
            OperationKind.COMMAND,
            hold_lease,
            operation_id="context-menu-busy-holder",
        )
        await pilot.pause(delay=0.1)
        assert started.is_set()

        errors: list[Exception] = []
        transaction = DeviceRebuildTransaction(
            prepare=lambda: object(), label="context menu busy rejection"
        )
        _dispatch_rebuild_operation(
            app,
            OperationKind.DEVICE_SWITCH,
            transaction,
            lambda _prepared: None,
            errors.append,
            operation_id="context-menu-busy-rebuild",
            label="context menu busy rejection",
        )
        assert len(errors) == 1

        blocker.set()
        await pilot.pause(delay=0.1)
        assert len(errors) == 1
