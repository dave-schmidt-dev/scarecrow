"""Textual TUI application for Scarecrow."""

from __future__ import annotations

import contextlib
import functools
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import (
    Future,
    ThreadPoolExecutor,
)
from concurrent.futures import (
    TimeoutError as FuturesTimeoutError,
)
from datetime import datetime
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from rich.console import Group
from rich.markup import escape
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.events import Click, Resize
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.widgets import Footer, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from scarecrow import config
from scarecrow.config import Config
from scarecrow.echo_filter import EchoFilter
from scarecrow.recorder import AudioRecorder
from scarecrow.session import Session, resolve_audio_path
from scarecrow.transcriber import TranscriberBindings
from scarecrow.two_column_view import TwoColumnView

if TYPE_CHECKING:
    from scarecrow.sys_audio import SystemAudioCapture
    from scarecrow.transcriber import Transcriber

log = logging.getLogger(__name__)


BATCH_INTERVAL_SECONDS = config.BATCH_INTERVAL
RICHLOG_MAX_LINES = 500

_BT_KEYWORDS = (
    "airpod",
    "beats",
    "bose",
    "jabra",
    "sony",
    "jbl",
    "sennheiser",
    "plantronics",
    "poly",
    "anker",
    "nothing ear",
    "galaxy bud",
)


