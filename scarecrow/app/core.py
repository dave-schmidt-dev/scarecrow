"""
InfoBar and ContextMenuScreen widgets, and ScarecrowApp composed from the mixins:
BINDINGS/CSS/reactive class attributes, init, the compose lifecycle, info-bar sync, and
context-menu push.
"""

from __future__ import annotations

import contextlib
import threading
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.events import Click
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.widgets import Footer, Input, OptionList, Static
from textual.widgets.option_list import Option

from scarecrow import app as _app_facade
from scarecrow import (
    audio_plane,
    capture,
    config,
    devices,
)
from scarecrow.aec_capture import FarFrameSinkHolder
from scarecrow.aec_recovery import AECRecoveryPolicy
from scarecrow.batching import BatchCoordinatorBindings
from scarecrow.capture_executor import CaptureExecutor
from scarecrow.capture_factories import CaptureFactories
from scarecrow.config import Config
from scarecrow.native_runtime import (
    RuntimeCoordinator,
    TUIDecisionAdapter,
)
from scarecrow.two_column_view import TwoColumnView

from .admission import AdmissionMixin
from .controls import ControlsMixin
from .display import DisplayMixin
from .exit_flow import ExitFlowMixin
from .notes import NotesMixin
from .overlay_help import OverlayHelpMixin
from .runtime_bridge import RuntimeBridgeMixin
from .runtime_glue import (
    _runtime_event_sink,
    _runtime_ui_dispatch,
)
from .runtime_workers import RuntimeWorkersMixin
from .state import (
    _STATE_STYLE,
    BATCH_INTERVAL_SECONDS,
    AppState,
    _format_elapsed,
)

if TYPE_CHECKING:
    from scarecrow.session import Session
    from scarecrow.transcriber import Transcriber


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

        text.append(_format_elapsed(self.elapsed), style="bold")
        text.append("  ")

        # Drop word count and batch countdown on narrow terminals
        if width >= 60:
            text.append(f"{self.word_count}", style="bold")
            text.append(" words", style="dim")
            text.append("  ")

        if self.state in (AppState.RECORDING, AppState.PAUSED) and width >= 50:
            text.append("[", style="dim")
            text.append("buf ", style="dim")
            text.append(f"{self.batch_countdown}s", style="bold")
            text.append("]", style="dim")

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
            text.append("[", style="dim")
            text.append("daemon busy ", style="yellow")
            text.append(f"x{self.daemon_busy_count}", style="bold yellow")
            text.append("]", style="dim")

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
            app: _app_facade.ScarecrowApp = self.app  # type: ignore[assignment]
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
        app: _app_facade.ScarecrowApp = self.app  # type: ignore[assignment]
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

        app: _app_facade.ScarecrowApp = self.app  # type: ignore[assignment]
        # Prefer the explicitly tracked device ID (set after each switch).
        # Fall back to the recorder's opened device, then the system default.
        active_id: int | None = app._mic_device_id
        if active_id is None and app._runtime_capture.resource_view.mic is not None:
            active_id = app._runtime_capture.resource_view.mic._opened_device_id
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


