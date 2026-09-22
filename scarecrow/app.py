"""Textual TUI application for Scarecrow."""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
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

from scarecrow import (
    audio_plane,
    capture,
    capture_aec,
    capture_factories,
    capture_rotation,
    config,
    devices,
    pipeline,
    shutdown,
)
from scarecrow.aec_capture import FarFrameSinkHolder
from scarecrow.aec_recovery import AECRecoveryPolicy
from scarecrow.batching import BatchCoordinatorBindings
from scarecrow.capture_executor import CaptureExecutor
from scarecrow.capture_factories import CaptureFactories
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.config import Config
from scarecrow.native_runtime import (
    CommandName,
    RuntimeCommand,
    RuntimeCoordinator,
    RuntimeEvent,
    RuntimeState,
    TUIDecisionAdapter,
)
from scarecrow.session import (
    PHASE_COMPRESS,
    PHASE_DIARIZE,
    PHASE_REVIEW,
    PHASE_SUMMARIZE,
)
from scarecrow.transcriber import TranscriberBindings
from scarecrow.two_column_view import TwoColumnView

if TYPE_CHECKING:
    from scarecrow.aec_capture import EchoCancelledCapture
    from scarecrow.recorder import AudioRecorder
    from scarecrow.session import Session
    from scarecrow.transcriber import Transcriber

log = logging.getLogger(__name__)


def _runtime_event_sink(event: RuntimeEvent) -> None:
    """Log shared-owner warnings without touching Textual off-loop."""
    if event.name.value in {"warning", "error"}:
        log.warning("runtime %s: %s", event.name.value, event.payload)


def _runtime_ui_dispatch(app, callback: Callable[[], object]) -> object:
    """Run a lifecycle-admitted TUI effect on Textual's event loop."""
    loop = getattr(app, "_loop", None)
    owner_thread = getattr(app, "_thread_id", None)
    if loop is None or owner_thread == threading.get_ident():
        return callback()
    return app.call_from_thread(callback)


def _schedule_grid_repin(app) -> None:
    """Re-pin the transcript grid after overlay layout settles."""
    if app._grid_repin_pending:
        return
    app._grid_repin_pending = True
    app._grid_repin_ticks = 0
    app._grid_repin_last_max = -1.0
    app.call_after_refresh(lambda: _repin_grid_after_overlay_reflow(app))


def _repin_grid_after_overlay_reflow(app) -> None:
    app._grid_repin_ticks += 1
    try:
        scroll = app.query_one("#grid-scroll", VerticalScroll)
    except NoMatches:
        app._grid_repin_pending = False
        return
    current_max = scroll.max_scroll_y
    app._refresh_grid(force_follow=True)
    settled = (
        app._grid_repin_ticks >= app._GRID_REPIN_MIN_TICKS
        and current_max <= app._grid_repin_last_max
    )
    if settled or app._grid_repin_ticks >= app._GRID_REPIN_MAX_TICKS:
        app._grid_repin_pending = False
        return
    app._grid_repin_last_max = current_max
    app.call_after_refresh(lambda: _repin_grid_after_overlay_reflow(app))


BATCH_INTERVAL_SECONDS = config.BATCH_INTERVAL
RICHLOG_MAX_LINES = 500


class AppState(Enum):
    IDLE = auto()
    RECORDING = auto()
    PAUSED = auto()


_STATE_STYLE: dict[AppState, tuple[str, str, str]] = {
    AppState.IDLE: ("IDLE", "dim", ""),
    AppState.RECORDING: ("REC", "bold white on dark_red", "\U0001f3a4"),
    AppState.PAUSED: ("PAUSED", "bold black on yellow", ""),
}