def _is_bluetooth_input() -> tuple[bool, str]:
    """Return (is_bt, device_name) for the current default input device.

    Uses system_profiler SPBluetoothDataType for reliable transport-type
    detection; falls back to keyword matching if that fails.
    """
    import json as _json
    import subprocess

    import sounddevice as sd

    try:
        dev_info = sd.query_devices(sd.default.device[0])
        dev_name: str = (
            dev_info.get("name", "") if isinstance(dev_info, dict) else str(dev_info)
        )
    except Exception:
        return False, ""

    # Primary: CoreAudio transport type via system_profiler
    try:
        result = subprocess.run(
            ["system_profiler", "SPBluetoothDataType", "-json"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        data = _json.loads(result.stdout)
        bt_section = data.get("SPBluetoothDataType", [{}])[0]
        # Devices appear under various keys; check all device_title entries
        bt_devices = bt_section.get("device_title", [])
        bt_names = [next(iter(d.keys())) for d in bt_devices if isinstance(d, dict)]
        for bt_name in bt_names:
            if dev_name.startswith(bt_name) or bt_name.startswith(dev_name):
                return True, dev_name
        # system_profiler succeeded but device not found in BT list
        return False, dev_name
    except Exception:
        pass

    # Fallback: keyword match on device name
    low = dev_name.lower()
    if any(kw in low for kw in _BT_KEYWORDS):
        return True, dev_name
    return False, dev_name


class AppState(Enum):
    IDLE = auto()
    RECORDING = auto()
    PAUSED = auto()


_STATE_STYLE: dict[AppState, tuple[str, str, str]] = {
    AppState.IDLE: ("IDLE", "dim", ""),
    AppState.RECORDING: ("REC", "bold white on dark_red", "\U0001f3a4"),
    AppState.PAUSED: ("PAUSED", "bold black on yellow", ""),
}


class InfoBar(Static):
    """Top bar with state, elapsed time, word count, countdown, and status."""

    state: reactive[AppState] = reactive(AppState.IDLE)
    elapsed: reactive[int] = reactive(0)
    word_count: reactive[int] = reactive(0)
    batch_countdown: reactive[int] = reactive(BATCH_INTERVAL_SECONDS)
    status_message: reactive[str] = reactive("")
    status_is_error: reactive[bool] = reactive(False)
    peak_level: reactive[float] = reactive(0.0, always_update=True)
    sys_peak_level: reactive[float] = reactive(0.0, always_update=True)
    has_sys_audio: reactive[bool] = reactive(False)
    mic_muted: reactive[bool] = reactive(False)
    sys_muted: reactive[bool] = reactive(False)
    # M1: daemon Busy skip counter (INV-6). A Busy tick-skip is not a failure
    # (PM-3) but must stay visible rather than vanish as a silent tick — this
    # is only rendered once a skip has happened, so the default bar (no
    # backpressure) stays unchanged.
    daemon_busy_count: reactive[int] = reactive(0)

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self._mic_region: tuple[int, int] = (0, 0)
        self._sys_region: tuple[int, int] = (0, 0)
        self._inputs_region: tuple[int, int] = (0, 0)

    def _render_meter(
        self, raw: float, *, sys: bool = False
    ) -> tuple[str, str, str, str]:
        """Return (bar_char, color, meter_label, label_style) for a peak level."""
        import math

        bars = " ▁▂▃▄▅▆▇█"
        if raw < 0.003:
            scaled = 0.0
        else:
            db = 20 * math.log10(max(raw, 1e-6))
            # Mic: -46dB to -10dB (peak-based, loud speech)
            # Sys: -46dB to -6dB (RMS-based, normal speech ≈ 0.05-0.15 RMS)
            db_ceiling = -6 if sys else -10
            scaled = max(0.0, min(1.0, (db + 46) / (46 + db_ceiling)))
        idx = int(scaled * (len(bars) - 1))
        if scaled < 0.4:
            color = "green"
        elif scaled < 0.75:
            color = "yellow"
        else:
            color = "red"
        if scaled < 0.15:
            meter_label, label_style = "quiet", "dim"
        elif scaled < 0.4:
            meter_label, label_style = "low  ", "green"
        elif scaled < 0.75:
            meter_label, label_style = "norm ", "yellow"
        else:
            meter_label, label_style = "HIGH ", f"bold {color}"
        return bars[idx], color, meter_label, label_style

    def render(self) -> Text:
        label, style, icon = _STATE_STYLE[self.state]
        text = Text()
        text.append(f" {label} ", style=style)
        if icon:
            text.append(f" {icon}")
        width = self.size.width if self.size.width > 0 else 120
        if self.state is AppState.RECORDING:
            text.append(" ")
            mic_start = text.cell_len
            text.append("[", style="dim")
            text.append("mic ", style="dim")
            if self.mic_muted:
                text.append("MUTED", style="dim")
            else:
                bar_char, color, meter_label, label_style = self._render_meter(
                    self.peak_level
                )
                text.append(bar_char, style=color)
                text.append(f" {meter_label}", style=label_style)
            text.append("]", style="dim")
            self._mic_region = (mic_start, text.cell_len)
            if self.has_sys_audio and width >= 80:
                text.append(" ")
                sys_start = text.cell_len
                text.append("[", style="dim")
                text.append("sys ", style="dim")
                if self.sys_muted:
                    text.append("MUTED", style="dim")
                else:
                    sys_bar, sys_color, sys_meter_label, sys_label_style = (
                        self._render_meter(self.sys_peak_level, sys=True)
                    )
                    text.append(sys_bar, style=sys_color)
                    text.append(f" {sys_meter_label}", style=sys_label_style)
                text.append("]", style="dim")
                self._sys_region = (sys_start, text.cell_len)
            else:
                self._sys_region = (0, 0)
            text.append(" ")
            inputs_start = text.cell_len
            text.append("[⚙ Inputs]", style="dim")
            self._inputs_region = (inputs_start, text.cell_len)
        else:
            self._inputs_region = (0, 0)
        text.append("  ")

        h = self.elapsed // 3600
        m = (self.elapsed % 3600) // 60
        s = self.elapsed % 60
        text.append(f"{h:02d}:{m:02d}:{s:02d}", style="bold")
        text.append("  ")

        # Drop word count and batch countdown on narrow terminals
        if width >= 60:
            text.append(f"{self.word_count}", style="bold")
            text.append(" words", style="dim")
            text.append("  ")

        if self.state in (AppState.RECORDING, AppState.PAUSED) and width >= 50:
            label = "buf "
            text.append(label, style="dim")
            text.append(f"{self.batch_countdown}s", style="bold")

        if self.status_message:
            text.append("  ")
            text.append(
                self.status_message,
                style="bold red" if self.status_is_error else "dim",
            )

        # M1: daemon Busy skip counter — visible only once a skip has
        # happened, so the default (no backpressure) bar is unchanged.
        if self.daemon_busy_count:
            text.append("  ")
            text.append(f"daemon busy x{self.daemon_busy_count}", style="yellow")

        return text

    def on_click(self, event: Click) -> None:
        """Left-click chips: mic/sys toggle mute, Inputs opens the audio menu."""
        if event.button != 1:
            return
        x = event.x
        mic_s, mic_e = self._mic_region
        sys_s, sys_e = self._sys_region
        in_s, in_e = self._inputs_region
        if mic_s <= x < mic_e:
            self.app.action_mute_mic()
        elif sys_s <= x < sys_e:
            self.app.action_mute_sys()
        elif in_s <= x < in_e:
            app: ScarecrowApp = self.app  # type: ignore[assignment]
            app.push_context_menu(None)


class ContextMenuScreen(ModalScreen[str | None]):
    """Menu for mute toggle and input gain presets."""

    DEFAULT_CSS = """
    ContextMenuScreen {
        align: center middle;
    }
    ContextMenuScreen OptionList {
        width: 34;
        height: auto;
        max-height: 26;
        background: $surface;
        border: solid $accent;
    }
    """

    def __init__(self, source: str | None = None, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self._source = source  # None = combined menu (keybinding)
        self._dismissed = False

    def _build_source_options(self, source: str, prefix: str) -> list[Option | None]:
        app: ScarecrowApp = self.app  # type: ignore[assignment]
        is_muted = app._mic_muted if source == "mic" else app._sys_muted
        mute_label = "Unmute" if is_muted else "Mute"
        current = app._vad_sensitivity if source == "mic" else app._sys_vad_sensitivity
        label = "Mic" if source == "mic" else "Sys"
        opts: list[Option | None] = [
            Option(
                f"  {mute_label} {label}",
                id=f"{prefix}toggle_mute",
            ),
        ]
        for name in ("Low", "Normal", "High"):
            marker = "\u2022 " if name.lower() == current else "  "
            key = name.lower()
            opts.append(Option(f"{marker}{name} gain", id=f"{prefix}vad_{key}"))
        return opts

    def _build_input_device_options(self) -> list[Option | None]:
        """Build input device selection options, capped at 8 devices."""
        import sounddevice as sd

        app: ScarecrowApp = self.app  # type: ignore[assignment]
        # Prefer the explicitly tracked device ID (set after each switch).
        # Fall back to the recorder's opened device, then the system default.
        active_id: int | None = app._mic_device_id
        if active_id is None and app._audio_recorder is not None:
            active_id = app._audio_recorder._opened_device_id
        if active_id is None:
            with contextlib.suppress(Exception):
                active_id = sd.default.device[0]

        try:
            all_devices = sd.query_devices()
        except Exception:
            return []

        # Normalize to list (sounddevice may return a dict for single device)
        if isinstance(all_devices, dict):
            all_devices = [all_devices]

        sys_dev_id = app._sys_device_id  # Tap aggregate device — exclude
        input_devices: list[tuple[int, str]] = []
        for i, dev in enumerate(all_devices):
            if not isinstance(dev, dict):
                continue
            if dev.get("max_input_channels", 0) <= 0:
                continue
            if i == sys_dev_id:
                continue
            name: str = dev.get("name", f"Device {i}")
            if "scarecrow tap" in name.lower():
                continue
            input_devices.append((i, name))
            if len(input_devices) >= 8:
                break

        opts: list[Option | None] = []
        for dev_id, name in input_devices:
            marker = "\u2022 " if dev_id == active_id else "  "
            opts.append(Option(f"{marker}{name}", id=f"input_device:{dev_id}"))
        return opts

    def _build_sys_source_options(self) -> list[Option | None]:
        """Build sys-source focus options: System-wide + up to 8 running apps.

        Section is empty when sys capture is not active or no tap exists.  The
        caller (``compose``) is responsible for gating display \u2014 this method
        just returns the option list when invoked.
        """
        from scarecrow.audio_tap import list_audio_processes

        app: ScarecrowApp = self.app  # type: ignore[assignment]
        active_pid = app._sys_focus_pid

        opts: list[Option | None] = []
        sys_wide_marker = "\u2022 " if active_pid is None else "  "
        opts.append(Option(f"{sys_wide_marker}System-wide", id="sys_focus:none"))

        try:
            processes = list_audio_processes()
        except Exception:
            log.warning("Failed to enumerate audio processes", exc_info=True)
            processes = []

        for proc in processes:
            marker = "\u2022 " if proc.pid == active_pid else "  "
            opts.append(
                Option(f"{marker}{proc.display_name}", id=f"sys_focus:{proc.pid}")
            )
        return opts

    def compose(self) -> ComposeResult:
        if self._source is not None:
            options: list[Option | None] = self._build_source_options(self._source, "")
        else:
            input_opts = self._build_input_device_options()
            options = [
                Option("  \u2501 Mic \u2501", id="_header_mic"),
                *self._build_source_options("mic", "mic:"),
                None,  # separator
                Option("  \u2501 Sys \u2501", id="_header_sys"),
                *self._build_source_options("sys", "sys:"),
            ]
            if input_opts:
                options += [
                    None,  # separator
                    Option("  \u2501 Input \u2501", id="_header_input"),
                    *input_opts,
                ]
            app: ScarecrowApp = self.app  # type: ignore[assignment]
            if app._sys_capture is not None and app._tap_handle is not None:
                options += [
                    None,  # separator
                    Option("  \u2501 Sys source \u2501", id="_header_sys_source"),
                    *self._build_sys_source_options(),
                ]
        yield OptionList(*options)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        opt_id = event.option.id or ""
        if opt_id.startswith("_header"):
            return  # ignore header clicks
        if not self._dismissed:
            self._dismissed = True
            self.dismiss(opt_id)

    def key_escape(self) -> None:
        if not self._dismissed:
            self._dismissed = True
            self.dismiss(None)

    def on_click(self, event: Click) -> None:
        if self._dismissed:
            return
        # Use screen coordinates for reliable hit-testing inside a
        # centered ModalScreen (event.x/y can differ from screen coords).
        if not self.query_one(OptionList).region.contains(
            event.screen_x, event.screen_y
        ):
            self._dismissed = True
            self.dismiss(None)


class ScarecrowApp(App[None]):
    """Always-recording TUI with realtime and batch transcription."""

    TITLE = "Scarecrow"
    CSS_PATH = "app.tcss"
    ENABLE_COMMAND_PALETTE = False

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("ctrl+p", "pause", "Pause/Resume", show=True),
        Binding("ctrl+v", "vad_menu", "Audio menu", show=True),
        Binding("escape", "clear_overlay", "Dismiss overlay", show=False),
        Binding("ctrl+q", "quit", "Quit", show=True),
        Binding("ctrl+shift+q", "quick_quit", "Quick Quit", show=True),
        Binding("ctrl+shift+d", "discard_quit", "Discard", show=True),
    ]

    # VAD sensitivity presets: input gain multiplier
    _MIC_PRESETS: ClassVar[dict[str, float]] = {
        "low": 0.5,
        "normal": 1.0,
        "high": 2.0,
    }
    # Sys presets — Process Tap at system mix level, no attenuation needed
    _SYS_PRESETS: ClassVar[dict[str, float]] = {
        "low": 0.5,
        "normal": 1.0,
        "high": 2.0,
    }

    state: reactive[AppState] = reactive(AppState.IDLE)
    _elapsed: reactive[int] = reactive(0)
    _word_count: reactive[int] = reactive(0)
    _batch_countdown: reactive[int] = reactive(BATCH_INTERVAL_SECONDS)

    def __init__(
        self,
        transcriber: Transcriber | None = None,
        *,
        cfg: Config | None = None,
        sys_audio: bool = True,
        mic_muted: bool = False,
        sys_muted: bool = False,
        tap_handle: object | None = None,
    ) -> None:
        super().__init__()
        self._cfg = cfg or config.config
        self._session: Session | None = None
        self._audio_recorder: AudioRecorder | None = None
        self._sys_audio_enabled = sys_audio
        self._sys_capture: SystemAudioCapture | None = None
        self._transcriber: Transcriber | None = transcriber
        self._status_message: str = ""
        self._status_is_error = False
        self._daemon_busy_count = 0
        self._session_name: str = ""
        self._shutdown_summary = ""
        self._summary_path: Path | None = None
        self._batch_executor: ThreadPoolExecutor | None = None
        self._batch_futures: set[Future[str | None]] = set()
        self._batch_meta: dict[Future[str | None], tuple[str, int]] = {}
        self._recorded_keys: set[tuple[str, int, str]] = set()
        self._mic_future: Future[str | None] | None = None
        self._sys_future: Future[str | None] | None = None
        self._batch_window_start: int = 0
        self._shutdown_lock = threading.RLock()
        self._ignore_batch_results = False
        self._note_counts: dict[str, int] = {"TASK": 0, "NOTE": 0, "CONTEXT": 0}
        self._recording_start_time: float | None = None
        self._disk_warn_shown: bool = False
        self._session_disk_warn_shown: bool = False
        self._sys_disk_warn_shown: bool = False
        self._sys_drop_warn_shown: bool = False
        self._circuit_breaker_shown: bool = False
        self._mic_recorder_missing: bool = False
        self._last_divider_elapsed: int = -self._cfg.DIVIDER_INTERVAL
        self._sys_batch_window_start: int = 0
        # Per-source mute state
        self._mic_muted: bool = mic_muted
        self._sys_muted: bool = sys_muted
        # Echo suppression — suppress mic transcripts that duplicate sys
        self._echo_filter = EchoFilter()
        # Wall-clock (monotonic) of the last sys batch that passed the
        # speech-ratio gate. Used to shrink mic max-buffer while sys is
        # producing speech (so echo suppression doesn't discard 30s mic
        # batches that contain user speech mixed with speaker bleed).
        self._last_sys_active_ts: float | None = None
        # Set after every speech-gated sys batch so mic batch boundaries stay
        # phase-locked to sys batch boundaries (the echo filter can only match
        # mic text against sys text that has already been transcribed; letting
        # mic batches drift out of phase with sys batches periodically leaves
        # the mic batch's tail uncovered and bleed leaks through). Also flushes
        # pending bleed immediately at podcast-pause transitions.
        self._force_mic_drain_pending: bool = False
        # Gain preset state
        self._vad_sensitivity: str = "normal"
        self._sys_vad_sensitivity: str = "normal"
        # Auto-segmentation state
        self._current_segment: int = 1
        self._rotation_pending: bool = False
        self._rotation_poll_count: int = 0
        self._sys_focus_miss_count: int = (
            0  # consecutive polls that missed the focused PID
        )
        self._sys_device_id: int | None = None
        self._tap_handle = tap_handle  # TapHandle from audio_tap.py (pre-created)
        self._sys_focus_pid: int | None = None  # None = system-wide; writer: Task 3.1
        self._mic_device_id: int | None = None  # tracks active mic device for menu
        # CoreAudio device count at the last PortAudio (re)sync. CoreAudio is
        # always live; PortAudio caches its list at init, so a change here means
        # PortAudio is stale (e.g. a Bluetooth unplug). Drives menu refresh.
        self._ca_device_count: int | None = None
        # Quit-flow state
        self._skip_summary: bool = False
        self._discard_mode: bool = False
        self._completed_session: Session | None = None
        self._awaiting_discard_confirm: bool = False
        # Two-column live-TUI state.
        self._view = TwoColumnView(bucket_seconds=self._cfg.TWO_COLUMN_BUCKET_SECONDS)
        self._overlay_lines: list[Text] = []

    def compose(self) -> ComposeResult:
        yield InfoBar(id="info-bar")
        model_label = self._cfg.PARAKEET_MODEL.split("/")[-1]
        interval_label = "VAD"
        yield Static(
            f"Transcript  [dim]({model_label} · {interval_label})[/dim]",
            classes="pane-label",
        )
        yield VerticalScroll(Static(id="grid"), id="grid-scroll")
        yield VerticalScroll(Static(id="overlay-content"), id="overlay")
        startup_hint = "Starting\u2026"
        yield Static(
            startup_hint,
            id="notes-label",
            classes="pane-label",
        )
        yield Input(placeholder="Type a note...", id="note-input")
        yield Footer()

    _BANNER = (
        "[dim]"
        "        🎩\n"
        "       (°_°)\n"
        "    ──── | ────🎤\n"
        "        | |\n"
        "     Scarecrow v1.5[/dim]"
    )

    def on_mount(self) -> None:
        self._tick_timer = self.set_interval(1, self._tick, pause=True)
        self._sys_focus_watch_timer = self.set_interval(
            self._cfg.SYS_FOCUS_WATCH_INTERVAL_SECONDS,
            self._poll_sys_focus,
            pause=True,
        )
        self._sync_info_bar()
        # Auto-scroll handling lives in _refresh_grid via a manual
        # ``is_vertical_scroll_end`` check (plan §7 fallback path);
        # Textual's ``Widget.anchor()`` does not reliably re-engage after
        # the user scrolls back to bottom following a Static.update() swap.
        self._write_overlay(self._BANNER)
        self.query_one("#note-input", Input).focus()
        if not self._preflight_check():
            return
        self._start_recording()
        # Restore notes label
        with contextlib.suppress(NoMatches):
            label = self.query_one("#notes-label", Static)
            label.update(self._DEFAULT_NOTES_LABEL)

    def _preflight_check(self) -> bool:
        import sounddevice as sd

        try:
            devices = sd.query_devices()
        except Exception as exc:
            log.exception("Audio device query failed")
            self._show_error(f"Could not query audio devices: {exc}")
            return False

        try:
            has_input = any(d.get("max_input_channels", 0) > 0 for d in devices)
        except TypeError:
            has_input = devices.get("max_input_channels", 0) > 0

        if not has_input:
            self._show_error("No audio input devices found.")
            return False

        if self._transcriber is None or not self._transcriber.is_ready:
            self._show_error("Batch transcriber not initialized.")
            return False

        # Bluetooth input warning (non-blocking — never prevents startup)
        is_bt, bt_name = _is_bluetooth_input()
        if is_bt:
            log.warning("Bluetooth input detected: %s", bt_name)
            self.notify(
                f"Bluetooth input: {bt_name}"
                " — consider switching to built-in mic (Ctrl+V)",
                severity="warning",
                timeout=8,
            )

        return True

    _DEVICE_LOSS_THRESHOLD: ClassVar[float] = 3.0  # seconds without callback
    OVERLAY_MAX_LINES: ClassVar[int] = (
        30  # internal cap; CSS max-height bounds visible rows
    )

    _SCROLL_FOLLOW_TOLERANCE: ClassVar[float] = 3.0

    def _refresh_grid(self) -> None:
        """Re-render the two_column grid Static from the current TwoColumnView state.

        Caps bucket_count via prune_oldest before render to bound memory at long
        sessions.  Implements manual stick-to-bottom auto-scroll: if the user is
        already at (or within ``_SCROLL_FOLLOW_TOLERANCE`` lines of) the bottom of
        the grid scroll, follow new content; if they scrolled up further, leave
        their position alone.  Tolerance covers transient perturbations (clicking
        the audio menu, focus shifts, layout reflow during a sys-side batch arrival)
        that otherwise unstick auto-follow.  This is the plan §7 fallback for
        Textual's unreliable ``anchor()`` re-engagement after ``Static.update()``.
        """
        cap = RICHLOG_MAX_LINES // 4
        if self._view.bucket_count > cap:
            self._view.prune_oldest(cap)
        was_at_bottom = True
        try:
            scroll = self.query_one("#grid-scroll", VerticalScroll)
            distance_from_bottom = scroll.max_scroll_y - scroll.scroll_y
            was_at_bottom = distance_from_bottom <= self._SCROLL_FOLLOW_TOLERANCE
        except NoMatches:
            scroll = None
        with contextlib.suppress(NoMatches):
            self.query_one("#grid", Static).update(self._view.render())
        if was_at_bottom and scroll is not None:
            scroll.scroll_end(animate=False)

    def _emit_banner(
        self,
        text: str,
        *,
        elapsed: int | None = None,
    ) -> None:
        """Display a banner event (pause, mute, segment rotation, etc.).

        ``text`` (plain string) is added to the grid via ``TwoColumnView.add_banner``
        and shown as centered dim text between rows.

        Callers are still responsible for any JSONL ``append_event`` mirroring
        the banner — this helper only changes the visible display.
        """
        if elapsed is None:
            elapsed = self._elapsed
        self._view.add_banner(text, elapsed=elapsed)
        self._refresh_grid()

    def _write_overlay(self, content: str | Text, *, style: str | None = None) -> None:
        """Append a line to the overlay panel (help, warnings, errors, banner art).

        Appends to self._overlay_lines and re-renders the #overlay-content Static.

        Strings are interpreted as Rich markup via Text.from_markup so existing
        callers passing ``[dim]...[/dim]`` etc. keep working.
        """
        if isinstance(content, str):
            rendered: Text = Text.from_markup(content)
        else:
            rendered = content
        if style:
            rendered.stylize(style)
        self._overlay_lines.append(rendered)
        if len(self._overlay_lines) > self.OVERLAY_MAX_LINES:
            self._overlay_lines = self._overlay_lines[-self.OVERLAY_MAX_LINES :]
        with contextlib.suppress(NoMatches):
            self.query_one("#overlay-content", Static).update(
                Group(*self._overlay_lines)
            )
        with contextlib.suppress(NoMatches):
            self.query_one("#overlay", VerticalScroll).scroll_end(animate=False)

    def _clear_overlay(self) -> None:
        """Drop the overlay's accumulated content. Used by _start_recording."""
        self._overlay_lines.clear()
        with contextlib.suppress(NoMatches):
            self.query_one("#overlay-content", Static).update("")

    def _tick(self) -> None:
        if self._recording_start_time is not None:
            self._elapsed = int(time.monotonic() - self._recording_start_time)
        self._check_recorder_warnings()
        self._check_device_loss()
        if self.state is AppState.RECORDING:
            self._check_segment_boundary()
        self._sync_info_bar()

    def _check_segment_boundary(self) -> None:
        """Rotate audio files at segment boundaries."""
        if self.state is AppState.PAUSED:
            return
        if self._rotation_pending:
            return
        seg_duration = self._cfg.SEGMENT_DURATION_SECONDS
        expected = self._elapsed // seg_duration + 1
        if expected > self._current_segment:
            self._rotate_segment()

    def _rotate_segment(self) -> None:
        """Begin segment rotation — drain buffers and submit for transcription.

        Uses a non-blocking two-phase approach to avoid freezing the UI:
        1. Drain audio buffers and submit for transcription
        2. Poll until transcription is done, then finalize (swap recorders)
        """
        if self._session is None:
            return

        self._rotation_pending = True

        log.info(
            "Rotating segment %d → %d at elapsed=%ds",
            self._current_segment,
            self._current_segment + 1,
            self._elapsed,
        )

        # 1. Reap any already-completed futures to free submit slots
        self._reap_source_future("mic")
        self._reap_source_future("sys")
        self._reap_batch_futures()

        # 2. Hard-drain all buffered audio and submit for transcription
        #    (drain_buffer, not drain_to_silence — we want everything).
        #    Sys submits before mic so its text is in the echo filter before
        #    mic is checked (mirrors _on_vad_poll's sys-before-mic ordering).
        if self._sys_capture and not self._sys_muted:
            sys_audio = self._sys_capture.drain_buffer()
            if sys_audio is not None and len(sys_audio) > 0:
                sys_elapsed = self._sys_batch_window_start
                self._sys_batch_window_start = self._elapsed
                self._submit_batch_transcription(sys_audio, sys_elapsed, source="sys")
        if self._audio_recorder and not self._mic_muted:
            audio = self._audio_recorder.drain_buffer()
            if audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                self._batch_window_start = self._elapsed
                self._submit_batch_transcription(audio, batch_elapsed)

        # 3. Poll for flush completion (non-blocking)
        self._rotation_poll_count = 0
        self.set_timer(0.1, self._poll_rotation_flush)

    _ROTATION_POLL_LIMIT: ClassVar[int] = 100  # 10s at 0.1s intervals

    def _poll_rotation_flush(self) -> None:
        """Check if segment rotation flush transcriptions are complete."""
        try:
            self._rotation_poll_count += 1
            mic_done = self._mic_future is None or self._mic_future.done()
            sys_done = self._sys_future is None or self._sys_future.done()
            if not (mic_done and sys_done):
                if self._rotation_poll_count < self._ROTATION_POLL_LIMIT:
                    self.set_timer(0.1, self._poll_rotation_flush)
                    return
                log.warning(
                    "Rotation flush timed out after %ds",
                    self._rotation_poll_count // 10,
                )
            # Reap the completed futures
            self._reap_batch_futures()
            # Schedule finalization after a short delay so that queued
            # call_from_thread callbacks (_record_transcript) are processed
            # by the event loop before we write the boundary event.
            self.set_timer(0.05, self._finalize_rotation)
        except Exception:
            log.exception("Rotation flush poll failed; aborting rotation")
            self._rotation_pending = False

    def _finalize_rotation(self) -> None:
        """Complete segment rotation: write boundary, swap recorders.

        ``_rotation_pending`` is already set by ``_rotate_segment`` — this
        method must NOT set it again, only clear it (in the completion/error
        handler below). The blocking work (stopping both recorders,
        constructing + starting the replacements) runs off the event loop via
        ``_run_teardown_off_loop``; the boundary event, segment bump, and
        recorder assignment happen on the loop in the completion callback.
        """
        if self._session is None:
            self._rotation_pending = False
            return

        old_mic_recorder = self._audio_recorder
        old_sys_capture = self._sys_capture
        mic_device_id = self._mic_device_id
        tap_handle = self._tap_handle
        next_seg = self._current_segment + 1

        def _blocking():
            # Worker thread — blocking only.
            if old_mic_recorder:
                try:
                    old_mic_recorder.stop()
                except Exception:
                    log.exception("Failed to stop mic recorder during rotation")
            if old_sys_capture:
                try:
                    old_sys_capture.stop()
                except Exception:
                    log.exception("Failed to stop sys capture during rotation")
            return self._build_recorders_for_segment(
                next_seg, mic_device_id=mic_device_id, tap_handle=tap_handle
            )

        def _done(result) -> None:
            try:
                mic_recorder, sys_capture = result

                # Write boundary event (transcript flush has already landed).
                self._session.write_segment_boundary(
                    self._current_segment, self._elapsed
                )

                # Commit the segment bump + swap in the new recorders.
                self._current_segment = next_seg
                self._audio_recorder = mic_recorder
                self._sys_capture = sys_capture

                # Re-apply current mute state (builder doesn't — it's worker-safe
                # and touches no self.* state).
                if self._mic_muted and self._audio_recorder is not None:
                    self._audio_recorder.pause()
                if self._sys_muted and self._sys_capture is not None:
                    self._sys_capture.pause()

                # Reset batch window starts, divider timer, and sys holdoff.
                self._batch_window_start = self._elapsed
                self._sys_batch_window_start = self._elapsed
                self._last_divider_elapsed = self._elapsed - self._cfg.DIVIDER_INTERVAL

                # Write segment marker to UI.
                _seg = self._current_segment
                _min = self._elapsed // 60
                self._emit_banner(f"segment {_seg} ({_min}m)")

                log.info(
                    "Segment rotation complete → segment %d",
                    self._current_segment,
                )
            except Exception:
                log.exception("Segment rotation failed")
            finally:
                self._rotation_pending = False

        def _err(exc) -> None:
            log.exception("Segment rotation failed", exc_info=exc)
            self._rotation_pending = False

        self._run_teardown_off_loop(
            _blocking, _done, on_error=_err, label="finalize_rotation"
        )

    def _sync_info_bar(self) -> None:
        if not self.is_mounted:
            return
        try:
            bar = self.query_one(InfoBar)
        except NoMatches:
            return
        bar.state = self.state
        bar.elapsed = self._elapsed
        bar.word_count = self._word_count
        bar.batch_countdown = self._batch_countdown
        bar.status_message = self._status_message
        bar.status_is_error = self._status_is_error
        bar.peak_level = (
            self._audio_recorder.peak_level if self._audio_recorder else 0.0
        )
        bar.sys_peak_level = self._sys_capture.rms_level if self._sys_capture else 0.0
        has_sys = self._sys_capture is not None
        bar.has_sys_audio = has_sys
        bar.mic_muted = self._mic_muted
        bar.sys_muted = self._sys_muted
        # M1: reflect the daemon Busy skip count (plain attribute read, no I/O —
        # INV-3 safe on the event-loop thread).
        bar.daemon_busy_count = self._daemon_busy_count

    def watch_state(self, _new_state: AppState) -> None:
        self._sync_info_bar()

    def _current_state(self) -> AppState:
        return getattr(self, "_reactive_state", AppState.IDLE)

    def _set_status(self, message: str, *, error: bool = False) -> None:
        if not message and not error and self._session_name:
            message = f"Session: {self._session_name}"
        self._status_message = message
        self._status_is_error = error
        self._sync_info_bar()

    def _warn_transcript(self, message: str) -> None:
        """Write a WARNING line to both the transcript display and session JSONL."""
        timestamp = datetime.now().strftime("%H:%M:%S")
        styled_line = (
            f"[bold yellow][WARNING][/bold yellow]"
            f" [dim]{timestamp}[/dim] \u2014 {message}"
        )
        self._write_overlay(styled_line)
        if self._session is not None:
            self._session.append_event(
                {
                    "type": "warning",
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                    "text": message,
                }
            )

    def _check_recorder_warnings(self) -> None:
        """Poll recorder and session for warnings; write to transcript once."""
        if self._audio_recorder is not None:
            warning = self._audio_recorder._last_warning
            if warning:
                self._audio_recorder._last_warning = None
                self._warn_transcript(warning)

            if self._audio_recorder._disk_write_failed and not self._disk_warn_shown:
                self._disk_warn_shown = True
                self._warn_transcript("Audio file write failed \u2014 disk may be full")

        if (
            self._session is not None
            and self._session.write_failed
            and not self._session_disk_warn_shown
        ):
            self._session_disk_warn_shown = True
            self._warn_transcript("Transcript write failed \u2014 disk may be full")

        if self._sys_capture is not None:
            if self._sys_capture.disk_write_failed and not self._sys_disk_warn_shown:
                self._sys_disk_warn_shown = True
                self._warn_transcript(
                    "System-audio write failed \u2014 disk may be full"
                )
            dropped = self._sys_capture.frames_dropped
            if dropped > 0 and not self._sys_drop_warn_shown:
                self._sys_drop_warn_shown = True
                self._warn_transcript(
                    f"System audio dropped {dropped} frame(s) (writer queue full)"
                )

    def _check_device_loss(self) -> None:
        """Detect audio device change or loss and restart stream."""
        if self.state is not AppState.RECORDING:
            return
        # Unattended recovery (Task 11 Edge 1): try the richer device-refresh
        # cycle first. Its on-loop staleness check is a cheap CoreAudio
        # count compare — when nothing changed it returns False immediately.
        # When the topology actually changed (e.g. a Bluetooth unplug), it
        # dispatches the full off-loop PortAudio-cycle + recorder rebuild —
        # the same recovery the Ctrl+V menu triggers today, but without
        # requiring a human to open it. `_rotation_pending` now owns the
        # recorders, so return and let a future tick handle anything else.
        if self._sync_audio_devices_if_stale():
            return
        # Deliberately NOT widened: the callback-staleness path below (stale
        # `seconds_since_last_callback` with an unchanged device count) still
        # calls the plain on-loop `restart_stream()`. Routing it through the
        # same off-loop refresh cycle is a separate, optional follow-up —
        # out of scope for this batch.
        if self._rotation_pending:
            # A teardown/rebuild worker (device switch, rotation, sys-focus,
            # device-refresh) owns the recorders right now. Touching them here
            # would race the rebuild and run a blocking restart_stream() on the
            # event loop (INV-3). The rebuild replaces the recorder itself.
            return
        if self._audio_recorder is None:
            # _audio_recorder is only ever None while RECORDING right after a
            # failed start() which wrote NO audio — recreating on the current
            # segment truncates nothing.
            if not self._mic_recorder_missing:
                self._mic_recorder_missing = True
                self._warn_transcript("Mic recorder unavailable — retrying")
            if self._session is not None:
                new_rec = None
                try:
                    seg_path = self._session.audio_path_for_segment(
                        self._current_segment
                    )
                    new_rec = AudioRecorder(
                        output_path=seg_path,
                        sample_rate=self._cfg.RECORDING_SAMPLE_RATE,
                        device=self._mic_device_id,
                        cfg=self._cfg,
                    )
                    new_rec.start()
                    if self._mic_muted:
                        new_rec.pause()
                    self._audio_recorder = new_rec
                    self._mic_recorder_missing = False
                    self._set_status("Mic recorder recovered")
                except Exception:
                    log.exception(
                        "Failed to recreate mic recorder on segment %d",
                        self._current_segment,
                    )
                    if new_rec is not None:
                        with contextlib.suppress(Exception):
                            new_rec.stop()
            return
        # Don't restart when mic is intentionally muted — the stream is
        # stopped on purpose and stale-callback detection is irrelevant.
        if self._mic_muted:
            return
        device_changed = self._audio_recorder.default_device_changed
        stale = self._audio_recorder.seconds_since_last_callback
        if not device_changed and stale < self._DEVICE_LOSS_THRESHOLD:
            return
        if device_changed:
            log.warning("Default audio device changed — restarting stream")
            self._warn_transcript("Audio device changed — switching to new default mic")
        else:
            log.warning(
                "No audio callback for %.1fs — attempting stream restart",
                stale,
            )
            self._warn_transcript("Audio device lost — reconnecting to default mic")
        try:
            self._audio_recorder.restart_stream()
            self._set_status("Mic reconnected")
        except Exception as exc:
            log.exception("Failed to restart audio stream")
            self._set_status(f"Mic reconnect failed: {exc}", error=True)

    def _handle_flush(self) -> None:
        """Force-flush the audio buffer immediately."""
        with contextlib.suppress(NoMatches):
            self.query_one("#note-input", Input).value = ""
        if self.state is not AppState.RECORDING:
            return
        if self._audio_recorder is None or self._transcriber is None:
            return
        if self._rotation_pending:
            # A teardown worker (device switch, rotation, sys-focus,
            # device-refresh, discard-quit) owns the recorders right now —
            # draining here would race its blocking .stop()/rebuild (INV-3).
            log.info("Flush skipped — teardown in progress")
            self._set_status("Flush skipped — rotation in progress")
            return

        # Submit sys first so its text lands in the echo filter before mic drains.
        # The single-worker FIFO executor preserves sys-before-mic ordering.
        # Check busy BEFORE draining so the buffer is not lost if the slot is taken.
        if self._sys_capture is not None:
            if not self._reap_source_future("sys"):
                self._set_status("Flush queued — sys still transcribing")
            else:
                sys_audio = self._sys_capture.drain_buffer()
                if sys_audio is not None and len(sys_audio) > 0:
                    sys_elapsed = self._sys_batch_window_start
                    self._sys_batch_window_start = self._elapsed
                    self._submit_batch_transcription(
                        sys_audio, sys_elapsed, source="sys"
                    )

        if not self._reap_source_future("mic"):
            self._set_status("Flush queued — mic still transcribing")
            return

        audio = self._audio_recorder.drain_buffer()
        if audio is not None and len(audio) > 0:
            batch_elapsed = self._batch_window_start
            self._batch_window_start = self._elapsed
            self._submit_batch_transcription(audio, batch_elapsed)

    def _handle_meeting_name(self, raw: str) -> None:
        """Rename the current session with a meeting name."""
        with contextlib.suppress(NoMatches):
            self.query_one("#note-input", Input).value = ""

        # Strip the command prefix
        name = ""
        for prefix in ("/mn ", "/meeting "):
            if raw.lower().startswith(prefix):
                name = raw[len(prefix) :].strip()
                break
        else:
            return

        if not name:
            return

        if self._session is None:
            self._set_status("No active session to rename.", error=True)
            return

        try:
            # In-memory only — never move the live session directory while
            # a writer may still be appending to it (INV-5). The actual
            # move is deferred to finalize_rename(), called once recording
            # has durably stopped (see ScarecrowApp.post_exit_cleanup).
            self._session.set_pending_name(name)
            self._session_name = name
            self._set_status(f"Session: {name}")
        except Exception as exc:
            log.exception("Failed to rename session")
            self._show_error(f"Could not rename session: {exc}")

    def _show_help(self) -> None:
        """Show inline help in the transcript pane."""
        with contextlib.suppress(NoMatches):
            self.query_one("#note-input", Input).value = ""
        help_text = (
            "[bold]Commands:[/bold]\n"
            "  /task, /t [dim]<text>[/dim]   "
            "Add a task note  (bare /t flags the moment with zero-content [TASK])\n"
            "  /context, /c [dim]<text>[/dim]  "
            "Add background context (bare /c flags a [CONTEXT] moment)\n"
            "  /speakers, /sp [dim]mic:Dave sys:Mike,Justin[/dim]\n"
            "      [dim]mic = your side, sys = remote. Comma-separate names "
            'within a side; quote names with spaces (sys:"Dr. Smith").\n'
            "      `/sp` alone recalls speakers from your most recent prior "
            "session with the same class tag (if any)."
            "[/dim]\n"
            "  /mn [dim]<name>[/dim]         "
            "Name this session\n"
            "  /flush, /f          "
            "Force-flush the audio buffer now\n"
            "  /help, /h, ?        "
            "Show this message\n"
            "\n"
            "[bold]Keybindings:[/bold]\n"
            "  Ctrl+P              Pause / resume\n"
            "  Ctrl+M / click mic  Mute / unmute mic\n"
            "  Ctrl+Shift+S / click sys  Mute / unmute sys audio\n"
            "  Ctrl+Shift+Q        Quick Quit (skip summary)\n"
            "  Ctrl+Q              Quit\n"
            "  Ctrl+Shift+D        Discard session & quit\n"
            "  Esc                 Dismiss overlay (help / errors / warnings)\n"
            "  Enter               Submit note\n"
            "\n"
            "[bold]Launch flags:[/bold]\n"
            "  --no-sys-audio      Disable system audio capture\n"
            "  --mic-only          Start with sys audio muted\n"
            "  --sys-only          Start with mic muted"
        )
        self._write_overlay(help_text)

    def _show_error(self, message: str) -> None:
        self._set_status(message, error=True)
        if not self.is_mounted:
            log.error("UI error before mount: %s", message)
            return
        log.error("%s", message)
        self._write_overlay(f"[bold red]Error:[/bold red] {escape(message)}")

    def _post_to_ui(self, callback, *args) -> None:
        try:
            self.call_from_thread(callback, *args)
        except RuntimeError:
            if self.state is not AppState.IDLE:
                log.error("UI callback failed while app still active: %s", callback)
            else:
                log.debug("UI callback skipped during shutdown: %s", callback)

    @work(thread=True)
    def _run_teardown_off_loop(
        self, blocking_fn, on_complete, *, on_error=None, label=""
    ):
        """Run a BLOCKING teardown callable off the event loop, then marshal the
        result back to the loop.

        ``blocking_fn()`` runs in a worker thread — it may ONLY do blocking
        hardware/thread work (``.stop()``/``.join``, ``Future.result``,
        ``sd._terminate``/``_initialize``, ``rebuild_system_tap``,
        ``AudioRecorder(...).start()``) and must NOT read/write ``self.*`` UI
        state or reactives. Its return value is passed to ``on_complete``,
        which runs ON THE LOOP and does all state/UI mutation. ``on_error(exc)``
        also runs on the loop.
        """
        worker = get_current_worker()
        try:
            result = blocking_fn()
        except Exception as exc:  # funnel to on_error on the loop
            log.exception("Off-loop teardown %r failed", label)
            if not worker.is_cancelled and on_error is not None:
                self.call_from_thread(on_error, exc)
            return
        if not worker.is_cancelled:
            self.call_from_thread(on_complete, result)

    def _bind_callbacks(self) -> None:
        if self._transcriber is not None:
            self._transcriber.bind(
                TranscriberBindings(
                    on_batch_result=self._on_batch_result,
                    on_sys_batch_result=self._on_sys_batch_result,
                    on_error=self._on_transcriber_error,
                    on_busy=self._on_daemon_busy,
                )
            )

    def _on_batch_result(self, text: str, batch_elapsed: int) -> None:
        if self._ignore_batch_results:
            log.debug("Ignoring late batch result during shutdown")
            return
        if self._echo_filter.is_echo(text):
            return
        self._echo_filter.record_mic(text)
        self._post_to_ui(
            functools.partial(self._record_transcript, source="mic"),
            text,
            batch_elapsed,
        )

    def _on_sys_batch_result(self, text: str, batch_elapsed: int) -> None:
        if self._ignore_batch_results:
            return
        # Record sys text so the mic echo filter can suppress mic bleed.
        # Never suppress sys — it's the authoritative source for system audio.
        # Mic picks up speaker bleed and transcribes faster (lower VAD threshold),
        # which would cause the echo filter to wrongly suppress the real source.
        self._echo_filter.record_sys(text)
        self._post_to_ui(
            functools.partial(self._record_transcript, source="sys"),
            text,
            batch_elapsed,
        )

    def _on_transcriber_error(self, source: str, message: str) -> None:
        self._post_to_ui(self._show_error, f"{source}: {message}")

    def _on_daemon_busy(self, source: str) -> None:
        """Daemon backpressure skip (PM-3). Runs on the batch-transcribe
        worker thread — marshal to the loop like every other transcriber
        callback (INV-3). Not a failure, but must stay visible (INV-6)
        rather than disappear as an indistinguishable silent tick."""
        self._post_to_ui(self._record_daemon_busy, source)

    def _record_daemon_busy(self, source: str) -> None:
        self._daemon_busy_count += 1
        log.debug(
            "Daemon busy tick recorded (source=%s, total=%d)",
            source,
            self._daemon_busy_count,
        )
        self._sync_info_bar()

    def _reap_batch_futures(self) -> None:
        alive: set[Future[str | None]] = set()
        for future in self._batch_futures:
            if not future.done():
                alive.add(future)
                continue
            try:
                future.result(timeout=0)
            except Exception as exc:
                log.exception("Batch worker failed")
                self._warn_transcript(f"Batch transcription failed: {exc}")
        self._batch_futures = alive
        self._batch_meta = {f: v for f, v in self._batch_meta.items() if f in alive}

    def _ensure_batch_executor(self) -> ThreadPoolExecutor:
        if self._batch_executor is None:
            # Single worker ensures all MLX/Metal inference runs on the same OS
            # thread. The Metal backend has thread-local state; calling generate()
            # from multiple threads — even serially with a lock — causes a SIGSEGV.
            #
            # This single-worker FIFO is also why the echo-filter drain-boundary
            # ordering in _rotate_segment, action_sys_focus, and action_pause can
            # be achieved with a plain reorder of the .submit() calls (sys before
            # mic): with one worker, submission order == completion order, and
            # transcribe_batch's result callback (record_sys/is_echo) fires
            # synchronously inline on that worker thread before the next queued
            # submission starts. If max_workers is ever raised above 1, that
            # guarantee breaks and those call sites need an explicit wait/chain
            # instead of a bare reorder.
            self._batch_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="batch-transcribe",
            )
        return self._batch_executor

    def _reap_source_future(self, source: str) -> bool:
        """Reap the per-source future. Returns True if the slot is free."""
        future = self._mic_future if source == "mic" else self._sys_future
        if future is None:
            return True
        if not future.done():
            return False
        # Reap it
        try:
            future.result(timeout=0)
        except Exception as exc:
            log.exception("Batch worker failed (%s)", source)
            self._warn_transcript(f"Batch transcription failed: {exc}")
        if source == "mic":
            self._mic_future = None
        else:
            self._sys_future = None
        # Also remove from the shared set used by shutdown
        self._batch_futures.discard(future)
        self._batch_meta.pop(future, None)
        return True

    def _submit_batch_transcription(
        self, audio, batch_elapsed: int, *, source: str = "mic"
    ) -> bool:
        if self._transcriber is None or len(audio) == 0:
            return False

        # Circuit breaker: stop submitting after repeated consecutive failures
        if self._transcriber.consecutive_failures >= self._MAX_CONSECUTIVE_FAILURES:
            if not self._circuit_breaker_shown:
                self._circuit_breaker_shown = True
                self._warn_transcript(
                    "Transcription unavailable — audio is still recording. "
                    "Restart Scarecrow to retry."
                )
                self._set_status("Transcription unavailable", error=True)
            return False

        # Per-source busy check — mic and sys can run concurrently
        if not self._reap_source_future(source):
            log.warning(
                "Skipping %s batch tick while previous %s "
                "transcription is still running",
                source,
                source,
            )
            return False

        fn = functools.partial(self._transcriber.transcribe_batch, source=source)
        future = self._ensure_batch_executor().submit(fn, audio, batch_elapsed)
        if source == "mic":
            self._mic_future = future
        else:
            self._sys_future = future
        # Keep in shared set for shutdown drain, with metadata for correct attribution
        self._batch_futures.add(future)
        self._batch_meta[future] = (source, batch_elapsed)
        return True

    def _transcript_divider(self, elapsed: int, path) -> str:
        h = elapsed // 3600
        m = (elapsed % 3600) // 60
        s = elapsed % 60
        ts = f"{h:02d}:{m:02d}:{s:02d}"
        return f"── {ts} · {path} ──"

    def _record_transcript(
        self,
        text: str,
        batch_elapsed: int | None = None,
        *,
        include_ui: bool = True,
        source: str = "mic",
    ) -> None:
        elapsed = batch_elapsed if batch_elapsed is not None else self._elapsed
        # Dedup guard: covers both the async-callback path and the shutdown-flush path
        # so whichever runs first wins and the second is a no-op.
        key = (source, elapsed, text)
        if key in self._recorded_keys:
            return
        if len(self._recorded_keys) >= 200:
            self._recorded_keys.pop()
        self._recorded_keys.add(key)
        divider_gap = elapsed - self._last_divider_elapsed
        show_divider = divider_gap >= self._cfg.DIVIDER_INTERVAL
        divider = None
        if show_divider and self._session is not None:
            divider = self._transcript_divider(elapsed, self._session.transcript_path)
            self._last_divider_elapsed = elapsed

        if include_ui:
            self._view.add_transcript(text, source=source, elapsed=elapsed)
            self._refresh_grid()

        if self._session is not None:
            if divider is not None:
                self._session.append_event(
                    {
                        "type": "divider",
                        "elapsed": elapsed,
                        "timestamp": datetime.now().isoformat(timespec="seconds"),
                    }
                )
            self._session.append_event(
                {
                    "type": "transcript",
                    "elapsed": elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                    "text": text,
                    "source": source,
                }
            )

        self._word_count += len(text.split())
        if include_ui:
            self._set_status("")
            self._sync_info_bar()

    def _flush_final_batch(self, *, include_ui: bool = True) -> None:
        """Drain and transcribe remaining audio via the executor.

        All calls go through the single-worker executor so MLX Metal inference
        always runs on the same OS thread. Calling transcribe_batch() directly
        on the main thread causes a Metal thread-local-state SIGSEGV.
        """
        # DELIBERATE, pinned AS-IS (Task 1.1 characterization): mic flushes
        # before sys here — the reverse of every other drain boundary in this
        # file — and both calls pass emit_callback=False, bypassing the echo
        # filter entirely (record_sys/is_echo never run). At quit time,
        # suppressing possibly-real final words is worse than a momentary
        # duplicate line in both columns, so that tradeoff is accepted here
        # rather than reordered to match the other boundaries. Revisit under
        # Task 1 / AEC.
        if self._transcriber is None:
            return

        executor = self._ensure_batch_executor()

        # Flush mic
        if self._audio_recorder is not None:
            audio = self._audio_recorder.drain_buffer()
            if audio is not None and len(audio) > 0:
                batch_elapsed = self._batch_window_start
                try:
                    fn = functools.partial(
                        self._transcriber.transcribe_batch,
                        emit_callback=False,
                        max_retries=0,
                    )
                    text = executor.submit(fn, audio, batch_elapsed).result(timeout=30)
                except Exception as exc:
                    log.exception("Final mic batch transcription failed")
                    if include_ui:
                        self._show_error(f"Final batch transcription failed: {exc}")
                    text = None
                if text:
                    self._record_transcript(text, batch_elapsed, include_ui=include_ui)

        # Flush sys audio
        if self._sys_capture is not None:
            sys_audio = self._sys_capture.drain_buffer()
            if sys_audio is not None and len(sys_audio) > 0:
                sys_elapsed = self._sys_batch_window_start
                try:
                    fn = functools.partial(
                        self._transcriber.transcribe_batch,
                        source="sys",
                        emit_callback=False,
                        max_retries=0,
                    )
                    text = executor.submit(fn, sys_audio, sys_elapsed).result(
                        timeout=30
                    )
                except Exception as exc:
                    log.exception("Final sys batch transcription failed")
                    if include_ui:
                        self._show_error(f"Final sys batch transcription failed: {exc}")
                    text = None
                if text:
                    self._record_transcript(
                        text, sys_elapsed, include_ui=include_ui, source="sys"
                    )

    def _wait_for_batch_workers(self) -> tuple[bool, list[tuple[str, str, int]]]:
        timed_out = False
        captured: list[tuple[str, str, int]] = []
        for future in list(self._batch_futures):
            source, elapsed = self._batch_meta.get(future, ("mic", self._elapsed))
            try:
                result = future.result(timeout=10)
                if result:
                    captured.append((result, source, elapsed))
            except FuturesTimeoutError:
                timed_out = True
                log.warning(
                    "Batch worker did not finish within 10s during shutdown; "
                    "proceeding without it."
                )
            except Exception:
                log.exception("Batch worker raised during shutdown")
        self._batch_futures.clear()
        self._batch_meta.clear()
        if timed_out:
            self._ignore_batch_results = True
            # Do NOT shutdown/recreate the executor. shutdown(wait=False) leaves
            # the old thread alive doing MLX Metal work; the next
            # _ensure_batch_executor() creates a NEW thread, and two threads
            # hitting the Metal Device singleton concurrently causes SIGSEGV.
            # We simply abandon the timed-out future and keep the executor alive.
        return not timed_out, captured

    def _is_sys_active(self) -> bool:
        """Sys currently capturing speech, or did so within the grace window.

        Real-time signal (current sys buffer) covers the cold-start window
        before the first sys batch fires. The recent-batch timestamp covers
        brief inter-batch gaps.
        """
        if self._sys_capture is not None and self._sys_capture.buffer_seconds > 0.5:
            return True
        if self._last_sys_active_ts is None:
            return False
        age = time.monotonic() - self._last_sys_active_ts
        return age < self._cfg.SYS_ACTIVE_GRACE_SECONDS

    def _mic_max_buffer_seconds(self) -> int:
        """Mic VAD hard-drain cap, shortened while sys is active."""
        if self._is_sys_active():
            return self._cfg.VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE
        return self._cfg.VAD_MAX_BUFFER_SECONDS

    def _vad_transcribe(self) -> None:
        """Drain audio at silence boundaries (parakeet backend)."""
        if self._audio_recorder is None or self._transcriber is None:
            return

        if not self._reap_source_future("mic"):
            return

        if self._force_mic_drain_pending:
            self._force_mic_drain_pending = False
            # Force-flush pending bleed. max_buffer_seconds=0.0 makes
            # drain_to_silence hard-drain when no silence boundary exists;
            # if one does exist it drains up to it, leaving fresh user speech
            # accumulating. Buffers <0.5s are skipped by drain_to_silence itself.
            max_buf = 0.0
        else:
            max_buf = self._mic_max_buffer_seconds()
        result = self._audio_recorder.drain_to_silence(
            max_buffer_seconds=max_buf,
        )
        if result is None:
            return
        audio, chunk_energies = result
        if len(audio) == 0:
            return

        # Speech-frame-ratio gate: skip if too few chunks have speech.
        # Uses half the silence threshold to avoid filtering quiet-but-real
        # speech (peak at "norm" level ≈ RMS near the silence threshold).
        # Secondary low-floor check handles reduced-level audio environments
        # (e.g. Mac phone calls where mic RMS is well below VAD threshold).
        # The low-floor path requires a HIGHER speech ratio (2x) because
        # weak signals need more evidence of real speech to avoid sending
        # near-silence to Parakeet (which hallucinates on it).
        if chunk_energies:
            energy_floor = self._cfg.VAD_SILENCE_THRESHOLD * 0.5
            speech_chunks = sum(1 for e in chunk_energies if e >= energy_floor)
            speech_ratio = speech_chunks / len(chunk_energies)
            if speech_ratio < self._cfg.VAD_MIN_SPEECH_RATIO:
                low_floor = self._cfg.VAD_SILENCE_THRESHOLD * 0.15
                low_speech_ratio = self._cfg.VAD_MIN_SPEECH_RATIO * 2
                low_chunks = sum(1 for e in chunk_energies if e >= low_floor)
                low_ratio = low_chunks / len(chunk_energies)
                if low_ratio < low_speech_ratio:
                    log.debug(
                        "Skipping low-speech buffer (%.0f%% < %.0f%%)",
                        speech_ratio * 100,
                        self._cfg.VAD_MIN_SPEECH_RATIO * 100,
                    )
                    return
                log.debug(
                    "Low-signal audio (primary=%.0f%%, low=%.0f%%) — proceeding",
                    speech_ratio * 100,
                    low_ratio * 100,
                )

        batch_elapsed = self._batch_window_start
        self._batch_window_start = self._elapsed
        self._submit_batch_transcription(audio, batch_elapsed)

    def _sys_vad_transcribe(self) -> None:
        """Drain system audio at silence boundaries."""
        if self._sys_capture is None or self._transcriber is None:
            return

        if not self._reap_source_future("sys"):
            return

        result = self._sys_capture.drain_to_silence(
            silence_threshold=self._cfg.SYS_VAD_SILENCE_THRESHOLD,
            min_silence_ms=self._cfg.SYS_VAD_MIN_SILENCE_MS,
            max_buffer_seconds=self._cfg.SYS_VAD_MAX_BUFFER_SECONDS,
            min_buffer_seconds=self._cfg.SYS_VAD_MIN_BUFFER_SECONDS,
        )
        if result is None:
            return
        audio, chunk_energies = result
        if len(audio) == 0:
            return

        if chunk_energies:
            energy_floor = self._cfg.SYS_VAD_SILENCE_THRESHOLD * 0.5
            speech_chunks = sum(1 for e in chunk_energies if e >= energy_floor)
            speech_ratio = speech_chunks / len(chunk_energies)
            if speech_ratio < self._cfg.SYS_VAD_MIN_SPEECH_RATIO:
                max_e = max(chunk_energies) if chunk_energies else 0.0
                log.debug(
                    "Skipping low-speech sys buffer (%.0f%% < %.0f%%, "
                    "%d chunks, max_rms=%.6f, floor=%.6f)",
                    speech_ratio * 100,
                    self._cfg.SYS_VAD_MIN_SPEECH_RATIO * 100,
                    len(chunk_energies),
                    max_e,
                    energy_floor,
                )
                return

        # Sys passed the speech gate — mark sys as active so the next mic
        # drain shrinks its max-buffer (see _mic_max_buffer_seconds).
        self._last_sys_active_ts = time.monotonic()

        # Fire the force-drain flag after every speech-gated sys batch so mic
        # batch boundaries stay phase-locked to sys batch boundaries. The echo
        # filter can only match mic text against sys text that has already been
        # transcribed; letting mic batches drift out of phase with sys batches
        # (mic 12s cap vs. sys 10s cap, 2s drift per cycle → leak every ~60s)
        # periodically leaves the mic batch's tail uncovered and bleed leaks
        # through. Also flushes pending bleed immediately at podcast-pause
        # transitions.
        if not self._mic_muted:
            self._force_mic_drain_pending = True

        batch_elapsed = self._sys_batch_window_start
        self._sys_batch_window_start = self._elapsed
        self._submit_batch_transcription(audio, batch_elapsed, source="sys")

    def _append_transcript(self, text: str, batch_elapsed: int | None = None) -> None:
        self._record_transcript(text, batch_elapsed)

    def _write_pause_marker(self) -> None:
        self._emit_banner("Recording paused")
        if self._session is not None:
            self._session.append_event(
                {
                    "type": "pause",
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

    def _write_resume_marker(self) -> None:
        self._emit_banner("Recording resumed")
        if self._session is not None:
            self._session.append_event(
                {
                    "type": "resume",
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

    def _start_recording(self) -> None:
        if self.state is not AppState.IDLE:
            return
        if self._transcriber is None or not self._transcriber.is_ready:
            self._show_error("Transcriber not ready.")
            return

        # Reset view state for a fresh session.
        # Pass wall-clock epoch so the grid's Time column can render
        # ``HH:MM`` alongside elapsed time — matches the wall-clock
        # timestamps shown on note confirmations in the overlay.
        self._view.reset(session_start_epoch=time.time())
        self._clear_overlay()

        self._bind_callbacks()
        self._ignore_batch_results = False

        # The tap handle is pre-created in __main__ (before PortAudio init).
        if self._sys_audio_enabled and self._tap_handle is not None:
            self._sys_device_id = self._tap_handle.device_index
        elif self._sys_audio_enabled:
            self._sys_audio_enabled = False
            log.warning("No tap handle — system audio disabled")

        try:
            self._session = Session(base_dir=self._cfg.DEFAULT_RECORDINGS_DIR)
        except Exception as exc:
            log.exception("Failed to create recording session directory")
            self._show_error(f"Could not create session: {exc}")
            return

        self._audio_recorder = AudioRecorder(
            output_path=self._session.audio_path,
            sample_rate=self._cfg.RECORDING_SAMPLE_RATE,
            cfg=self._cfg,
        )

        try:
            self._audio_recorder.start()
        except Exception as exc:
            log.exception("Failed to start recording session")
            try:
                self._audio_recorder.stop()
            except Exception:
                log.exception("Failed to unwind audio recorder after startup error")
            try:
                self._session.finalize()
            except Exception:
                log.exception("Failed to finalize session after startup error")
            # This session never reaches Phase 2 (post_exit_cleanup) —
            # _completed_session is never set on this abort path — so
            # nothing else will release the .active marker. Release it here
            # to avoid a permanently-stuck marker (INV-5).
            self._session.release_active_marker()
            self._show_error(f"Could not start recording session: {exc}")
            self._audio_recorder = None
            self._session = None
            return

        if self._sys_audio_enabled and self._tap_handle is not None:
            from scarecrow.sys_audio import SystemAudioCapture

            try:
                self._sys_capture = SystemAudioCapture(
                    output_path=self._session.audio_sys_path,
                    device=self._tap_handle.device_index,
                )
                self._sys_capture._gain = self._cfg.SYS_GAIN
                self._sys_capture.start()
            except Exception:
                log.warning("Failed to start system audio capture", exc_info=True)
                self._sys_capture = None

        # Baseline the live CoreAudio device count so a mid-session hot-plug
        # (e.g. a Bluetooth disconnect) is detectable when the menu next opens.
        self._snapshot_device_count()

        self._batch_timer = self.set_interval(
            self._cfg.VAD_POLL_INTERVAL_MS / 1000,
            self._on_vad_poll,
        )
        self._recording_start_time = time.monotonic()
        self._elapsed = 0
        self._batch_window_start = 0
        self._sys_batch_window_start = 0
        self._batch_countdown = BATCH_INTERVAL_SECONDS
        self._word_count = 0
        self.state = AppState.RECORDING
        self._tick_timer.resume()
        self._set_status("")

        # Apply initial mute state from launch flags
        if self._mic_muted and self._audio_recorder is not None:
            self._audio_recorder.pause()
            self._write_mute_event("mic", True)
        if self._sys_muted and self._sys_capture is not None:
            self._sys_capture.pause()
            self._write_mute_event("sys", True)

        # Show session header in transcript pane
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._write_overlay(f"[dim]Session Start: {ts}[/dim]")

        if self._session is not None:
            self._session.append_event(
                {
                    "type": "recording_start",
                    "elapsed": 0,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

    def _on_vad_poll(self) -> None:
        """Poll for silence boundaries (parakeet backend)."""
        if self.state is AppState.RECORDING and not self._rotation_pending:
            # Sys drains first so its text is in the echo filter before
            # mic drains — mic bleed is then caught by is_echo().
            if self._sys_capture is not None and not self._sys_muted:
                self._sys_vad_transcribe()
            if not self._mic_muted:
                self._vad_transcribe()
        # Always update buffer age display (show whichever source has more)
        rec = self._audio_recorder
        mic_buf = float(rec.buffer_seconds) if rec else 0.0
        sys_buf = float(self._sys_capture.buffer_seconds) if self._sys_capture else 0.0
        self._batch_countdown = int(max(mic_buf, sys_buf))
        self._sync_info_bar()

    def action_pause(self) -> None:
        if self._rotation_pending:
            # A teardown worker (device switch, rotation, sys-focus,
            # device-refresh, discard-quit) owns the recorders right now —
            # pausing/resuming here would race its blocking .stop()/rebuild
            # (INV-3). The user can press again once the rotation completes.
            log.info("Pause/resume skipped — teardown in progress")
            self._set_status("Pause skipped — rotation in progress")
            return
        if self.state is AppState.RECORDING:
            # Sys drains first so its text is in the echo filter before mic
            # drains — mirrors _on_vad_poll's sys-before-mic ordering so mic
            # bleed at the pause boundary is still caught by is_echo().
            self._sys_vad_transcribe()
            self._vad_transcribe()
            self.state = AppState.PAUSED
            if self._audio_recorder is not None:
                # Force-flush any remaining pre-pause audio that VAD couldn't
                # drain (e.g. speech without a silence boundary). This
                # prevents stale audio from contaminating post-resume
                # transcription. Sys is flushed+submitted before mic (echo
                # ordering). Each source is gated by its own per-source busy
                # check inside _submit_batch_transcription (via
                # _reap_source_future) rather than the shared _batch_futures
                # set — a busy mic slot can no longer cause the sys buffer to
                # be silently discarded, and vice versa.
                if self._sys_capture is not None:
                    sys_audio = self._sys_capture.drain_buffer()
                    if sys_audio is not None and len(sys_audio) > 0:
                        sys_elapsed = self._sys_batch_window_start
                        self._sys_batch_window_start = self._elapsed
                        self._submit_batch_transcription(
                            sys_audio, sys_elapsed, source="sys"
                        )
                    try:
                        self._sys_capture.pause()
                    except Exception:
                        log.warning("Failed to pause system audio", exc_info=True)
                audio = self._audio_recorder.drain_buffer()
                if audio is not None and len(audio) > 0:
                    batch_elapsed = self._batch_window_start
                    self._batch_window_start = self._elapsed
                    self._submit_batch_transcription(audio, batch_elapsed)
                try:
                    self._audio_recorder.pause()
                except Exception as exc:
                    log.exception("Failed to pause audio recorder")
                    self._set_status(f"Could not pause recorder: {exc}", error=True)
            self._set_status("Paused")
            self._write_pause_marker()
            return

        if self.state is AppState.PAUSED:
            self.state = AppState.RECORDING
            if self._audio_recorder is not None:
                # Only resume sources that aren't muted
                if not self._mic_muted:
                    try:
                        self._audio_recorder.resume()
                    except Exception as exc:
                        log.exception("Failed to resume audio recorder")
                        self._set_status(
                            f"Could not resume recorder: {exc}", error=True
                        )
                if self._sys_capture is not None and not self._sys_muted:
                    try:
                        self._sys_capture.resume()
                    except Exception:
                        log.warning("Failed to resume system audio", exc_info=True)
            self._write_resume_marker()
            self._batch_countdown = BATCH_INTERVAL_SECONDS
            self._last_divider_elapsed = -self._cfg.DIVIDER_INTERVAL
            self._set_status("")
            self._sync_info_bar()

    def _write_mute_event(self, source: str, muted: bool) -> None:
        """Record a mute/unmute event in the session transcript."""
        if self._session is None:
            return
        self._session.append_event(
            {
                "type": "mute" if muted else "unmute",
                "source": source,
                "elapsed": self._elapsed,
                "timestamp": datetime.now().isoformat(timespec="seconds"),
            }
        )

    def _write_mute_status(self, source: str, muted: bool) -> None:
        """Write a mute/unmute status line to the transcript display."""
        action = "MUTED" if muted else "UNMUTED"
        label = "Mic" if source == "mic" else "Sys audio"
        self._emit_banner(f"{label} {action}")

    def _write_sensitivity_event(self, source: str, preset: str) -> None:
        """Record a sensitivity change in the transcript and session JSONL."""
        label = "Mic" if source == "mic" else "Sys audio"
        self._emit_banner(f"{label} gain → {preset}")
        if self._session is not None:
            self._session.append_event(
                {
                    "type": "sensitivity",
                    "source": source,
                    "preset": preset,
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

    def action_mute_mic(self) -> None:
        if self.state is not AppState.RECORDING:
            return
        if self._audio_recorder is None:
            return
        if self._rotation_pending:
            # A teardown worker owns the recorders right now — muting here
            # would race its blocking .stop()/rebuild (INV-3).
            log.info("Mic mute skipped — teardown in progress")
            self._set_status("Mute skipped — rotation in progress")
            return
        self._mic_muted = not self._mic_muted
        log.info("Mic %s", "muted" if self._mic_muted else "unmuted")
        self._write_mute_event("mic", self._mic_muted)
        self._write_mute_status("mic", self._mic_muted)
        if self._mic_muted:
            # Discard any pending force-drain; a stale flag must not fire after
            # the user unmutes (potentially much later when audio context differs).
            self._force_mic_drain_pending = False
            # Drain buffer before muting — discard if executor busy
            self._reap_batch_futures()
            if not self._batch_futures:
                audio = self._audio_recorder.drain_buffer()
                if audio is not None and len(audio) > 0:
                    batch_elapsed = self._batch_window_start
                    self._batch_window_start = self._elapsed
                    self._submit_batch_transcription(audio, batch_elapsed)
            else:
                self._audio_recorder.drain_buffer()
            self._audio_recorder.pause()
        else:
            self._audio_recorder.resume()
        self._sync_info_bar()

    def action_mute_sys(self) -> None:
        if self.state is not AppState.RECORDING:
            return
        if self._sys_capture is None:
            return
        if self._rotation_pending:
            # A teardown worker owns the recorders right now — muting here
            # would race its blocking .stop()/rebuild (INV-3).
            log.info("Sys mute skipped — teardown in progress")
            self._set_status("Mute skipped — rotation in progress")
            return
        self._sys_muted = not self._sys_muted
        log.info("Sys %s", "muted" if self._sys_muted else "unmuted")
        self._write_mute_event("sys", self._sys_muted)
        self._write_mute_status("sys", self._sys_muted)
        if self._sys_muted:
            self._reap_batch_futures()
            if not self._batch_futures:
                sys_audio = self._sys_capture.drain_buffer()
                if sys_audio is not None and len(sys_audio) > 0:
                    sys_elapsed = self._sys_batch_window_start
                    self._sys_batch_window_start = self._elapsed
                    self._submit_batch_transcription(
                        sys_audio, sys_elapsed, source="sys"
                    )
            else:
                self._sys_capture.drain_buffer()
            self._sys_capture.pause()
        else:
            self._sys_capture.resume()
        self._sync_info_bar()

    def action_vad_menu(self) -> None:
        """Open the combined VAD sensitivity menu via keybinding."""
        self.push_context_menu(None)

    def push_context_menu(self, source: str | None) -> None:
        """Open the context menu. *source*=None shows both mic and sys."""
        if self.state is not AppState.RECORDING:
            return
        # Guard against stacking
        if any(isinstance(s, ContextMenuScreen) for s in self.screen_stack[1:]):
            return

        def _open_menu() -> None:
            # Re-check the stacking guard: if the device refresh was
            # dispatched off-loop, a second push_context_menu call could have
            # raced it (e.g. the refresh was already pending, so that second
            # call's on_refreshed fired immediately and opened the menu first).
            if any(isinstance(s, ContextMenuScreen) for s in self.screen_stack[1:]):
                return
            self.push_screen(
                ContextMenuScreen(source),
                callback=self._handle_context_menu,
            )

        # Refresh PortAudio's cached device table if the audio topology changed
        # (e.g. a Bluetooth unplug) so the input menu lists live devices and the
        # indices it offers map to the right hardware. The menu opens either
        # way — immediately if no refresh is needed, or once the off-loop
        # refresh completes — via on_refreshed.
        self._sync_audio_devices_if_stale(on_refreshed=_open_menu)

    def _handle_context_menu(self, result: str | None) -> None:
        """Apply the user's context menu selection."""
        if not result:
            return

        # Input device switch ("input_device:7")
        if result.startswith("input_device:"):
            try:
                dev_id = int(result.split(":", 1)[1])
            except (ValueError, IndexError):
                return
            self._switch_input_device(dev_id)
            return

        # Sys-source focus switch ("sys_focus:1234" or "sys_focus:none")
        if result.startswith("sys_focus:"):
            target = result.split(":", 1)[1]
            if target == "none":
                self.action_sys_focus(None)
            else:
                try:
                    self.action_sys_focus(int(target))
                except ValueError:
                    log.warning("Malformed sys_focus menu id: %r", result)
            return

        # Parse prefixed IDs from combined menu ("mic:vad_low")
        if ":" in result:
            source, action = result.split(":", 1)
        else:
            source, action = "mic", result

        if action == "toggle_mute":
            if source == "mic":
                self.action_mute_mic()
            else:
                self.action_mute_sys()
            return
        # Input gain presets
        preset = action.removeprefix("vad_")
        presets = self._SYS_PRESETS if source == "sys" else self._MIC_PRESETS
        if preset not in presets:
            return
        gain = presets[preset]
        if source == "mic":
            self._vad_sensitivity = preset
            self._cfg.MIC_GAIN = gain
            log.info("Mic gain → %s (%.1fx)", preset, gain)
        else:
            self._sys_vad_sensitivity = preset
            self._cfg.SYS_GAIN = gain
            if self._sys_capture:
                self._sys_capture._gain = gain
            log.info("Sys gain → %s (%.1fx)", preset, gain)
        self._write_sensitivity_event(source, preset)
        self._set_status(f"{source.upper()} gain: {preset}")

    def _switch_input_device(self, device_id: int) -> None:
        """Switch the mic recorder to a different input device.

        Reuses the segment rotation machinery: drains buffers, waits for
        in-flight futures, stops the current recorder, then starts a new one
        on the next segment audio path (to avoid overwriting existing audio).

        The blocking work (waiting on in-flight futures, stopping the old
        recorder, constructing + starting the new one) runs off the event
        loop via ``_run_teardown_off_loop``; only guard checks, buffer drain,
        and state/UI mutation happen here on the loop.
        """
        import sounddevice as sd

        if self._session is None or self._audio_recorder is None:
            return

        # No-op if already recording from this device
        if self._audio_recorder._opened_device_id == device_id:
            return

        if self._rotation_pending:
            log.info("Input switch skipped — teardown already pending")
            return
        self._rotation_pending = True

        try:
            dev_name: str = sd.query_devices(device_id).get(
                "name", f"Device {device_id}"
            )
        except Exception:
            dev_name = f"Device {device_id}"

        log.info("Switching input device → %d (%s)", device_id, dev_name)

        # On loop: drain VAD buffer (touches recorder buffer only) BEFORE stop.
        if not self._mic_muted:
            with contextlib.suppress(Exception):
                self._audio_recorder.drain_to_silence()

        # On loop: reap already-completed futures, then capture the still-
        # pending ones for the worker to wait on.
        self._reap_batch_futures()
        pre_futures = list(self._batch_futures)

        old_recorder = self._audio_recorder
        next_seg = self._current_segment + 1
        new_mic_path = self._session.audio_path_for_segment(next_seg)
        mic_muted = self._mic_muted
        cfg = self._cfg

        def _blocking():
            # Worker thread — blocking only.
            for fut in pre_futures:
                try:
                    fut.result(timeout=5)
                except Exception:
                    log.warning("In-flight batch timed out during device switch")
            with contextlib.suppress(Exception):
                old_recorder.stop()
            new_recorder = AudioRecorder(
                output_path=new_mic_path,
                sample_rate=cfg.RECORDING_SAMPLE_RATE,
                device=device_id,
                cfg=cfg,
            )
            new_recorder.start()  # PortAudio open — blocking; raises on failure
            if mic_muted:
                new_recorder.pause()
            return new_recorder

        def _done(new_recorder) -> None:
            self._audio_recorder = new_recorder
            self._current_segment = next_seg
            self._batch_futures.clear()
            self._batch_meta.clear()
            self._mic_device_id = device_id
            self._batch_window_start = self._elapsed
            self._session.append_event(
                {
                    "type": "input_device_changed",
                    "device_id": device_id,
                    "device_name": dev_name,
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )
            self.notify(f"Input switched: {dev_name}", timeout=4)
            log.info("Input device switch complete → %s", dev_name)
            self._rotation_pending = False

        def _err(exc) -> None:
            log.exception("Failed to start recorder on new device", exc_info=exc)
            self._audio_recorder = None
            self._batch_futures.clear()
            self._batch_meta.clear()
            self._set_status(f"Failed to switch to {dev_name}", error=True)
            self._rotation_pending = False

        self._run_teardown_off_loop(
            _blocking, _done, on_error=_err, label="switch_input"
        )

    def _snapshot_device_count(self) -> None:
        """Record the live CoreAudio device count as the staleness baseline."""
        try:
            from scarecrow import _coreaudio

            self._ca_device_count = len(_coreaudio.list_device_ids())
        except Exception:
            log.debug(
                "CoreAudio enumeration failed; device baseline unset", exc_info=True
            )
            self._ca_device_count = None

    @staticmethod
    def _device_name(sd, index: int | None) -> str | None:
        """Return the PortAudio device name for *index*, or None."""
        if index is None:
            return None
        try:
            info = sd.query_devices(index)
            return info.get("name") if isinstance(info, dict) else None
        except Exception:
            return None

    @staticmethod
    def _find_input_index_by_name(sd, name: str) -> int | None:
        """Return the index of an input device whose name matches *name* exactly."""
        try:
            for i, dev in enumerate(sd.query_devices()):
                if (
                    isinstance(dev, dict)
                    and dev.get("max_input_channels", 0) > 0
                    and dev.get("name", "") == name
                ):
                    return i
        except Exception:
            return None
        return None

    @staticmethod
    def _find_tap_index(sd) -> int | None:
        """Return the index of the Scarecrow tap aggregate device, or None."""
        try:
            for i, dev in enumerate(sd.query_devices()):
                if (
                    isinstance(dev, dict)
                    and dev.get("max_input_channels", 0) > 0
                    and "scarecrow tap" in dev.get("name", "").lower()
                ):
                    return i
        except Exception:
            return None
        return None

    def _sync_audio_devices_if_stale(
        self, on_refreshed: Callable[[], None] | None = None
    ) -> bool:
        """Refresh PortAudio's device table when the audio topology changed.

        PortAudio snapshots its device list at initialisation and never observes
        later CoreAudio hot-plug events (e.g. unplugging a Bluetooth device), so
        the Ctrl+V input menu can list a dead device or stale indices afterwards.
        CoreAudio is always live, so a change in its device count is our signal
        that PortAudio is stale.

        The staleness CHECK (CoreAudio device-count compare) is cheap and stays
        on the loop. If nothing is stale (or a refresh can't be attempted — not
        recording, no session, enumeration failed, or a rotation is already in
        flight), ``on_refreshed()`` — if given — is called immediately and this
        returns False without touching hardware.

        If stale, the REFRESH is dispatched off the event loop via
        ``_run_teardown_off_loop``: it drains and stops the recorders, cycles
        PortAudio (a re-init invalidates every open stream and renumbers device
        indices), re-resolves the sys-tap aggregate and the pinned mic *by name*
        (identity survives renumbering; the index does not), and builds fresh
        recorders on the next segment (so the current audio file isn't
        truncated). The on-loop completion assigns the resolved indices +
        recorders, bumps the segment, appends the transcript event, clears the
        rotation guard, and finally calls ``on_refreshed()``.

        Returns True if a refresh was triggered (dispatched off-loop); False if
        the topology was unchanged, a refresh couldn't be attempted, or a
        rotation was already pending.
        """
        if self.state is not AppState.RECORDING or self._session is None:
            if on_refreshed is not None:
                on_refreshed()
            return False
        try:
            from scarecrow import _coreaudio

            live_count = len(_coreaudio.list_device_ids())
        except Exception:
            log.debug("CoreAudio enumeration failed; skipping refresh", exc_info=True)
            if on_refreshed is not None:
                on_refreshed()
            return False

        if self._ca_device_count is None:
            self._ca_device_count = live_count
            if on_refreshed is not None:
                on_refreshed()
            return False
        if live_count == self._ca_device_count:
            if on_refreshed is not None:
                on_refreshed()
            return False

        if self._rotation_pending:
            log.info("Device refresh skipped — teardown already pending")
            if on_refreshed is not None:
                on_refreshed()
            return False

        log.info(
            "Audio topology changed (devices %d → %d) — refreshing PortAudio",
            self._ca_device_count,
            live_count,
        )
        self._rotation_pending = True

        import sounddevice as sd

        # On loop: capture the pinned mic's name BEFORE indices are renumbered
        # (identity survives renumbering; the index does not).
        pinned_mic_name = self._device_name(sd, self._mic_device_id)

        # On loop: drain so the last buffered speech isn't lost when recorders
        # rebuild.
        if self._audio_recorder is not None and not self._mic_muted:
            with contextlib.suppress(Exception):
                self._audio_recorder.drain_to_silence()
        self._reap_batch_futures()

        old_mic_recorder = self._audio_recorder
        old_sys_capture = self._sys_capture
        tap_handle = self._tap_handle
        next_seg = self._current_segment + 1

        def _blocking():
            # Worker thread — blocking only.
            if old_mic_recorder is not None:
                with contextlib.suppress(Exception):
                    old_mic_recorder.stop()
            if old_sys_capture is not None:
                with contextlib.suppress(Exception):
                    old_sys_capture.stop()

            # Cycle PortAudio so it re-enumerates the live CoreAudio device list.
            # PM-1/CR-1: do NOT swallow this — a failed re-init must propagate
            # (via `_run_teardown_off_loop`'s except-clause) to `_err`, not
            # `_done`, so `_ca_device_count` is left at its stale value and the
            # next tick retries, instead of this being silently marked
            # "refreshed" and poisoning the staleness baseline (INV-6).
            sd._terminate()
            sd._initialize()

            # Re-resolve indices renumbered by the cycle.
            new_tap_idx = None
            if tap_handle is not None:
                new_tap_idx = self._find_tap_index(sd)
                if new_tap_idx is None:
                    log.warning("Sys-tap device not found after refresh")
            new_mic_device_id = None
            if pinned_mic_name is not None:
                # None here means the pinned mic is gone → fall back to default.
                new_mic_device_id = self._find_input_index_by_name(sd, pinned_mic_name)

            mic_recorder, sys_capture = self._build_recorders_for_segment(
                next_seg,
                mic_device_id=new_mic_device_id,
                tap_handle=tap_handle if new_tap_idx is not None else None,
                tap_device_index=new_tap_idx,
            )
            return new_tap_idx, new_mic_device_id, mic_recorder, sys_capture

        def _done(result) -> None:
            try:
                new_tap_idx, new_mic_device_id, mic_recorder, sys_capture = result
                self._ca_device_count = live_count

                if tap_handle is not None and new_tap_idx is not None:
                    tap_handle.device_index = new_tap_idx
                    self._sys_device_id = new_tap_idx
                if pinned_mic_name is not None:
                    self._mic_device_id = new_mic_device_id

                self._session.append_event(
                    {
                        "type": "audio_devices_refreshed",
                        "device_count": live_count,
                        "elapsed": self._elapsed,
                        "timestamp": datetime.now().isoformat(timespec="seconds"),
                    }
                )

                # Bump the segment so the rebuilt recorders write fresh files.
                self._current_segment = next_seg
                self._audio_recorder = mic_recorder
                self._sys_capture = sys_capture
                if self._mic_muted and self._audio_recorder is not None:
                    self._audio_recorder.pause()
                if self._sys_muted and self._sys_capture is not None:
                    self._sys_capture.pause()
                self._batch_window_start = self._elapsed
                self._sys_batch_window_start = self._elapsed
            except Exception:
                log.exception("Audio device refresh completion failed")
            finally:
                self._rotation_pending = False
                if on_refreshed is not None:
                    on_refreshed()

        def _err(exc) -> None:
            log.exception("Audio device refresh failed", exc_info=exc)
            # PM-1/CR-1: leave `_ca_device_count` at its stale value (do NOT
            # set it to `live_count`) — the next staleness check sees the
            # count mismatch again and retries. Advancing it here would
            # silently mark a failed PortAudio re-init as "refreshed",
            # suppressing further recovery attempts.
            self._rotation_pending = False
            self._warn_transcript(
                "Audio device refresh failed — will retry automatically"
            )
            self._set_status("Audio device refresh failed", error=True)
            if on_refreshed is not None:
                on_refreshed()

        self._run_teardown_off_loop(
            _blocking, _done, on_error=_err, label="sync_audio_devices"
        )
        return True

    def action_sys_focus(self, pid: int | None, *, source: str = "user") -> None:
        """Switch the system-audio Process Tap to focus a PID (or None for global mix).

        Mirrors ``_switch_input_device``'s drain/wait/stop/rebuild/restart pattern,
        but operates on BOTH recorders and rebuilds the Process Tap via
        ``rebuild_system_tap``. Blocking work (waiting on pre-drain futures,
        stopping both recorders, the tap rebuild, and constructing/starting the
        replacement recorders) runs off the event loop via
        ``_run_teardown_off_loop``; guard checks, buffer drain, and all
        state/UI mutation stay on the loop.

        On rebuild failure (``new is current``) or a raise from the rebuild,
        recovers by starting fresh recorders on the NEXT segment (never reopening
        the current segment, which would truncate the just-closed audio) on the
        previous tap, and surfaces an InfoBar error — no transcript event.

        Args:
            pid: PID to focus on, or ``None`` to restore the global system mix.
            source: ``"user"`` for menu-initiated, ``"watcher"`` for Task 3.2's
                process-exit fallback (different transcript event type).
        """
        from scarecrow.audio_tap import (
            list_audio_processes,
            rebuild_system_tap,
        )

        # Guards
        if self.state is not AppState.RECORDING:
            return
        if self._session is None or self._tap_handle is None:
            return
        if pid == self._sys_focus_pid:
            return  # CR-6 no-op
        if self._rotation_pending:
            log.info("Sys focus skipped — rotation already pending")
            return

        self._rotation_pending = True

        # On loop: wait for futures that were ALREADY in flight before we
        # drain. The drain step below will submit NEW futures; we don't wait
        # on those (they'd cause a multi-second hang since each drained batch
        # transcribes in real-time RTF * audio-duration). Pre-drain futures
        # finish quickly because they were already most of the way through —
        # the actual `.result()` wait moves to the worker below.
        self._reap_batch_futures()
        pre_drain_futures = list(self._batch_futures)

        # On loop: drain both buffers now (CR-6: drain_buffer, not
        # drain_to_silence — touches _batch_futures/executor/state, so it
        # stays on the loop). New futures from these submissions remain
        # tracked in _batch_futures and land asynchronously after the rotation.
        # Sys submits before mic so its text is in the echo filter before mic
        # is checked (mirrors _on_vad_poll's sys-before-mic ordering).
        if self._sys_capture is not None and not self._sys_muted:
            sys_audio = self._sys_capture.drain_buffer()
            if sys_audio is not None and len(sys_audio) > 0:
                self._submit_batch_transcription(
                    sys_audio, self._sys_batch_window_start, source="sys"
                )
        if self._audio_recorder is not None and not self._mic_muted:
            mic_audio = self._audio_recorder.drain_buffer()
            if mic_audio is not None and len(mic_audio) > 0:
                self._submit_batch_transcription(mic_audio, self._batch_window_start)

        old_mic_recorder = self._audio_recorder
        old_sys_capture = self._sys_capture
        old_tap = self._tap_handle
        mic_device_id = self._mic_device_id
        next_seg = self._current_segment + 1

        def _blocking():
            # Worker thread — blocking + read-only self.* access only.

            # Look up bundle_id / display_name BEFORE rebuild (after rebuild,
            # the process may briefly disappear from the enumeration).
            bundle_id: str | None = None
            display_name: str = "System-wide" if pid is None else f"Process {pid}"
            if pid is not None:
                for proc in list_audio_processes():
                    if proc.pid == pid:
                        bundle_id = proc.bundle_id
                        display_name = proc.display_name
                        break

            for fut in pre_drain_futures:
                try:
                    fut.result(timeout=2)
                except Exception:
                    log.warning("In-flight batch timed out during sys focus rotation")

            # Stop recorders BEFORE rebuild: audio_tap.rebuild calls
            # sd._terminate()/_initialize() inside _find_sounddevice_index,
            # which would invalidate any open PortAudio stream.
            if old_mic_recorder is not None:
                with contextlib.suppress(Exception):
                    old_mic_recorder.stop()
            if old_sys_capture is not None:
                with contextlib.suppress(Exception):
                    old_sys_capture.stop()

            # Attempt the rebuild. A raise from rebuild_system_tap (ctypes /
            # CoreAudio) is funneled into the failure branch so the recorders
            # are always recovered rather than left stopped (F5).
            try:
                new_tap = rebuild_system_tap(old_tap, focus_pid=pid)
            except Exception:
                log.exception("Sys focus rebuild raised — recovering previous source")
                new_tap = old_tap

            success = new_tap is not old_tap
            # Build recorders on the resolved tap: on failure new_tap is
            # old_tap, so this rebuilds unchanged (exactly the original
            # failure-branch behavior); on success it's the new tap.
            mic_recorder, sys_capture = self._build_recorders_for_segment(
                next_seg, mic_device_id=mic_device_id, tap_handle=new_tap
            )
            return success, new_tap, mic_recorder, sys_capture, bundle_id, display_name

        def _done(result) -> None:
            try:
                (
                    success,
                    new_tap,
                    mic_recorder,
                    sys_capture,
                    bundle_id,
                    display_name,
                ) = result

                # Bump segment for both mic and sys, assign the rebuilt
                # recorders, re-apply mute, reset batch/divider state — same
                # for both branches (the original failure branch also bumped
                # the segment and restarted recorders on the previous tap).
                self._current_segment = next_seg
                self._audio_recorder = mic_recorder
                self._sys_capture = sys_capture
                if self._mic_muted and self._audio_recorder is not None:
                    self._audio_recorder.pause()
                if self._sys_muted and self._sys_capture is not None:
                    self._sys_capture.pause()
                self._batch_window_start = self._elapsed
                self._sys_batch_window_start = self._elapsed
                self._last_divider_elapsed = self._elapsed - self._cfg.DIVIDER_INTERVAL

                if not success:
                    # Failure branch: recover on a FRESH segment. Never reopen
                    # the current segment — start() reopens the soundfile in
                    # mode='w' and truncates the just-closed audio (F1).
                    # _tap_handle is untouched (still the old tap), so this
                    # restores the previous source. No transcript event, no
                    # banner.
                    log.warning(
                        "Sys focus rebuild failed (focus_pid=%s) — restoring previous",
                        pid,
                    )
                    self._set_status(
                        "Sys focus failed; staying on previous source", error=True
                    )
                    return

                # Success branch
                self._tap_handle = new_tap
                self._sys_device_id = new_tap.device_index
                self._sys_focus_pid = pid  # rebuild succeeded; focus is now pid
                # Manage the watcher timer based on the new focus state
                if pid is None:
                    self._sys_focus_watch_timer.pause()
                else:
                    self._sys_focus_miss_count = 0  # reset before the first poll
                    self._sys_focus_watch_timer.resume()

                # Write transcript event
                event_type = (
                    "sys_source_fallback"
                    if source == "watcher"
                    else "sys_source_changed"
                )
                self._session.append_event(
                    {
                        "type": event_type,
                        "source": source,
                        "pid": pid,
                        "bundle_id": bundle_id,
                        "display_name": display_name,
                        "elapsed": self._elapsed,
                        "timestamp": datetime.now().isoformat(timespec="seconds"),
                    }
                )

                # Segment marker
                _seg = self._current_segment
                _dn = display_name
                self._emit_banner(f"segment {_seg} (Sys: {_dn})")

                # Status message
                if source == "watcher":
                    self._set_status(f"{display_name} exited — sys is now system-wide")
                else:
                    self._set_status(f"Sys → {display_name}")

                log.info("Sys focus rotation complete → %s", display_name)
            except Exception:
                log.exception("Sys focus completion failed")
            finally:
                self._rotation_pending = False

        def _err(exc) -> None:
            log.exception("Sys focus teardown failed", exc_info=exc)
            self._set_status("Sys focus failed", error=True)
            self._rotation_pending = False

        self._run_teardown_off_loop(_blocking, _done, on_error=_err, label="sys_focus")

    def _build_recorders_for_segment(
        self,
        segment_number: int,
        *,
        mic_device_id: int | None,
        tap_handle,
        tap_device_index: int | None = None,
    ):
        """Worker-safe: CONSTRUCT + start() mic and (if tap) sys recorders for the
        segment; RETURN ``(mic_recorder_or_None, sys_capture_or_None)``. Assigns
        nothing to ``self`` — mute is re-applied by the on-loop completion after
        assignment.

        ``tap_device_index``, if given, overrides ``tap_handle.device_index`` for
        the sys-capture device. Callers that re-resolve the tap's index off-loop
        (e.g. after cycling PortAudio) must pass the freshly resolved index here
        — ``tap_handle.device_index`` itself isn't updated until the on-loop
        completion runs, so using it directly during the same rebuild would open
        the stale, pre-renumbering index.

        Tolerates individual recorder failures by logging and returning ``None``
        for that slot. Callable from a worker thread: reads only its arguments
        plus ``self._session``/``self._cfg`` (safe — a rotation in flight holds
        ``_rotation_pending``, which blocks any concurrent mutation of those, and
        ``_session``/``_cfg`` are not reassigned mid-session). Used by
        ``_finalize_rotation``, ``_sync_audio_devices_if_stale``, and
        ``action_sys_focus`` — all three now call this directly from a worker
        thread; there is no remaining on-loop wrapper (the last one,
        ``_start_recorders_for_segment``, was deleted once ``action_sys_focus``
        — its last caller — moved off-loop in stage 3).
        """
        from scarecrow.sys_audio import SystemAudioCapture

        if self._session is None:
            return None, None

        mic_recorder: AudioRecorder | None
        mic_path = self._session.audio_path_for_segment(segment_number)
        try:
            mic_recorder = AudioRecorder(
                output_path=mic_path,
                sample_rate=self._cfg.RECORDING_SAMPLE_RATE,
                device=mic_device_id,
                cfg=self._cfg,
            )
            mic_recorder.start()
        except Exception:
            log.exception("Failed to start mic recorder for segment %d", segment_number)
            mic_recorder = None

        sys_capture = None
        if tap_handle is not None:
            sys_path = self._session.audio_sys_path_for_segment(segment_number)
            device_index = (
                tap_device_index
                if tap_device_index is not None
                else tap_handle.device_index
            )
            try:
                sys_capture = SystemAudioCapture(
                    output_path=sys_path,
                    device=device_index,
                )
                sys_capture._gain = self._cfg.SYS_GAIN
                sys_capture.start()
            except Exception:
                log.exception(
                    "Failed to start sys capture for segment %d", segment_number
                )
                sys_capture = None

        return mic_recorder, sys_capture

    def _poll_sys_focus(self) -> None:
        """Poll for the focused PID exiting; fall back to system-wide after 2 misses.

        Called by ``_sys_focus_watch_timer`` (started paused in ``on_mount``,
        resumed by ``action_sys_focus`` when ``_sys_focus_pid`` becomes non-None).

        Defensive: pauses itself if ``_sys_focus_pid is None`` or
        ``_sys_capture is None`` (covers state changes that bypass
        ``action_sys_focus``, e.g. cleanup paths).
        """
        from scarecrow.audio_tap import list_audio_processes

        # Defensive self-pause: if state changed externally, stop polling.
        if self._sys_focus_pid is None or self._sys_capture is None:
            self._sys_focus_watch_timer.pause()
            self._sys_focus_miss_count = 0
            return

        try:
            present_pids = {proc.pid for proc in list_audio_processes()}
        except Exception:
            log.warning("Sys focus watcher: list_audio_processes failed", exc_info=True)
            return  # Treat as inconclusive; do not increment miss count.

        if self._sys_focus_pid in present_pids:
            self._sys_focus_miss_count = 0
            return

        self._sys_focus_miss_count += 1
        log.info(
            "Sys focus watcher: focused PID %d missing (miss %d)",
            self._sys_focus_pid,
            self._sys_focus_miss_count,
        )
        if self._sys_focus_miss_count >= 2:
            log.info(
                "Sys focus watcher: 2 consecutive misses — falling back to system-wide"
            )
            self._sys_focus_miss_count = 0
            self.action_sys_focus(None, source="watcher")

    def action_clear_overlay(self) -> None:
        """Esc keybinding — dismiss the overlay panel (help, errors, etc.)."""
        self._clear_overlay()

    def action_quit(self) -> None:
        log.info("action_quit triggered (ctrl+q)")
        self._shutdown_summary = self._collect_shutdown_metrics()
        self._set_status("Shutting down…")
        self.set_timer(0.3, self._deferred_quit)

    def action_quick_quit(self) -> None:
        log.info("action_quick_quit triggered (ctrl+shift+q)")
        self._skip_summary = True
        self._shutdown_summary = self._collect_shutdown_metrics()
        self._set_status("Shutting down (no summary)…")
        self.set_timer(0.3, self._deferred_quit)

    def action_discard_quit(self) -> None:
        if not self._awaiting_discard_confirm:
            self._awaiting_discard_confirm = True
            self._set_status(
                "Discard? Ctrl+Shift+D again to confirm",
                error=True,
            )
            self._discard_confirm_timer = self.set_timer(
                3.0, self._cancel_discard_confirm
            )
            return
        # Confirmed — execute discard
        self._awaiting_discard_confirm = False
        self._discard_confirm_timer.stop()
        self._execute_discard_quit()

    def _cancel_discard_confirm(self) -> None:
        self._awaiting_discard_confirm = False
        self._set_status("")

    def _execute_discard_quit(self) -> None:
        """Discard-quit: hardware teardown off-loop, then rename + exit on the loop.

        ``_collect_shutdown_metrics()`` stays on the loop before dispatch (it's
        cheap). ``cleanup_after_exit`` (the blocking hardware teardown — recorder
        stop, executor/transcriber shutdown, session finalize) runs in the
        worker. The rotation guard is reused here (not gated on it already being
        clear — quitting must proceed regardless) so the tick timer and any
        mute/pause/flush actions skip touching the recorders while the worker
        owns them. Completion does the ``.discarded/`` rename and ``self.exit()``
        — exit MUST run on the loop, after teardown.

        NOTE: the worker calls ``cleanup_after_exit`` with ``include_ui=False``,
        which suppresses every sub-step's off-loop ``_show_error``/``query_one``
        DOM query (errors are still ``log.exception``'d) — on a discard we're
        throwing the session away and exiting immediately, so surfacing a
        teardown sub-step error via a TUI modal that's about to be destroyed is
        both unsafe (off-loop DOM access) and pointless. The one residual
        off-loop UI touch is ``_cleanup_reset_state``'s
        ``self.state = AppState.IDLE``, which is self-guarded (falls back to
        setting ``self._reactive_state`` directly on failure) and moot anyway
        since ``self.exit()`` follows immediately on the loop.

        On-loop success/failure reporting for the ``.discarded/`` rename
        itself (Phase 4 Task 4.1): ``_discard_mode`` — and therefore the
        "Session discarded." printout in ``__main__.py`` — is set ONLY when
        the rename actually lands. If it raises, the failure is logged and
        surfaced via ``_set_status(..., error=True)``, and the still-intact
        session is left for the normal (non-discard) shutdown printout to
        report instead of being silently claimed as discarded.
        """
        session_dir = self._session.session_dir if self._session else None
        self._shutdown_summary = self._collect_shutdown_metrics()

        # Reuse the rotation guard so the tick timer (_check_device_loss /
        # _check_segment_boundary) and mute/pause/flush actions don't touch the
        # recorders while the teardown worker below owns them.
        self._rotation_pending = True

        def _blocking():
            # Worker thread — the hardware teardown. Phase 1 with discard flag
            # skips flush/metrics/end-header, still does hardware teardown +
            # session finalize (closes handles). include_ui=False: a discard is
            # about to exit immediately, so sub-step errors are logged only —
            # no off-loop InfoBar/query_one DOM access.
            self.cleanup_after_exit(include_ui=False, discard=True)

        def _done(_result) -> None:
            # Soft-delete: move session to .discarded/ subfolder. Only report
            # "discarded" when the relocation actually lands on disk — a
            # session that failed to move must never be reported discarded
            # while it's still sitting at its original path (false success).
            discarded_ok = True
            if session_dir is not None and session_dir.exists():
                discarded_dir = session_dir.parent / ".discarded"
                dest = discarded_dir / session_dir.name
                try:
                    discarded_dir.mkdir(exist_ok=True)
                    session_dir.rename(dest)
                    log.info("Discarded session → %s", dest)
                    # INV-5: discard skips Phase 2 (post_exit_cleanup) entirely,
                    # so nothing else will ever release the .active marker for
                    # this session — release it here, at its new (post-rename)
                    # location, now that the move is confirmed to have landed.
                    # A failed move leaves the marker in place at the original
                    # path (see `except` below) so the normal-quit fallback's
                    # Phase 2 still sees a live session for its full duration.
                    with contextlib.suppress(OSError):
                        (dest / ".active").unlink(missing_ok=True)
                except Exception:
                    discarded_ok = False
                    log.exception(
                        "Failed to move session to .discarded/ — session "
                        "preserved at %s",
                        session_dir,
                    )
                    self._set_status(
                        f"Discard failed — session preserved at {session_dir}",
                        error=True,
                    )

            self._rotation_pending = False
            if discarded_ok:
                self._discard_mode = True
                self._completed_session = None  # prevent Phase 2
            # else: leave _discard_mode False and _completed_session as
            # cleanup_after_exit(discard=True) set it above (the real,
            # un-renamed Session). __main__.py's finally block only prints
            # "Session discarded." when _discard_mode is True — otherwise it
            # falls into the normal-quit branch, which re-runs
            # cleanup_after_exit() (a no-op here — already finalized) and
            # post_exit_cleanup() (Phase 2) against the still-intact session,
            # so a failed discard degrades to a normal, visible completion
            # rather than vanishing silently.
            self.exit()

        def _err(exc) -> None:
            log.exception("Discard-quit teardown failed", exc_info=exc)
            self._rotation_pending = False
            # Still exit — the user explicitly asked to quit. _discard_mode
            # stays False here too (never set on this path), so the same
            # non-discard fallback described above applies: whatever
            # cleanup_after_exit(discard=True) managed to do before failing
            # is what's left, and it's surfaced via the normal shutdown
            # printout rather than a false "discarded" claim.
            self.exit()

        self._run_teardown_off_loop(
            _blocking, _done, on_error=_err, label="discard_quit"
        )

    def _collect_shutdown_metrics(self) -> str:
        h = self._elapsed // 3600
        m = (self._elapsed % 3600) // 60
        s = self._elapsed % 60
        duration = f"{h:02d}:{m:02d}:{s:02d}"

        lines = [
            f"  Duration:    {duration}",
            f"  Words:       {self._word_count}",
        ]

        if self._session is not None:
            session_dir = self._session.session_dir
            lines.append(f"  Session:     {session_dir}")

            n_seg = self._current_segment
            if n_seg > 1:
                lines.append(f"  Segments:    {n_seg}")

            try:
                for seg in range(1, n_seg + 1):
                    label = f" (seg {seg})" if n_seg > 1 else ""
                    # Show FLAC if it exists (post-compression), otherwise WAV
                    for tag, channel in [("Mic audio", "mic"), ("Sys audio", "sys")]:
                        path = resolve_audio_path(session_dir, channel, seg)
                        if path is not None and path.exists():
                            sz = path.stat().st_size / (1024 * 1024)
                            lines.append(f"  {tag}{label}:  {path.name} ({sz:.1f} MB)")
            except (OSError, TypeError):
                pass

            transcript_path = self._session.transcript_path
            if transcript_path.exists():
                size_kb = transcript_path.stat().st_size / 1024
                lines.append(f"  Transcript:  {transcript_path} ({size_kb:.1f} KB)")

        if self._sys_capture is not None:
            if self._sys_capture.disk_write_failed:
                lines.append(
                    "  ⚠ System audio: writer reported a write failure — "
                    "check the .wav/.flac for this session."
                )
            elif self._sys_capture.frames_dropped > 0:
                lines.append(
                    f"  ⚠ System audio: {self._sys_capture.frames_dropped} "
                    "frame(s) were dropped during recording."
                )

        return "\n".join(lines)

    def _deferred_quit(self) -> None:
        if hasattr(self, "_discard_confirm_timer"):
            self._discard_confirm_timer.stop()
        # Exit TUI immediately — Phase 1 cleanup (flush audio, shutdown
        # executor, finalize session) runs in __main__.py's finally block
        # where the terminal is available for progress output.  The old code
        # called _stop_recording() here, which blocked the Textual event loop
        # and left the TUI painted on screen with "Shutting down…" forever
        # when a batch worker was slow to finish.
        self.exit()

    def _stop_recording(self) -> None:
        self.cleanup_after_exit(include_ui=True)

    def cleanup_after_exit(
        self, *, include_ui: bool = False, discard: bool = False
    ) -> None:
        with self._shutdown_lock:
            has_recording_state = self._current_state() in (
                AppState.RECORDING,
                AppState.PAUSED,
            )
            has_open_resources = (
                has_recording_state
                or self._audio_recorder is not None
                or self._session is not None
                or bool(self._batch_futures)
            )
            has_active_transcriber = (
                self._transcriber is not None and self._transcriber.is_ready
            )
            needs_cleanup = has_open_resources or has_active_transcriber
            if not needs_cleanup:
                return

            # Capture session reference before any step can clear _session.
            if self._session is not None:
                self._completed_session = self._session

            # When discarding, prevent in-flight batch callbacks from
            # writing to a session we're about to move.
            if discard:
                self._ignore_batch_results = True

            # Steps skipped when discarding (data we're about to throw away).
            skip_on_discard = frozenset(
                {"flush_audio", "session_metrics", "session_end_header"}
            )

            steps = [
                ("pause_timers", self._cleanup_pause_timers),
                ("stop_recorder", lambda: self._cleanup_stop_recorder(include_ui)),
                ("flush_audio", lambda: self._cleanup_flush_audio(include_ui)),
                ("clear_recorder", self._cleanup_clear_recorder),
                ("shutdown_executor", self._cleanup_shutdown_executor),
                (
                    "shutdown_transcriber",
                    lambda: self._cleanup_shutdown_transcriber(include_ui),
                ),
                ("session_metrics", self._cleanup_session_metrics),
                ("session_end_header", self._cleanup_session_end_header),
                (
                    "session_finalize",
                    lambda: self._cleanup_session_finalize(include_ui),
                ),
                ("reset_state", self._cleanup_reset_state),
            ]
            for name, step in steps:
                if discard and name in skip_on_discard:
                    continue
                try:
                    step()
                except Exception:
                    log.exception("Cleanup step %s failed", name)

    def post_exit_cleanup(self) -> None:
        """Phase 2 cleanup: compression and summarization. Runs after TUI exit.

        Delegates the shared compress -> diarize -> speaker review ->
        summarize -> review sequence to
        ``scarecrow.pipeline.run_post_session_pipeline``. The live-only
        pieces (audio compression, and the post-diarization
        ``prompt_for_speaker_review`` prompt) are passed as hooks — see
        ``scarecrow/pipeline.py``'s module docstring for the full fork
        rationale (this is fork (b): reprocess never runs speaker review).

        INV-5: this is the single point that releases the session's
        ``.active`` liveness marker (via ``session.release_active_marker()``
        in the ``finally``) — phase-1 ``finalize()`` deliberately leaves it
        in place so ``scripts/cleanup.py`` / ``scripts/report.py`` keep
        treating the session as live for the whole duration of this method,
        success or failure.

        Also applies any pending ``/mn`` rename (``session.finalize_rename()``)
        before the pipeline runs — writers are durably closed by now (phase-1
        ``_cleanup_stop_recorder`` already ran), so the directory move is
        safe, and it happens before ``release_active_marker()`` so external
        tools still see a live ``.active`` marker for the whole move (INV-5).
        Doing this first means compress/diarize/summarize/Obsidian all see
        the final, renamed directory.
        """
        session = self._completed_session
        if session is None:
            return
        try:
            session.finalize_rename()
            self._run_post_exit_pipeline(session)
        finally:
            session.release_active_marker()

    def _run_post_exit_pipeline(self, session: Session) -> None:
        """Body of ``post_exit_cleanup`` — see that method for the marker
        contract this relies on.
        """
        session_dir = session.session_dir
        n_segments = self._current_segment
        pipeline_t0 = time.monotonic()

        def _print_progress(msg: str) -> None:
            print(f"  {msg}", flush=True)

        def _compress() -> None:
            for seg in range(1, n_segments + 1):
                label = f" (seg {seg})" if n_segments > 1 else ""
                print(f"  Compressing audio{label}…", flush=True)
                try:
                    mic_wav = session.audio_path_for_segment(seg)
                    result = session.compress_audio_segment(seg)
                    if result is None:
                        # compress_audio_segment() renames an incomplete WAV
                        # to .partial before returning None, so the original
                        # mic_wav path no longer exists in that case — check
                        # for .partial too, or the warning silently vanishes
                        # (the Bug 1 failure mode: a cleanly-renamed session
                        # loses its raw-audio warning because the wav named
                        # here got moved out from under the .exists() check).
                        mic_partial = mic_wav.with_name(mic_wav.name + ".partial")
                        raw_name = (
                            mic_partial.name if mic_partial.exists() else mic_wav.name
                        )
                        print(
                            f"  ⚠ Audio compression failed{label} — raw recording "
                            f"preserved as {raw_name}",
                            flush=True,
                        )
                except Exception:
                    log.exception("Failed to compress audio segment %d", seg)

                if self._sys_audio_enabled:
                    print(f"  Compressing system audio{label}…", flush=True)
                    try:
                        sys_wav = session.audio_sys_path_for_segment(seg)
                        sys_result = session.compress_sys_audio_segment(seg)
                        if sys_result is None:
                            sys_partial = sys_wav.with_name(sys_wav.name + ".partial")
                            raw_name = (
                                sys_partial.name
                                if sys_partial.exists()
                                else sys_wav.name
                            )
                            print(
                                f"  ⚠ System-audio compression failed{label} — raw "
                                f"recording preserved as {raw_name}",
                                flush=True,
                            )
                    except Exception:
                        log.exception("Failed to compress sys audio segment %d", seg)

        def _diarize() -> tuple[bool, list[dict], float]:
            diar_t0 = time.monotonic()
            diar_events: list[dict] = []
            diar_ran = False
            try:
                from scarecrow.diarizer import (
                    _read_events as _diar_read_events,
                )
                from scarecrow.diarizer import (
                    diarize_session,
                )

                transcript_path = session_dir / "transcript.jsonl"
                if transcript_path.exists():
                    diar_events = _diar_read_events(transcript_path)
                    diar_ran = diarize_session(
                        session_dir,
                        n_segments,
                        diar_events,
                        sys_audio_enabled=self._sys_audio_enabled,
                        progress_callback=_print_progress,
                    )
            except Exception:
                log.exception("Diarization failed; summarizing without speaker labels")
                print(
                    "  ⚠ Diarization failed — summary will lack speaker labels "
                    "(details in debug.log).",
                    flush=True,
                )
            return diar_ran, diar_events, time.monotonic() - diar_t0

        def _speaker_review(diar_events: list[dict]) -> None:
            try:
                from scarecrow.speaker_review import prompt_for_speaker_review

                prompt_for_speaker_review(session_dir, n_segments, diar_events)
            except Exception:
                log.exception("Speaker review prompt failed; continuing")

        def _summarize() -> Path | None:
            try:
                from scarecrow.summarizer import summarize_session_segments

                return summarize_session_segments(
                    session_dir,
                    n_segments,
                    obsidian_dir=self._cfg.OBSIDIAN_VAULT_DIR,
                    progress_callback=_print_progress,
                )
            except Exception:
                log.exception("Failed to generate summary")
                print(
                    "  ⚠ Summary generation failed (details in debug.log) — "
                    "transcript and audio are intact.",
                    flush=True,
                )
                return None

        def _regenerate_summary(rounds: list[str] | None = None) -> Path | None:
            _print_progress("Applying targeted edits…")
            from scarecrow.summarizer import apply_targeted_edits

            regenerated = apply_targeted_edits(
                session_dir,
                rounds or [],
                obsidian_dir=self._cfg.OBSIDIAN_VAULT_DIR,
                progress_callback=_print_progress,
            )
            if regenerated:
                self._summary_path = regenerated
            return regenerated

        def _review(result: Path) -> Path | None:
            # Mirrors the old inline nested try/except: a failure here keeps
            # the already-generated summary (log only — no terminal print,
            # matching the pre-refactor "keeping generated summary" comment).
            try:
                from scarecrow.pipeline import run_summary_task_review

                updated, _manual_edit, _tasks_rewritten = run_summary_task_review(
                    session_dir,
                    result,
                    regenerate_fn=_regenerate_summary,
                    obsidian_dir=self._cfg.OBSIDIAN_VAULT_DIR,
                    progress_callback=_print_progress,
                    should_continue_review=None,  # single pass — fork (a)
                )
                return updated
            except Exception:
                log.exception("Post-summary review failed; keeping generated summary")
                return None

        from scarecrow.pipeline import run_post_session_pipeline

        post_result = run_post_session_pipeline(
            session_dir,
            progress_callback=_print_progress,
            compress_fn=_compress,
            skip_summary=self._skip_summary,
            diarize_fn=_diarize,
            speaker_review_hook=_speaker_review,
            summarize_fn=_summarize,
            review_fn=_review,
        )

        if post_result.skipped:
            return

        if post_result.summary_path:
            log.info("Summary: %s", post_result.summary_path)
            self._summary_path = post_result.summary_path

        pipeline_elapsed = time.monotonic() - pipeline_t0
        _print_progress(
            f"Post-processing complete — "
            f"diarize: {post_result.diar_elapsed:.1f}s, "
            f"summarize: {post_result.summ_elapsed:.1f}s, "
            f"total: {pipeline_elapsed:.1f}s"
        )

    def _cleanup_pause_timers(self) -> None:
        if hasattr(self, "_tick_timer"):
            self._tick_timer.pause()
        if hasattr(self, "_batch_timer"):
            self._batch_timer.pause()

    def _cleanup_stop_recorder(self, include_ui: bool) -> None:
        if self._audio_recorder is None:
            return
        try:
            self._audio_recorder.stop()
        except Exception as exc:
            log.exception("Failed to stop audio recorder")
            if include_ui:
                self._show_error(f"Could not stop audio recorder: {exc}")
        if self._sys_capture is not None:
            try:
                self._sys_capture.stop()
            except Exception:
                log.exception("Failed to stop system audio capture")
        if self._tap_handle is not None:
            try:
                from scarecrow.audio_tap import destroy_system_tap

                destroy_system_tap(self._tap_handle)
            except Exception:
                log.exception("Failed to destroy system audio tap")
            self._tap_handle = None

    def _cleanup_flush_audio(self, include_ui: bool) -> None:
        """Wait for in-flight batch workers and flush the final audio buffer.

        Catches BaseException so that KeyboardInterrupt during flush does not
        abort the remaining cleanup steps — the finally clause in the caller's
        loop still clears _audio_recorder via _cleanup_clear_recorder.
        """
        try:
            self._ignore_batch_results = True
            batch_workers_finished, captured = self._wait_for_batch_workers()
            for text, source, elapsed in captured:
                self._record_transcript(
                    text, elapsed, include_ui=include_ui, source=source
                )
            if batch_workers_finished:
                self._flush_final_batch(include_ui=include_ui)
            else:
                log.warning(
                    "Skipping final batch flush because a batch worker "
                    "is still running after shutdown timeout"
                )
                if include_ui:
                    self._show_error(
                        "Batch worker timed out during shutdown; "
                        "skipping final transcript flush."
                    )
        except BaseException as exc:
            if isinstance(exc, KeyboardInterrupt):
                log.warning("KeyboardInterrupt during batch flush; continuing cleanup")
            else:
                log.exception(
                    "Failed while flushing batch transcription during shutdown"
                )
            if include_ui and isinstance(exc, Exception):
                self._show_error(f"Could not flush final transcript batch: {exc}")

    def _cleanup_clear_recorder(self) -> None:
        self._audio_recorder = None
        self._sys_capture = None

    def _cleanup_shutdown_executor(self) -> None:
        if self._batch_executor is not None:
            # Cancel queued futures immediately, then give the running worker
            # a bounded grace period to finish.  The old code used
            # wait=True / cancel_futures=False which blocked indefinitely if
            # a batch transcription was stuck (e.g. long MLX Metal inference).
            # During final shutdown no new executor is created, so
            # wait=False after the grace period is safe.
            done = threading.Event()

            def _do_shutdown() -> None:
                self._batch_executor.shutdown(wait=True, cancel_futures=True)
                done.set()

            t = threading.Thread(target=_do_shutdown, daemon=True)
            t.start()
            if not done.wait(timeout=10):
                log.warning(
                    "Batch executor did not shut down within 10 s; "
                    "proceeding with cleanup"
                )
            self._batch_executor = None

    def _cleanup_shutdown_transcriber(self, include_ui: bool) -> None:
        if self._transcriber is None or not self._transcriber.is_ready:
            return
        try:
            self._transcriber.shutdown(timeout=5)
        except Exception as exc:
            log.exception("Failed to shut down transcriber")
            if include_ui:
                self._show_error(f"Could not shut down transcriber: {exc}")

    def _cleanup_session_metrics(self) -> None:
        if self._session is None:
            return
        self._session.append_event(
            {
                "type": "session_metrics",
                "elapsed": self._elapsed,
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "word_count": self._word_count,
            }
        )

    def _cleanup_session_end_header(self) -> None:
        if self._session is None:
            return
        self._session.write_end_header()

    def _cleanup_session_finalize(self, include_ui: bool) -> None:
        if self._session is None:
            return
        try:
            self._session.finalize()
        except Exception as exc:
            log.exception("Failed to finalize session")
            if include_ui:
                self._show_error(f"Could not finalize session: {exc}")
        finally:
            self._session = None

    def _cleanup_reset_state(self) -> None:
        try:
            self.state = AppState.IDLE
        except Exception:
            self._reactive_state = AppState.IDLE

    _MAX_CONSECUTIVE_FAILURES: ClassVar[int] = 3

    _NOTE_PREFIXES: ClassVar[dict[str, str]] = {
        "/task": "TASK",
        "/t": "TASK",
        "/context": "CONTEXT",
        "/c": "CONTEXT",
        "/speakers": "SPEAKERS",
        "/sp": "SPEAKERS",
    }

    _DEFAULT_NOTES_LABEL: ClassVar[str] = (
        "Notes  [dim]"
        "(/t task  /c context  /sp speakers  /mn name  /f flush  /help · Enter)"
        "[/dim]"
    )

    _SPEAKERS_HINT_EMPTY: ClassVar[str] = (
        "Speakers  [dim]"
        "mic:<your-name>  sys:<remote-name>[,<another>]   "
        'e.g.  mic:Dave sys:Mike,Justin   (quote spaces: sys:"Dr. Smith")'
        "[/dim]"
    )

    # Tags that support bare (no-arg) invocation as zero-content moment flags.
    # Bare /sp is handled separately (triggers diarization); only TASK and CONTEXT
    # get the marker-flag path.
    _BARE_MARKER_TAGS: ClassVar[frozenset[str]] = frozenset({"TASK", "CONTEXT"})

    def _submit_note(self) -> None:
        """Read the note input, write to overlay and transcript, then clear input."""
        try:
            input_widget = self.query_one("#note-input", Input)
        except NoMatches:
            return
        raw = input_widget.value.strip()
        if not raw:
            return

        # Parse optional prefix: /task, /t
        tag = "NOTE"
        bare_marker = False  # True when a tag prefix was typed with no body text
        for prefix, prefix_tag in self._NOTE_PREFIXES.items():
            if raw.lower().startswith(prefix + " "):
                tag = prefix_tag
                raw = raw[len(prefix) + 1 :].strip()
                break
            if raw.lower() == prefix:
                tag = prefix_tag
                raw = ""
                break

        if not raw:
            # Bare prefix with no text: only TASK and CONTEXT become zero-content
            # marker events.  Bare /sp triggers speaker recall: if a prior
            # same-class session is found, prefill the input with the recalled
            # hint string and write a dim confirmation line so the user can
            # review/edit before pressing Enter again to commit.  If no match
            # is found, fall through to a no-op (clear + return) — bare /sp has
            # never written a note on its own, so nothing is committed.
            if tag in self._BARE_MARKER_TAGS:
                bare_marker = True
            elif tag == "SPEAKERS":
                recalled = self._try_recall_speakers()
                if recalled is not None:
                    hint_str, prior_slug = recalled
                    input_widget.value = hint_str
                    msg = (
                        f"[dim italic]↻ recalled speakers from"
                        f" {prior_slug}[/dim italic]"
                    )
                    self._write_overlay(msg)
                    return
                # No match — no-op (clear + return). To diarize, the user
                # types /sp with explicit names; auto-detect diarization on an
                # existing session is available via the `reprocess` CLI.
                input_widget.value = ""
                return
            else:
                input_widget.value = ""
                return

        timestamp = datetime.now().strftime("%H:%M:%S")

        if bare_marker:
            # Zero-content marker: glanceable confirmation, no body text.
            styled_line = (
                f"[bold cyan]\u2691 [{tag}][/bold cyan]"
                f" [dim]{timestamp}[/dim]"
                " \u2014 [dim italic]moment flagged[/dim italic]"
            )
        else:
            escaped_raw = escape(raw)
            styled_line = (
                f"[bold cyan][{tag}][/bold cyan]"
                f" [dim]{timestamp}[/dim] \u2014 {escaped_raw}"
            )

        # _write_overlay suppresses NoMatches internally; the original
        # log.error("Note pane unavailable") is intentionally omitted here
        # because the helper handles both single and two_column modes.
        self._write_overlay(styled_line)
        # Show parsed confirmation for /speakers command
        if tag == "SPEAKERS":
            from scarecrow.diarizer import (
                format_speakers_confirmation,
                parse_speakers_note,
            )

            info = parse_speakers_note(raw)
            confirm = format_speakers_confirmation(info)
            self._write_overlay(f"  [dim italic]{confirm}[/dim italic]")

        if self._session is not None:
            self._session.append_event(
                {
                    "type": "note",
                    "tag": tag,
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                    "text": raw,
                }
            )

        self._note_counts[tag] = self._note_counts.get(tag, 0) + 1
        self._word_count += len(raw.split())
        self._sync_info_bar()
        self._update_context_display()
        input_widget.value = ""

    def _try_recall_speakers(self) -> tuple[str, str] | None:
        """Attempt to recall speaker hints from the most recent matching prior session.

        Delegates to :func:`scarecrow.speaker_recall.recall_speaker_hint`.
        Returns ``None`` when the current session has no class tag, no
        matching prior session exists, or the session state is unavailable.

        Returns:
            A ``(hint_string, prior_slug)`` tuple on success, or ``None``.
        """
        if self._session is None:
            return None
        from scarecrow.speaker_recall import recall_speaker_hint

        try:
            return recall_speaker_hint(
                self._cfg.DEFAULT_RECORDINGS_DIR,
                self._session.session_dir,
            )
        except Exception:
            log.exception("_try_recall_speakers: unexpected error")
            return None

    def _update_context_display(self) -> None:
        try:
            display = self.query_one("#context-display", Static)
        except NoMatches:
            return
        parts = []
        for label, key in [
            ("Tasks", "TASK"),
            ("Notes", "NOTE"),
            ("Context", "CONTEXT"),
            ("Speakers", "SPEAKERS"),
        ]:
            count = self._note_counts.get(key, 0)
            if count > 0:
                parts.append(f"{label}: {count}")
        if parts:
            display.update(" · ".join(parts))
            display.display = True
        else:
            display.update("")
            display.display = False

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "note-input":
            return
        raw = event.input.value.strip()
        lower = raw.lower()
        if lower in ("/help", "/h", "?"):
            self._show_help()
            return
        if lower in ("/flush", "/f"):
            self._handle_flush()
            return
        if lower.startswith("/mn ") or lower.startswith("/meeting "):
            self._handle_meeting_name(raw)
            return
        self._submit_note()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Update the notes label to mirror the current command being typed."""
        if event.input.id != "note-input":
            return
        with contextlib.suppress(NoMatches):
            label = self.query_one("#notes-label", Static)
            label.update(self._notes_label_for(event.value))

    def _notes_label_for(self, raw: str) -> str:
        """Build the contextual notes-label text for the current input value."""
        stripped = raw.strip()
        lower = stripped.lower()
        prefix: str | None = None
        if lower == "/sp" or lower == "/speakers":
            prefix = lower
            args = ""
        elif lower.startswith("/sp ") or lower.startswith("/speakers "):
            prefix = "/speakers" if lower.startswith("/speakers ") else "/sp"
            args = stripped[len(prefix) + 1 :].strip()
        else:
            return self._DEFAULT_NOTES_LABEL

        if not args:
            return self._SPEAKERS_HINT_EMPTY

        from scarecrow.diarizer import parse_speakers_note

        info = parse_speakers_note(args)
        parts: list[str] = []
        if info.mic_speakers:
            parts.append(f"mic: {', '.join(info.mic_speakers)}")
        if info.sys_speakers:
            parts.append(f"sys: {', '.join(info.sys_speakers)}")
        if not parts:
            return self._SPEAKERS_HINT_EMPTY
        joined = "   ".join(parts)
        return f"Speakers  [dim](preview)[/dim]  [green]{joined}[/green]"

    def on_resize(self, event: Resize) -> None:
        """Re-render grid + overlay on viewport change.

        Rich's Static caches its render result and does not re-measure on
        container resize.  Without this handler, the Rich Table's column ratios
        would stay at their last-rendered width, leaving the layout misaligned
        after a terminal resize.
        """
        del event
        self._refresh_grid()
        with contextlib.suppress(NoMatches):
            self.query_one("#overlay-content", Static).update(
                Group(*self._overlay_lines) if self._overlay_lines else ""
            )

    def on_unmount(self) -> None:
        if self._batch_executor is not None:
            self._batch_executor.shutdown(wait=False, cancel_futures=True)
            self._batch_executor = None