class ScarecrowApp(
    AdmissionMixin,
    DisplayMixin,
    OverlayHelpMixin,
    ControlsMixin,
    RuntimeWorkersMixin,
    ExitFlowMixin,
    NotesMixin,
    RuntimeBridgeMixin,
    App[None],
):
    """Always-recording TUI with realtime and batch transcription."""

    TITLE = "Scarecrow"
    CSS_PATH = "../app.tcss"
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

    # App-level (not per-session) sentinel written by on_unmount() when batch
    # transcription work is still in flight at shutdown — Textual has already
    # torn down the widget tree by the time on_unmount runs (App._shutdown()
    # calls _close_all() before dispatching Unmount), so there is no reachable
    # UI to notify synchronously. Living at DEFAULT_RECORDINGS_DIR rather than
    # inside the live session directory (cf. Session.active_marker_path's
    # ``.active`` convention) because the live session can already be None by
    # the time on_unmount runs (see cleanup_after_exit, which sets
    # teardown clears it), and the count is app-level, not tied to one
    # session. on_mount() reads and clears it on the next launch.
    _PENDING_BATCH_MARKER_NAME: ClassVar[str] = ".pending_batch"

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
        mic_tap_handle: object | None = None,
        session_dir_name: str | None = None,
        debug: bool = False,
        factories: CaptureFactories | None = None,
    ) -> None:
        super().__init__()
        self._cfg = cfg or config.config
        self._factories = factories or CaptureFactories.for_app()
        self._use_default_factory_split = factories is None
        # Launch-time directory basename advertised by __main__'s startup
        # banner, threaded in so the created session dir matches it exactly
        # (single source of truth). None → Session stamps its own creation
        # time (unchanged behavior for tests / direct construction).
        self._session_dir_name: str | None = session_dir_name
        # --debug launch flag retained for diagnostic logging.
        self._debug: bool = debug
        # Signal-level AEC (Stage C) — cleaned-mic capture singleton. When
        # alive it becomes the STT mic source; on any failure STT falls back
        # to the raw recorder (INV-4). Constructed in _start_recording.
        # Monotonic timestamp of the last (re)start of the current
        # _aec_capture instance (initial start, tier-1 restart_stream, or a
        # tier-2 AEC-instance replacement) -- lets _recover_aec_if_dead's
        # cold-start grace
        # apply to THIS instance's own warm-up window, not just the overall
        # session's _elapsed. Set in _start_recording and every place a fresh
        # _aec_capture is installed.
        self._aec_started_at: float = 0.0
        # Shared decision state. The app owns only TUI effects such as stream
        # construction, raw-mic routing, and user-visible status.
        self._aec_policy = AECRecoveryPolicy()
        # Diagnostic (#25, 2026-07-24): remember which mic source
        # ``_stt_mic_source`` last resolved to so it can log a DEBUG line only
        # when the routing FLIPS (aec<->raw), not every VAD tick. Lets a
        # ``--debug`` capture show exactly when STT hands off to the raw
        # fallback after an AEC give-up, and each capture's liveness at that
        # instant — the evidence the 17-19-32 log lacked.
        self._stt_source_kind: str | None = None
        # PM-3 flush-on-handoff (2026-08-01 bugfix): set for exactly one
        # ``_discard_raw_if_aec_alive`` tick when ``_stt_mic_source`` flips
        # raw->aec, so the raw buffer's un-submitted fallback-window audio
        # is flushed through the normal mic submit path instead of being
        # silently dropped. See ``_discard_raw_if_aec_alive`` docstring.
        self._pending_raw_flush: bool = False
        self._sys_audio_enabled = sys_audio
        self._transcriber: Transcriber | None = transcriber
        # Shared headless owner seam.  The TUI retains its proven capture/AEC
        # construction behind an injected adapter; the coordinator owns
        # lifecycle transitions and the native bridge consumes the same API.
        self._runtime_capture = CaptureExecutor(
            start=lambda payload: capture._start_recording_callback(self, payload),
            pause=lambda: self._action_pause_impl(),
            resume=lambda: self._action_pause_impl(),
            stop=lambda: capture._stop_recording_impl(self),
            discard=lambda: capture._discard_recording_impl(self),
            append_annotation=self._runtime_append_annotation,
            force_flush=self._runtime_force_flush,
            set_muted=self._runtime_set_muted,
            set_gain=self._runtime_set_gain,
            input_devices=self._runtime_input_devices,
            switch_input=self._runtime_switch_input,
            operation_dispatcher=lambda callback: _runtime_ui_dispatch(self, callback),
            aggregate=FarFrameSinkHolder(required=self._sys_audio_enabled),
            mic_tap=mic_tap_handle,
        )
        self._runtime_owner = RuntimeCoordinator(
            capture=self._runtime_capture,
            owner_id="tui",
            decision_adapter=TUIDecisionAdapter(),
            event_sink=lambda event: _runtime_event_sink(event),
        )
        self._status_message: str = ""
        self._status_is_error = False
        self._daemon_busy_count = 0
        self._session_name: str = ""
        self._shutdown_summary = ""
        self._summary_path: Path | None = None
        # OrderedDict (used as an ordered set) so eviction below drops the
        # oldest-inserted key first, not an arbitrary one.
        self._recorded_keys: OrderedDict[tuple[str, int, str], None] = OrderedDict()
        self._shutdown_lock = threading.RLock()
        # A.1a generation/epoch guard: bumped at every _run_teardown_off_loop
        # dispatch site and at quit intent (action_quit/action_quick_quit,
        # the instant the 0.3s teardown timer is armed). Each dispatched
        # worker snapshots this value at dispatch time; its _done/_err
        # install only proceeds if the snapshot still matches when the
        # callback runs on the loop — otherwise the late/superseded result
        # is a no-op (no join handle exists on _run_teardown_off_loop, so
        # this generation check is the only guard against installing a
        # stale rebuilt resource after state has moved on).
        self._lifecycle_epoch = 0
        self._note_counts: dict[str, int] = {"TASK": 0, "NOTE": 0, "CONTEXT": 0}
        self._recording_start_time: float | None = None
        self._disk_warn_shown: bool = False
        self._session_disk_warn_shown: bool = False
        self._sys_disk_warn_shown: bool = False
        self._sys_drop_warn_shown: bool = False
        self._mic_recorder_missing: bool = False
        self._last_divider_elapsed: int = -self._cfg.DIVIDER_INTERVAL
        # Per-source mute state
        self._mic_muted: bool = mic_muted
        self._sys_muted: bool = sys_muted
        # Batch-transcription coordination (executor, futures, echo
        # suppression, circuit breaker) — extracted to BatchCoordinator
        # (Phase 3). See scarecrow/batching.py.
        self._batch = self._factories.batch_factory(
            BatchCoordinatorBindings(
                transcriber=self._transcriber,
                on_transcript=self._record_transcript,
                on_warning=self._warn_transcript,
                on_error=self._show_error,
                post_to_ui=self._post_to_ui,
                cfg=self._cfg,
                mic_muted=lambda: self._mic_muted,
                sys_muted=lambda: self._sys_muted,
                rotation_guard=lambda: self._capture_busy,
                on_status=self._set_status,
            )
        )

        # Gain preset state
        self._vad_sensitivity: str = "normal"
        self._sys_vad_sensitivity: str = "normal"
        # Auto-segmentation state
        self._current_segment: int = 1
        self._capture_busy: bool = False
        self._rotation_poll_count: int = 0
        self._sys_device_id: int | None = None
        # MicTapHandle from audio_tap.py, pre-created in __main__ (before any
        # sounddevice stream opens) so EchoCancelledCapture.start() doesn't
        # have to build it itself mid-_start_recording, after the raw mic
        # stream already exists. Consumed (set to None) the first
        # time _start_recording constructs an EchoCancelledCapture — it's a
        # one-shot handle for THIS process's first session only. Topology/device
        # refreshes pass a newly pre-built handle; tier-2 recovery transfers
        # the existing live handle instead of creating another aggregate.
        initial_tee_rate = (
            getattr(mic_tap_handle, "sample_rate", None)
            if mic_tap_handle is not None
            else None
        )
        self._tee_sample_rate: int | None = (
            int(initial_tee_rate) if initial_tee_rate is not None else None
        )
        self._mic_device_id: int | None = None  # tracks active mic device for menu
        # CoreAudio device count at the last PortAudio (re)sync. CoreAudio is
        # always live; PortAudio caches its list at init, so a change here means
        # PortAudio is stale (e.g. a Bluetooth unplug). Drives menu refresh.
        self._ca_device_count: int | None = None
        # Self-excluded UID set of the CoreAudio devices at the last (re)sync,
        # paired with _ca_device_count. Detects a same-COUNT UID SWAP that the
        # count check alone misses. The app's OWN mic+tap aggregate UID is
        # excluded from this set (it's re-minted on every rebuild) so self-churn
        # never reads as an external device swap (CR-1). Advanced together with
        # _ca_device_count at every write-site (bootstrap, success, snapshot).
        self._ca_device_uids: frozenset[str] | None = None
        # Quit-flow state
        self._skip_summary: bool = False
        self._discard_mode: bool = False
        self._completed_session: Session | None = None
        self._awaiting_discard_confirm: bool = False
        # Two-column live-TUI state.
        self._view = TwoColumnView(bucket_seconds=self._cfg.TWO_COLUMN_BUCKET_SECONDS)
        self._overlay_lines: list[Text] = []
        self._last_overlay_key: tuple[str, str] | None = None
        self._last_overlay_count: int = 0
        # Grid re-pin poll state (see _repin_grid_after_overlay_reflow).
        self._grid_repin_pending: bool = False
        self._grid_repin_ticks: int = 0
        self._grid_repin_last_max: float = -1.0

        # Far-sink tee wiring, aggregate gap accounting, and device-topology
        # identity (Phase 7.1 extraction — see scarecrow/audio_plane.py).
        # Constructed AFTER _sys_audio_enabled and the executor-owned holder, the only
        # two bindings captured by value; every capture/handle slot below is a
        # provider because each is reassigned by recovery, rotation, and
        # device-switch paths.
        self._plane = audio_plane.AudioPlane(
            audio_plane.AudioPlaneBindings(
                sys_audio_enabled=self._sys_audio_enabled,
                far_sink_holder=self._runtime_capture.resource_view.aggregate,
                session=lambda: self._runtime_capture.resource_view.session,
                elapsed=lambda: self._elapsed,
                aec_capture=lambda: self._runtime_capture.resource_view.aec,
                sys_capture=lambda: self._runtime_capture.resource_view.system,
                audio_recorder=lambda: self._runtime_capture.resource_view.mic,
                mic_tap_handle=lambda: self._runtime_capture.resource_view.mic_tap,
                on_warning=self._warn_transcript,
                on_error=self._show_error,
                on_status=self._set_status,
                run_teardown_off_loop=self._run_teardown_off_loop,
            )
        )

    _BANNER = (
        "[dim]"
        "        🎩\n"
        "       (°_°)\n"
        "    ──── | ────🎤\n"
        "        | |\n"
        "     Scarecrow v1.5[/dim]"
    )

    def compose(self) -> ComposeResult:
        yield InfoBar(id="info-bar")
        model_label = self._cfg.PARAKEET_MODEL.split("/")[-1]
        yield Static(
            f"Transcript  [dim]({model_label} · VAD)[/dim]",
            classes="pane-label",
        )
        yield VerticalScroll(Static(id="grid"), id="grid-scroll")
        yield VerticalScroll(Static(id="overlay-content"), id="overlay")
        yield Static("Starting…", id="notes-label", classes="pane-label")
        yield Input(placeholder="Type a note...", id="note-input")
        yield Footer()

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
            self._runtime_capture.resource_view.mic.peak_level
            if self._runtime_capture.resource_view.mic
            else 0.0
        )
        bar.sys_peak_level = (
            self._runtime_capture.resource_view.system.rms_level
            if self._runtime_capture.resource_view.system
            else 0.0
        )
        bar.has_sys_audio = self._runtime_capture.resource_view.system is not None
        bar.mic_muted = self._mic_muted
        bar.sys_muted = self._sys_muted
        bar.daemon_busy_count = self._daemon_busy_count

    _DEVICE_LOSS_THRESHOLD: ClassVar[float] = 3.0  # seconds without callback
    # Capture instances and reopened streams need their own warm-up window.
    # This is intentionally separate from the device-loss threshold: a
    # mid-session rebuild must not be judged by the age of the overall session.
    # The duration remains hardware-tunable; this change fixes the clock it is
    # measured against.
    _WARMUP_GRACE: ClassVar[float] = 10.0  # seconds
    # #37 fast-detect: a raw-mic stream whose pointer is still VALID
    # (is_stream_active True, is_stream_dead False) can silently cease
    # delivering callbacks (device wedged / driver stall) without ever
    # raising. Previously that case was only caught by the slow
    # _DEVICE_LOSS_THRESHOLD path above. This is a SEPARATE, strictly
    # SHORTER threshold so the valid-pointer cessation case is classified
    # faster — strictly LESS THAN _DEVICE_LOSS_THRESHOLD and distinct from
    # it (a normal, healthy callback gap must not be misclassified as
    # cessation). Placeholder value: ⚙️ D-confirmed (hardware latency
    # tuning against real devices/BT mics). Hermetic tests here verify
    # only the CLASSIFICATION logic (does the state machine pick the
    # right branch), not that 1.0s is the correct real-world value.
    _CALLBACK_STALL_THRESHOLD: ClassVar[float] = 1.0  # seconds without callback
    # Deliberately >> _DEVICE_LOSS_THRESHOLD: tier 2 replaces the AEC
    # instance off-loop and must not retry on tier 1's fast cadence.
    _AEC_FULL_REBUILD_BACKOFF: ClassVar[float] = 30.0  # seconds
    # Give-up backstop: after this many consecutive tier-2 replacements that
    # never reach a confirmed-alive capture, _recover_aec_if_dead stops attempting
    # recovery for the rest of the session instead of retrying the replacement
    # every _AEC_FULL_REBUILD_BACKOFF seconds indefinitely.
    _AEC_MAX_REBUILD_ATTEMPTS: ClassVar[int] = 3
    # Flap-aware give-up (2026-07-23 BT-output-switch storm). After a
    # Bluetooth output-route switch, aggregate-backed AEC recovery was
    # observed to briefly succeed (real callbacks resume) then die again every
    # few seconds, forever — a restart ping-pong on the shared aggregate (the
    # raw mic, a plain device,
    # unaffected). The give-up counters above reset on ANY confirmed-alive
    # tick, so a flap reset them every cycle and NEVER reached the cap: the
    # storm had no natural end. Fix: only reset a give-up counter after the
    # capture has been *continuously* confirmed-alive for this long. A brief
    # blip (a flap) never matures the clock, so repeated flapping still climbs
    # to the cap and degrades cleanly; a genuine recovery trivially sustains
    # it. Comfortably longer than a flap's brief-alive window (bounded by the
    # ~2-4s cross-restart cadence).
    _RECOVERY_STABLE_SECONDS: ClassVar[float] = 8.0
    # Give-up cap for _recover_aec_if_dead's TIER 1 (mirrors
    # _AEC_MAX_REBUILD_ATTEMPTS for tier 2, which the flap never reaches).
    # After this many tier-1 restarts that each briefly revive the capture but
    # never let it stay alive _RECOVERY_STABLE_SECONDS, recovery is abandoned
    # for the session — the raw mic is the stable fallback.
    _AEC_MAX_RECOVERY_ATTEMPTS: ClassVar[int] = 3
    OVERLAY_MAX_LINES: ClassVar[int] = (
        30  # internal cap; CSS max-height bounds visible rows
    )

    _SCROLL_FOLLOW_TOLERANCE: ClassVar[float] = 3.0
    # Grid re-pin poll bounds (see _repin_grid_after_overlay_reflow). The
    # overlay's height:auto reflow can settle a variable number of refresh
    # ticks after an overlay write, so a fixed defer count would just narrow
    # the race window (Fix 2's failure mode) rather than close it. Re-pin on
    # each refresh until max_scroll_y stops growing. MIN guards against a
    # pre-layout stale read that momentarily looks settled; MAX bounds the
    # chain so a pathological layout can never loop forever.
    _GRID_REPIN_MIN_TICKS: ClassVar[int] = 3
    _GRID_REPIN_MAX_TICKS: ClassVar[int] = 8

    _ROTATION_POLL_LIMIT: ClassVar[int] = 100  # 10s at 0.1s intervals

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
        devices._sync_audio_devices_if_stale(self, on_refreshed=_open_menu)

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