def _format_elapsed(elapsed: int) -> str:
    """Format elapsed seconds as zero-padded ``HH:MM:SS``."""
    h = elapsed // 3600
    m = (elapsed % 3600) // 60
    s = elapsed % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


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

    def on_mount(self) -> None:
        # Read/clear before _start_recording() creates *this* run's session,
        # so a prior run's pending-batch marker is reported even if this
        # run's preflight check fails below.
        shutdown._check_pending_batch_marker(self)
        self._check_interrupted_sessions()
        self._tick_timer = self.set_interval(1, self._tick, pause=True)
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

    def _check_interrupted_sessions(self) -> None:
        return pipeline._check_interrupted_sessions(self)

    def _preflight_check(self) -> bool:
        return capture._preflight_check(self)

    def _tick(self) -> None:
        if self._recording_start_time is not None:
            self._elapsed = int(time.monotonic() - self._recording_start_time)
        capture._check_recorder_warnings(self)
        devices._check_device_loss(self)
        capture_aec.recover_aec_if_dead(self)
        if self.state is AppState.RECORDING:
            capture._check_segment_boundary(self)
        self._sync_info_bar()

    def _refresh_grid(self, *, force_follow: bool = False) -> None:
        cap = RICHLOG_MAX_LINES // 4
        if self._view.bucket_count > cap:
            self._view.prune_oldest(cap)
        was_at_bottom = True
        try:
            scroll = self.query_one("#grid-scroll", VerticalScroll)
            if not force_follow:
                was_at_bottom = (
                    scroll.max_scroll_y - scroll.scroll_y
                    <= self._SCROLL_FOLLOW_TOLERANCE
                )
        except NoMatches:
            scroll = None
        with contextlib.suppress(NoMatches):
            self.query_one("#grid", Static).update(self._view.render())
        if (force_follow or was_at_bottom) and scroll is not None:
            scroll.scroll_end(animate=False)

    def _emit_banner(self, text: str, *, elapsed: int | None = None) -> None:
        self._view.add_banner(
            text, elapsed=self._elapsed if elapsed is None else elapsed
        )
        self._refresh_grid()

    def _rotate_segment(self) -> None:
        return capture_rotation.rotate_segment(self)

    def _clear_overlay(self) -> None:
        self._overlay_lines.clear()
        self._last_overlay_key = None
        self._last_overlay_count = 0
        with contextlib.suppress(NoMatches):
            self.query_one("#overlay-content", Static).update("")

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

    def _warn_transcript(self, message: str, *, dedup_key: str | None = None) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self._write_overlay(
            f"[bold yellow][WARNING][/bold yellow] [dim]{timestamp}[/dim] — {message}",
            source_label="warn",
            dedup_key=dedup_key,
        )
        if self._runtime_capture.resource_view.session is not None:
            self._runtime_capture.resource_view.session.append_event(
                {
                    "type": "warning",
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                    "text": message,
                }
            )

    def _record_transcript(
        self,
        text: str,
        batch_elapsed: int | None = None,
        *,
        include_ui: bool = True,
        source: str = "mic",
    ) -> None:
        elapsed = batch_elapsed if batch_elapsed is not None else self._elapsed
        key = (source, elapsed, text)
        if key in self._recorded_keys:
            return
        if len(self._recorded_keys) >= 200:
            self._recorded_keys.popitem(last=False)
        self._recorded_keys[key] = None
        show_divider = (
            elapsed - self._last_divider_elapsed >= self._cfg.DIVIDER_INTERVAL
        )
        divider = None
        if show_divider and self._runtime_capture.resource_view.session is not None:
            divider = self._transcript_divider(
                elapsed, self._runtime_capture.resource_view.session.transcript_path
            )
            self._last_divider_elapsed = elapsed
        if include_ui:
            self._view.add_transcript(
                text, source=source, elapsed=elapsed, show_divider=show_divider
            )
            self._refresh_grid()
        if self._runtime_capture.resource_view.session is not None:
            if divider is not None:
                self._runtime_capture.resource_view.session.append_event(
                    {
                        "type": "divider",
                        "elapsed": elapsed,
                        "timestamp": datetime.now().isoformat(timespec="seconds"),
                    }
                )
            self._runtime_capture.resource_view.session.append_event(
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

    def _append_transcript(self, text: str, batch_elapsed: int | None = None) -> None:
        self._record_transcript(text, batch_elapsed)

    def _write_pause_marker(self) -> None:
        self._emit_banner("Recording paused")
        if self._runtime_capture.resource_view.session is not None:
            self._runtime_capture.resource_view.session.append_event(
                {
                    "type": "pause",
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

    def _write_resume_marker(self) -> None:
        self._emit_banner("Recording resumed")
        if self._runtime_capture.resource_view.session is not None:
            self._runtime_capture.resource_view.session.append_event(
                {
                    "type": "resume",
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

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

    def _write_overlay(
        self,
        content: str | Text,
        *,
        style: str | None = None,
        source_label: str | None = None,
        dedup_key: str | None = None,
    ) -> None:
        """Append a line to the overlay panel (help, warnings, errors, banner art).

        Appends to self._overlay_lines and re-renders the #overlay-content Static.

        Strings are interpreted as Rich markup via Text.from_markup so existing
        callers passing ``[dim]...[/dim]`` etc. keep working.

        ``source_label`` (e.g. ``"warn"``, ``"error"``, ``"note:{tag}"``) opts a
        caller into Fix 1's dedup: consecutive lines sharing the same label and
        message body coalesce into one line with a ``(×N)`` suffix instead of
        repeating. Callers that omit it (banner art, help text, etc.) are never
        deduped.

        Also implements Fix 2: the grid's ``max_scroll_y`` only grows once the
        overlay's own reflow completes, so the pre-write follow state is
        snapshotted here and restored via a post-refresh ``force_follow`` call
        rather than trusting a same-tick recomputation.
        """
        try:
            grid_scroll = self.query_one("#grid-scroll", VerticalScroll)
            was_following = (
                grid_scroll.max_scroll_y - grid_scroll.scroll_y
            ) <= self._SCROLL_FOLLOW_TOLERANCE
        except NoMatches:
            was_following = False

        if isinstance(content, str):
            rendered: Text = Text.from_markup(content)
        else:
            rendered = content
        if style:
            rendered.stylize(style)

        if source_label is None:
            self._overlay_lines.append(rendered)
            self._last_overlay_key = None
            self._last_overlay_count = 0
        else:
            if dedup_key is not None:
                # Coalesce on a stable category key so consecutive warnings of the
                # same kind fold into one (×N) line even when their message text
                # varies (e.g. the "~X.Xs" drop duration). The exact per-event
                # message is still recorded separately in the session JSONL.
                key = (source_label, dedup_key)
            else:
                plain = rendered.plain
                if source_label != "error" and " — " in plain:
                    body = plain.split(" — ", 1)[1]
                else:
                    body = plain
                key = (source_label, body)
            if key == self._last_overlay_key:
                self._last_overlay_count += 1
                rendered.append(f" (×{self._last_overlay_count})")
                self._overlay_lines[-1] = rendered
            else:
                self._overlay_lines.append(rendered)
                self._last_overlay_key = key
                self._last_overlay_count = 1

        if len(self._overlay_lines) > self.OVERLAY_MAX_LINES:
            self._overlay_lines = self._overlay_lines[-self.OVERLAY_MAX_LINES :]
        with contextlib.suppress(NoMatches):
            self.query_one("#overlay-content", Static).update(
                Group(*self._overlay_lines)
            )
        with contextlib.suppress(NoMatches):
            self.query_one("#overlay", VerticalScroll).scroll_end(animate=False)

        # Re-pin the grid to bottom once the overlay's reflow settles. Scheduling
        # (call_after_refresh) touches no DOM and cannot raise NoMatches; the
        # poll method guards its own query_one, so no contextlib.suppress here.
        if was_following:
            _schedule_grid_repin(self)

    _ROTATION_POLL_LIMIT: ClassVar[int] = 100  # 10s at 0.1s intervals

    def _warmup_threshold(self, started_at: float, now: float) -> float:
        """Return the liveness threshold for one capture instance.

        The grace is measured from the capture or stream's own start time,
        not from session elapsed time. A session can be old while a replacement
        recorder, sys capture, or AEC stream is brand new; using the session
        clock would let the watchdog restart that replacement before it has a
        fair chance to deliver its first callback. A zero sentinel is treated
        as old, preserving the safe failure mode for an unstarted object.
        """
        if now - started_at < self._WARMUP_GRACE:
            return self._WARMUP_GRACE
        return self._DEVICE_LOSS_THRESHOLD

    def _stamp_aec_started(self, reason: str, at: float | None = None) -> None:
        return capture_aec.stamp_aec_started(self, reason, at)

    def _handle_flush(self) -> None:
        """Force-flush the audio buffer immediately."""
        with contextlib.suppress(NoMatches):
            self.query_one("#note-input", Input).value = ""
        if self.state is not AppState.RECORDING:
            return
        if self._runtime_capture.resource_view.mic is None or self._transcriber is None:
            return
        if self._capture_busy:
            # A teardown worker (device switch, rotation,
            # device-refresh, discard-quit) owns the recorders right now —
            # draining here would race its blocking .stop()/rebuild (INV-3).
            log.info("Flush skipped — teardown in progress")
            self._set_status("Flush skipped — rotation in progress")
            return

        # Submit sys first so its text lands in the echo filter before mic drains.
        # The single-worker FIFO executor preserves sys-before-mic ordering.
        # Check busy BEFORE draining so the buffer is not lost if the slot is taken.
        self._batch.boundary_drain(
            self._stt_mic_source(),
            self._runtime_capture.resource_view.system,
            self._elapsed,
            check_busy=True,
        )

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

        if self._runtime_capture.resource_view.session is None:
            self._set_status("No active session to rename.", error=True)
            return

        try:
            # In-memory only — never move the live session directory while
            # a writer may still be appending to it (INV-5). The actual
            # move is deferred to finalize_rename(), called once recording
            # has durably stopped (see ScarecrowApp.post_exit_cleanup).
            self._runtime_capture.resource_view.session.set_pending_name(name)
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
        self._write_overlay(
            f"[bold red]Error:[/bold red] {escape(message)}", source_label="error"
        )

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
        self,
        blocking_fn,
        on_complete,
        *,
        on_error=None,
        discard=None,
        on_cancel=None,
        label="",
    ):
        """Run a BLOCKING teardown callable off the event loop, then marshal the
        result back to the loop.

        ``blocking_fn()`` runs in a worker thread — it may ONLY do blocking
        hardware/thread work (``.stop()``/``.join``, ``Future.result``,
        ``sd._terminate``/``_initialize``, aggregate rebuilds,
        ``AudioRecorder(...).start()``) and must NOT read/write ``self.*`` UI
        state or reactives. Its return value is passed to ``on_complete``,
        which runs ON THE LOOP and does all state/UI mutation. ``on_error(exc)``
        also runs on the loop.

        ``discard`` (A.1b): if the worker is cancelled (``worker.is_cancelled``,
        e.g. quit's ``cancel_all()`` fired while ``blocking_fn`` was running),
        ``on_complete`` never runs and the freshly built resource would
        otherwise leak (an abandoned ``AudioRecorder``'s daemon writer thread
        truncates its WAV — INV-1). ``discard(result)`` runs INLINE, still in
        this worker thread — never via ``call_from_thread``, since a
        cancellation this late in shutdown may find the event loop already
        gone. ``on_cancel`` is an optional off-loop notification for callers
        that opened a structured transition marker before dispatch; it runs
        after discard, or when the blocking body raises during cancellation.
        Best-effort: exceptions are logged, never raised.
        """
        worker = get_current_worker()

        def _notify_cancelled() -> None:
            if on_cancel is not None:
                try:
                    on_cancel()
                except Exception:
                    log.exception(
                        "Off-loop teardown %r cancellation hook failed", label
                    )

        try:
            result = blocking_fn()
        except Exception as exc:  # funnel to on_error on the loop
            log.exception("Off-loop teardown %r failed", label)
            if worker.is_cancelled:
                _notify_cancelled()
            elif on_error is not None:
                self.call_from_thread(on_error, exc)
            return
        if worker.is_cancelled:
            try:
                if discard is not None:
                    discard(result)
            except Exception:
                log.exception("Off-loop teardown %r discard-on-cancel failed", label)
            finally:
                _notify_cancelled()
            return
        self.call_from_thread(on_complete, result)

    def _discard_off_loop(self, discard_fn, *, label: str = "") -> None:
        """Dispatch a resource-discard teardown off the event loop (A.1b).

        Used from a ``_done`` callback's OWN generation-staleness branch
        (which runs ON THE LOOP, via ``call_from_thread``, unlike
        ``_run_teardown_off_loop``'s ``worker.is_cancelled`` branch which is
        already off-loop). ``discard_fn`` does blocking ``.stop()`` work, so
        it must not run inline here — but this is running ON the loop, so it
        also must not block waiting for a marshal-back. ``run_worker(...,
        thread=True)`` fires it in a plain worker thread with no on-complete
        marshal at all, satisfying "MUST NOT use call_from_thread" even
        during quit (when the loop may be torn down before the thread runs).
        """
        self.run_worker(
            discard_fn, thread=True, exit_on_error=False, group=f"discard-{label}"
        )

    def _discard_resources(self, *resources) -> None:
        """Best-effort ``.stop()`` on each non-None built-but-not-installed
        resource (A.1b).

        Shared by every dispatch site's ``discard`` closure — an
        ``AudioRecorder``/``SystemAudioCapture``/``EchoCancelledCapture``
        built by a worker but never installed (worker cancelled mid-flight,
        or state moved on before ``_done`` ran) still owns a live PortAudio
        stream and, for the two recorder types, a ``daemon=True`` writer
        thread — left running, an abandoned recorder's WAV is truncated
        (INV-1). Guarded by ``_shutdown_lock`` — the SAME lock
        ``cleanup_after_exit`` holds — so a concurrent discard-quit cleanup
        and a worker discard can't double-free the same recorder (CR-3);
        the lock is an ``RLock`` so nested acquisition (e.g. discard firing
        while ``cleanup_after_exit`` already holds it on this thread) is
        safe. CoreAudio aggregates are intentionally NOT torn down here —
        they're built "private" and OS-reclaimed on process exit.
        """
        with self._shutdown_lock:
            for resource in resources:
                if resource is None:
                    continue
                with contextlib.suppress(Exception):
                    resource.stop()

    def _bind_callbacks(self) -> None:
        if self._transcriber is not None:
            self._transcriber.bind(
                TranscriberBindings(
                    on_batch_result=lambda text, elapsed: self._batch.on_result(
                        text, elapsed, source="mic"
                    ),
                    on_sys_batch_result=lambda text, elapsed: self._batch.on_result(
                        text, elapsed, source="sys"
                    ),
                    on_error=self._on_transcriber_error,
                    on_busy=self._on_daemon_busy,
                )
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

    def _transcript_divider(self, elapsed: int, path) -> str:
        ts = _format_elapsed(elapsed)
        return f"── {ts} · {path} ──"

    def _start_recording_impl(self) -> None:
        return capture._start_recording_impl(self)

    def _action_pause_impl(self) -> None:
        return capture._action_pause_impl(self)

    def _on_vad_poll(self) -> None:
        return capture._on_vad_poll(self)

    def _discard_raw_if_aec_alive(self) -> None:
        return capture._discard_raw_if_aec_alive(self)

    def _remember_aggregate_sample_rate(self, resource) -> None:
        return capture._remember_aggregate_sample_rate(self, resource)

    def _start_recording(self) -> None:
        """Route TUI start through the shared runtime owner."""
        if self.state is not AppState.IDLE:
            return
        if self._transcriber is None or not self._transcriber.is_ready:
            capture._start_recording_impl(self)
            return
        response = self._runtime_owner.dispatch(
            RuntimeCommand(CommandName.START, payload={"surface": "tui"}),
            inline=True,
        )
        if not response.ok and self.state is AppState.IDLE:
            self._show_error(response.error or "Could not start recording.")

    def _stt_mic_source(self) -> AudioRecorder | EchoCancelledCapture | None:
        return capture._stt_mic_source(self)

    def action_pause(self) -> None:
        """Route pause/resume through the shared runtime owner."""
        if self._capture_busy:
            log.info("Pause/resume skipped — teardown in progress")
            self._set_status("Pause skipped — rotation in progress")
            return
        if self.state is AppState.RECORDING:
            name = CommandName.PAUSE
        elif self.state is AppState.PAUSED:
            name = CommandName.RESUME
        else:
            return
        response = self._runtime_owner.dispatch(RuntimeCommand(name), inline=True)
        if not response.ok:
            self._show_error(response.error or f"Could not {name.value} recording.")

    def _write_mute_event(self, source: str, muted: bool) -> None:
        """Record a mute/unmute event in the session transcript."""
        if self._runtime_capture.resource_view.session is None:
            return
        self._runtime_capture.resource_view.session.append_event(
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
        if self._runtime_capture.resource_view.session is not None:
            self._runtime_capture.resource_view.session.append_event(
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
        if self._runtime_capture.resource_view.mic is None:
            return
        if self._capture_busy:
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
            # Drain buffer before muting — discard if executor busy. Routes
            # through the resolved STT source so the cleaned buffer is submitted
            # when AEC is live. Also resolves any in-progress low-floor rescue
            # streak (bug-hunter review round 2 2026-07-24, Finding 1) —
            # mute is a drain/gap boundary of the same class as pause, so a
            # pending streak must not survive the mute gap unresolved.
            src = self._stt_mic_source()
            self._batch.mute_boundary("mic", src, self._elapsed)
            # pause()/resume() still block the event-loop thread synchronously
            # (pre-existing INV-3 gap; out of scope here — candidate for a
            # future cluster).
            try:
                self._runtime_capture.resource_view.mic.pause()
            except Exception as exc:
                log.exception("Failed to pause audio recorder")
                self._set_status(f"Could not pause recorder: {exc}", error=True)
            if self._runtime_capture.resource_view.aec is not None:
                try:
                    self._runtime_capture.resource_view.aec.pause(mic=True, far=False)
                except Exception:
                    log.warning("Failed to pause AEC capture", exc_info=True)
        else:
            try:
                self._runtime_capture.resource_view.mic.resume()
            except Exception as exc:
                log.exception("Failed to resume audio recorder")
                self._set_status(f"Could not resume recorder: {exc}", error=True)
            if self._runtime_capture.resource_view.aec is not None:
                try:
                    self._runtime_capture.resource_view.aec.resume(mic=True, far=False)
                except Exception:
                    log.warning("Failed to resume AEC capture", exc_info=True)
        self._sync_info_bar()

    def action_mute_sys(self) -> None:
        if self.state is not AppState.RECORDING:
            return
        if (
            self._runtime_capture.resource_view.system is None
            and not self._sys_audio_enabled
        ):
            return
        if self._capture_busy:
            # A teardown worker owns the recorders right now — muting here
            # would race its blocking .stop()/rebuild (INV-3).
            log.info("Sys mute skipped — teardown in progress")
            self._set_status("Mute skipped — rotation in progress")
            return
        self._sys_muted = not self._sys_muted
        log.info("Sys %s", "muted" if self._sys_muted else "unmuted")
        self._write_mute_event("sys", self._sys_muted)
        self._write_mute_status("sys", self._sys_muted)
        if (
            self._sys_muted
            and self._sys_audio_enabled
            and self._runtime_capture.resource_view.aec is not None
        ):
            try:
                self._runtime_capture.resource_view.aec.pause(mic=False, far=True)
            except Exception:
                log.warning("Failed to pause AEC far path", exc_info=True)
        elif self._sys_muted:
            self._batch.mute_boundary(
                "sys", self._runtime_capture.resource_view.system, self._elapsed
            )
            # pause()/resume() still block the event-loop thread synchronously
            # (pre-existing INV-3 gap; out of scope here — candidate for a
            # future cluster).
            if self._runtime_capture.resource_view.system is not None:
                try:
                    self._runtime_capture.resource_view.system.pause()
                except Exception:
                    log.warning("Failed to pause system audio", exc_info=True)
        else:
            if (
                self._sys_audio_enabled
                and self._runtime_capture.resource_view.aec is not None
            ):
                try:
                    self._runtime_capture.resource_view.aec.resume(
                        mic=False, far=not self._sys_muted
                    )
                except Exception:
                    log.warning("Failed to resume AEC far path", exc_info=True)
            elif self._runtime_capture.resource_view.system is not None:
                try:
                    self._runtime_capture.resource_view.system.resume()
                except Exception:
                    log.warning("Failed to resume system audio", exc_info=True)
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
        devices._sync_audio_devices_if_stale(self, on_refreshed=_open_menu)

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
            response = self._runtime_owner.dispatch(
                RuntimeCommand(
                    CommandName.SWITCH_INPUT,
                    payload={"device_id": dev_id},
                ),
                inline=True,
            )
            if not response.ok:
                self._show_error(response.error or "Could not switch input device.")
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
            if self._runtime_capture.resource_view.system:
                self._runtime_capture.resource_view.system._gain = gain
            log.info("Sys gain → %s (%.1fx)", preset, gain)
        self._write_sensitivity_event(source, preset)
        self._set_status(f"{source.upper()} gain: {preset}")

    def _build_recorders_for_segment(
        self,
        segment_number: int,
        *,
        mic_device_id: int | None,
        aggregate_sample_rate: int | float | None = None,
    ):
        """Build the mic recorder and aggregate-backed system writer.

        Construction and startup are delegated to capture so the worker paths
        share one capture contract. Mute state is reapplied by the on-loop
        completion after the returned recorders are installed.
        """
        builder_factories = self._factories
        if self._use_default_factory_split:
            builder_factories = replace(
                self._factories,
                recorder_factory=capture_factories.segment_recorder_factory,
                system_capture_factory=capture_factories.segment_system_capture_factory,
            )
        built = capture.build_recorders_for_segment(
            self._runtime_capture.resource_view.session,
            self._cfg,
            segment_number,
            mic_device_id=mic_device_id,
            sys_audio_enabled=self._sys_audio_enabled,
            aggregate_sample_rate=(
                capture._aggregate_sample_rate(self)
                if aggregate_sample_rate is None
                else aggregate_sample_rate
            ),
            factories=builder_factories,
        )
        return built.mic_recorder, built.sys_capture

    def action_clear_overlay(self) -> None:
        """Esc keybinding — dismiss the overlay panel (help, errors, etc.)."""
        self._clear_overlay()

    def action_quit(self) -> None:
        log.info("action_quit triggered (ctrl+q)")
        self._shutdown_summary = shutdown._collect_shutdown_metrics(self)
        self._set_status("Shutting down…")
        # A.1a: bump generation at quit INTENT — the instant the 0.3s
        # teardown timer is armed, not inside _deferred_quit after the
        # delay — so an in-flight rebuild worker whose _done fires during
        # that window is neutralized (its snapshot no longer matches).
        self._lifecycle_epoch += 1
        self.set_timer(0.3, self._deferred_quit)

    def action_quick_quit(self) -> None:
        log.info("action_quick_quit triggered (ctrl+shift+q)")
        self._skip_summary = True
        self._shutdown_summary = shutdown._collect_shutdown_metrics(self)
        self._set_status("Shutting down (no summary)…")
        # A.1a: bump at quit intent (see action_quit).
        self._lifecycle_epoch += 1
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
        shutdown.execute_discard_quit(self)

    def _cancel_discard_confirm(self) -> None:
        self._awaiting_discard_confirm = False
        self._set_status("")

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
        """Route explicit TUI stop through the shared runtime owner."""
        if self._runtime_owner.state not in {
            RuntimeState.RECORDING,
            RuntimeState.PAUSED,
        }:
            self.cleanup_after_exit(include_ui=True)
            return
        response = self._runtime_owner.dispatch(RuntimeCommand(CommandName.STOP))
        if not response.ok:
            self._show_error(response.error or "Could not stop recording.")

    def cleanup_after_exit(
        self, *, include_ui: bool = False, discard: bool = False
    ) -> None:
        """Close capture through the shared terminal lifecycle operation."""
        if getattr(self, "_cleanup_in_progress", False):
            self._cleanup_after_exit_impl(include_ui=include_ui, discard=discard)
            return
        self._cleanup_in_progress = True
        try:
            handle = self._runtime_owner.dispatch_capture_operation(
                OperationKind.CLEANUP_AFTER_EXIT,
                lambda _token: self._cleanup_after_exit_impl(
                    include_ui=include_ui, discard=discard
                ),
                operation_id="tui-cleanup-after-exit",
                deadline=30.0,
            )
            outcome = handle.wait(35.0)
            if not outcome.ok:
                raise RuntimeError(outcome.error or "capture cleanup failed")
        finally:
            self._cleanup_in_progress = False

    def _cleanup_after_exit_impl(
        self, *, include_ui: bool = False, discard: bool = False
    ) -> None:
        return shutdown._cleanup_after_exit_impl(
            self, include_ui=include_ui, discard=discard
        )

    def dispatch_terminal_shutdown(self) -> None:
        """Submit normal process-exit cleanup through the lifecycle owner."""
        self.cleanup_after_exit()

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
            session.stamp_active_phase(PHASE_COMPRESS)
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
            session.stamp_active_phase(PHASE_DIARIZE)
            diar_t0 = time.monotonic()
            diar_events: list[dict] = []
            diar_ran = False
            try:
                from scarecrow.diarizer import (
                    diarize_session,
                )
                from scarecrow.diarizer import (
                    read_events as _diar_read_events,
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
                    "(details in .logs/scarecrow.log).",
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
            session.stamp_active_phase(PHASE_SUMMARIZE)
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
                    "  ⚠ Summary generation failed (details in .logs/scarecrow.log) — "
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
            session.stamp_active_phase(PHASE_REVIEW)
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

        if self._runtime_capture.resource_view.session is not None:
            self._runtime_capture.resource_view.session.append_event(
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
        if self._runtime_capture.resource_view.session is None:
            return None
        from scarecrow.speaker_recall import recall_speaker_hint

        try:
            return recall_speaker_hint(
                self._cfg.DEFAULT_RECORDINGS_DIR,
                self._runtime_capture.resource_view.session.session_dir,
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

    def _pending_batch_marker_path(self) -> Path:
        """Path to the app-level ``.pending_batch`` sentinel.

        See ``_PENDING_BATCH_MARKER_NAME`` for why this lives at
        ``DEFAULT_RECORDINGS_DIR`` rather than inside a session directory.
        """
        return self._cfg.DEFAULT_RECORDINGS_DIR / self._PENDING_BATCH_MARKER_NAME

    def _count_pending_batch_futures(self) -> int:
        """Count still-in-flight batch transcription futures.

        Uses the immutable ``BatchCoordinator.snapshot`` rather than reaping:
        ``reap()`` calls ``self._bindings.on_warning(...)`` for any future
        that raised, and at ``on_unmount`` time the UI it would try to reach
        is already torn down (see ``on_unmount`` below) — an unguarded
        ``on_warning()`` call there is a real crash risk mid-teardown, not a
        theoretical one.
        """
        return self._batch.snapshot.active_count

    def on_unmount(self) -> None:
        pending_count = shutdown._count_pending_batch_futures(self)
        if pending_count:
            # Tier 1 (a live UI notification) is not reachable here: Textual's
            # App._shutdown() calls _close_all() — which closes every screen
            # and clears the widget registry — and disables driver input
            # *before* dispatching the Unmount event that triggers this
            # handler. self.notify()/_set_status() would either no-op
            # (InfoBar is gone, query_one raises NoMatches, which
            # _sync_info_bar swallows) or render nothing (input already
            # disabled, process exiting immediately after). So: tier 2, a
            # next-launch sentinel, following the ``.active`` marker
            # convention in session.py (JSON, best-effort write guarded by
            # ``contextlib.suppress(OSError)``). Read and cleared by
            # on_mount() on the next launch.
            log.warning(
                "%d batch transcription job(s) still pending at shutdown",
                pending_count,
            )
            with contextlib.suppress(OSError):
                shutdown._pending_batch_marker_path(self).write_text(
                    json.dumps(
                        {
                            "pending_count": pending_count,
                            "timestamp": datetime.now().isoformat(timespec="seconds"),
                        }
                    ),
                    encoding="utf-8",
                )
        self._batch.shutdown(wait=False)

    def _runtime_append_annotation(
        self,
        kind: str,
        text: str,
        *,
        source: str,
        annotation_id: str | None = None,
    ) -> object:
        """Persist a runtime annotation through the TUI's canonical session."""
        if self._runtime_capture.resource_view.session is None:
            raise RuntimeError("capture is not active")
        tag = {
            "name": "NAME",
            "note": "NOTE",
            "context": "CONTEXT",
            "task": "TASK",
            "speaker": "SPEAKERS",
        }[kind]
        if kind == "name":
            self._runtime_capture.resource_view.session.set_pending_name(text)
            self._session_name = text
        event = {
            "type": "note",
            "tag": tag,
            "text": text,
            "source": source,
            "annotation_id": annotation_id,
            "elapsed": self._elapsed,
            "timestamp": datetime.now().isoformat(timespec="seconds"),
        }
        self._runtime_capture.resource_view.session.append_event(event)
        self._runtime_capture.resource_view.session.force_flush()
        return event

    def _runtime_force_flush(self) -> object:
        self._handle_flush()
        if self._runtime_capture.resource_view.session is None:
            raise RuntimeError("capture is not active")
        self._runtime_capture.resource_view.session.force_flush()
        return {"elapsed": self._elapsed}

    def _runtime_set_muted(self, source: str, muted: bool) -> object:
        if source not in {"mic", "sys"}:
            raise ValueError("source must be 'mic' or 'sys'")
        current = self._mic_muted if source == "mic" else self._sys_muted
        if current != muted:
            if self.state is AppState.PAUSED:
                if source == "mic":
                    self._mic_muted = muted
                else:
                    self._sys_muted = muted
                self._write_mute_event(source, muted)
                self._write_mute_status(source, muted)
                self._sync_info_bar()
            elif source == "mic":
                self.action_mute_mic()
            else:
                self.action_mute_sys()
        return {"source": source, "muted": muted}

    def _runtime_set_gain(self, source: str, preset: str) -> object:
        if source not in {"mic", "sys"}:
            raise ValueError("source must be 'mic' or 'sys'")
        presets = self._MIC_PRESETS if source == "mic" else self._SYS_PRESETS
        if preset not in presets:
            raise ValueError("gain preset must be low, normal, or high")
        self._handle_context_menu(f"{source}:vad_{preset}")
        return {"source": source, "preset": preset, "gain": presets[preset]}

    def _runtime_input_devices(self) -> object:
        import sounddevice as sd

        try:
            raw = sd.query_devices()
        except Exception as exc:
            raise RuntimeError("input device inventory is unavailable") from exc
        entries = [raw] if isinstance(raw, dict) else list(raw)
        return [
            {"id": index, "name": str(device.get("name", f"Device {index}"))}
            for index, device in enumerate(entries)
            if isinstance(device, dict)
            and int(device.get("max_input_channels", 0) or 0) > 0
            and index != self._sys_device_id
        ]

    def _runtime_switch_input(self, device_id: int) -> object:
        if self._capture_busy:
            raise RuntimeError("capture rebuild is busy")
        devices._switch_input_device_for_app(self, device_id)
        return {"device_id": device_id, "scheduled": True}
