"""Textual TUI application for Scarecrow."""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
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

from scarecrow import capture, config, devices, shutdown
from scarecrow.aec_capture import EchoCancelledCapture, FarFrameSinkHolder
from scarecrow.batching import BatchCoordinator, BatchCoordinatorBindings
from scarecrow.config import Config
from scarecrow.recorder import AudioRecorder
from scarecrow.session import Session, resolve_audio_path
from scarecrow.transcriber import TranscriberBindings
from scarecrow.two_column_view import TwoColumnView

if TYPE_CHECKING:
    from scarecrow.sys_audio import SystemAudioCapture
    from scarecrow.transcriber import Transcriber

log = logging.getLogger(__name__)

_SYSTEM_AUDIO_SOURCE_PATHS = frozenset(("standalone", "tee"))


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
        Binding(
            "ctrl+shift+g", "force_aec_giveup", "Force AEC give-up (debug)", show=False
        ),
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
    # inside self._session.session_dir (cf. Session.active_marker_path's
    # ``.active`` convention) because self._session can already be None by
    # the time on_unmount runs (see cleanup_after_exit, which sets
    # self._session = None), and the count is app-level, not tied to one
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
        tap_handle: object | None = None,
        mic_tap_handle: object | None = None,
        session_dir_name: str | None = None,
        debug: bool = False,
    ) -> None:
        super().__init__()
        self._cfg = cfg or config.config
        # Launch-time directory basename advertised by __main__'s startup
        # banner, threaded in so the created session dir matches it exactly
        # (single source of truth). None → Session stamps its own creation
        # time (unchanged behavior for tests / direct construction).
        self._session_dir_name: str | None = session_dir_name
        # --debug launch flag; gates hidden debug-only keybindings (e.g.
        # force-AEC-give-up). Default False for tests / direct construction.
        self._debug: bool = debug
        self._session: Session | None = None
        self._audio_recorder: AudioRecorder | None = None
        # Signal-level AEC (Stage C) — cleaned-mic capture singleton. When
        # alive it becomes the STT mic source; on any failure STT falls back
        # to the raw recorder (INV-4). Constructed in _start_recording.
        self._aec_capture: EchoCancelledCapture | None = None
        # Monotonic timestamp of the last (re)start of the current
        # _aec_capture instance (initial start, tier-1 restart_stream, or a
        # tier-2 rebuild) -- lets _recover_aec_if_dead's cold-start grace
        # apply to THIS instance's own warm-up window, not just the overall
        # session's _elapsed. Set in _start_recording and every place a fresh
        # _aec_capture is installed.
        self._aec_started_at: float = 0.0
        # Backoff timestamp gating entry into _recover_aec_if_dead and tier 1
        # (the cheap, non-disruptive EchoCancelledCapture.restart_stream()).
        self._last_aec_recovery_time: float = 0.0
        # Separate, deliberately much longer backoff for tier 2 (the
        # disruptive full CoreAudio aggregate rebuild via _build_fresh_aec).
        # Kept independent of tier 1's fast _DEVICE_LOSS_THRESHOLD cadence so
        # a persistently-failing tier 1 (or aec is None, so tier 1 never even
        # runs) can't cause tier 2 to retry on that same short cadence — the
        # exact mechanism that caused the reverted regression (8ea48bd /
        # c1b65b3): tier 2 churning the shared aggregate every ~3s.
        self._last_aec_full_rebuild_time: float = 0.0
        # Warn-once latch (mirrors _mic_recorder_missing): a persistently-dead
        # aggregate retries every backoff window, but the user-visible warning
        # and session-JSONL event must fire once per failure episode, not once
        # per retry — otherwise a genuinely broken device spams both for the
        # rest of the session.
        self._aec_recovery_failing: bool = False
        # Give-up backstop (2026-07-22 architectural review): counts
        # consecutive tier-2 rebuilds that have NOT (yet) resulted in a
        # confirmed-alive capture. Incremented right before each tier-2
        # dispatch; reset to 0 only on confirmed real liveness (the exact
        # same branch that clears _aec_recovery_failing above) — NOT merely
        # on a fresh capture being installed, since tier 2's _done callback
        # can install a capture that never becomes alive (bad device). If
        # tier 1's core assumption is wrong on this hardware (restart_stream()
        # doesn't actually resume delivery, or the aggregate is genuinely
        # gone) every recovery attempt falls through to tier 2; without this
        # backstop it would keep re-churning the shared physical mic's
        # aggregate every _AEC_FULL_REBUILD_BACKOFF seconds for the rest of
        # the session — a slow-motion recurrence of the exact disruption this
        # whole two-tier design exists to eliminate.
        self._aec_full_rebuild_failures: int = 0
        # Tier-1 flap counter (2026-07-23 BT-switch storm). Tier 1's cheap
        # restart_stream() is the ONLY path the flap ever exercises (tier 2
        # never fires), so the tier-2 counter above stayed 0 while the storm
        # ran forever. This counts consecutive tier-1 restarts that never let
        # the capture stay alive _RECOVERY_STABLE_SECONDS; at
        # _AEC_MAX_RECOVERY_ATTEMPTS it trips _aec_recovery_abandoned. Reset
        # (with the other give-up state) only on a SUSTAINED-alive tick.
        self._aec_recovery_failures: int = 0
        # Monotonic time the current _aec_capture instance was first observed
        # confirmed-alive in its current alive-run (None while dead / not yet
        # proven alive). Gates the give-up-counter reset: only an alive-run
        # lasting >= _RECOVERY_STABLE_SECONDS clears the budget, so a flap
        # (brief revival then re-death) cannot reset it.
        self._aec_alive_since: float | None = None
        # Task B.1 (2026-07-23 BT-switch diagnostics, structured transition
        # logging): the PREVIOUS tick's combined "proven alive" reading
        # (``is_alive and has_received_callback``) for the current
        # ``_aec_capture`` instance, so ``_recover_aec_if_dead`` can detect a
        # True<->False flip and log it exactly once per transition instead of
        # every steady-state tick. None until the first tick observes either
        # state — a None->True/False first observation is not itself logged
        # as a "flip" (there is no prior state to flip from).
        self._aec_last_alive_state: bool | None = None
        # Separate warn-once latch for the give-up state itself (distinct
        # from _aec_recovery_failing, which tracks "currently in a dead
        # episode" and keeps getting cleared/reset across episodes). This one
        # is permanent for the rest of the session once set, with a
        # deliberately distinct message so the transcript/log reads
        # unambiguously as "recovery gave up" rather than another ordinary
        # dead-episode warning.
        self._aec_recovery_abandoned: bool = False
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
        self._sys_audio_requested = sys_audio
        self._sys_standalone_active = False
        self._sys_tee_active = False
        self._sys_audio_enabled = False
        self._sys_capture: SystemAudioCapture | None = None
        # _check_sys_capture_loss's own recovery state — mirrors the AEC
        # tier-1 fields above (backoff timestamp, warn-once latch, give-up
        # counter/abandon latch), scoped to the standalone sys-only Process
        # Tap capture instead of the mic+tap aggregate. See Task A.2 in
        # .plans/scarecrow/sys-audio-silent-death-fix-2026-07-23-tasks.md.
        self._last_sys_capture_recovery_time: float = 0.0
        self._sys_capture_recovery_failing: bool = False
        self._sys_capture_recovery_failures: int = 0
        self._sys_capture_recovery_abandoned: bool = False
        # Sys-capture analogue of _aec_alive_since (see above): gates the
        # sys give-up-counter reset on a SUSTAINED alive-run so a flap can't
        # keep resetting _sys_capture_recovery_failures to 0.
        self._sys_capture_alive_since: float | None = None
        # Task B.1 analogue of ``_aec_last_alive_state`` (see above), scoped
        # to the standalone sys capture: lets ``_check_sys_capture_loss``
        # detect an ``is_alive`` flip for transition-only diagnostic logging.
        self._sys_capture_last_alive_state: bool | None = None
        # Task B.1: per-tick mutual-kill settle-grace state. Restarting one
        # CoreAudio Process-Tap aggregate (sys capture / AEC aggregate) HAL-kills
        # the other's stream; _tick runs sys recovery then aec recovery, so a sys
        # restart can kill a live AEC whose own watchdog would then restart it the
        # SAME tick (within-tick ping-pong). _tick snapshots each aggregate's
        # liveness at tick top and records which siblings restart during the tick;
        # a watchdog defers ONE tick when its sibling restarted this tick AND it
        # was alive at tick start (mutual-kill signature) — never when it was
        # already dead at tick start (independent death, CV-1). Reset every tick.
        self._tick_restarted_aggregates: set[str] = set()
        self._tick_start_alive: dict[str, bool] = {"sys": False, "aec": False}
        self._transcriber: Transcriber | None = transcriber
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
        self._rebuild_generation: int = 0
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
        self._batch = BatchCoordinator(
            BatchCoordinatorBindings(
                transcriber=self._transcriber,
                on_transcript=self._record_transcript,
                on_warning=self._warn_transcript,
                on_error=self._show_error,
                post_to_ui=self._post_to_ui,
                cfg=self._cfg,
                mic_muted=lambda: self._mic_muted,
                sys_muted=lambda: self._sys_muted,
                rotation_guard=lambda: self._rotation_pending,
                on_status=self._set_status,
            )
        )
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
        # MicTapHandle from audio_tap.py, pre-created in __main__ (before any
        # sounddevice stream opens) so EchoCancelledCapture.start() doesn't
        # have to build it itself mid-_start_recording, after the raw mic and
        # sys-tap streams already exist. Consumed (set to None) the first
        # time _start_recording constructs an EchoCancelledCapture — it's a
        # one-shot handle for THIS process's first session only; any later
        # rebuild (_build_fresh_aec) always builds its own fresh aggregate.
        self._mic_tap_handle = mic_tap_handle
        initial_tee_rate = (
            getattr(mic_tap_handle, "sample_rate", None)
            if mic_tap_handle is not None
            else None
        )
        self._tee_sample_rate: int | None = (
            int(initial_tee_rate) if initial_tee_rate is not None else None
        )
        self._sys_focus_pid: int | None = None  # None = system-wide; writer: Task 3.1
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

        self._assert_system_audio_source()
        # One stable object is shared by the cold-start AEC and every fresh
        # AEC replacement. Only its target is mutated as tee writers change.
        self._far_sink_holder = FarFrameSinkHolder(required=self._sys_tee_active)

    def _assert_system_audio_source(self) -> None:
        """Select one system-audio path, or explicitly disable system audio.

        Keep source selection separate from the standalone construction flag:
        tee sessions use the aggregate writer below, never the standalone tap.
        """
        source_path = self._cfg.SYS_SOURCE
        if source_path not in _SYSTEM_AUDIO_SOURCE_PATHS:
            raise ValueError(
                f"SYS_SOURCE must be exactly 'standalone' or 'tee', got {source_path!r}"
            )

        standalone_active = self._sys_audio_requested and source_path == "standalone"
        tee_active = self._sys_audio_requested and source_path == "tee"
        if self._sys_audio_requested:
            if not (standalone_active ^ tee_active):
                raise AssertionError(
                    "system-audio source paths must be standalone XOR tee"
                )
            assert standalone_active ^ tee_active
            active_path = source_path
        else:
            if standalone_active or tee_active:
                raise AssertionError(
                    "--no-sys-audio must disable both system-audio source paths"
                )
            active_path = "disabled"

        self._sys_standalone_active = standalone_active
        self._sys_tee_active = tee_active
        self._sys_audio_enabled = standalone_active or tee_active
        log.info("System audio source path: %s", active_path)

    def _set_far_sink_target(self, sys_capture) -> None:
        """Atomically point the stable tee holder at the current writer."""
        if not self._sys_tee_active:
            return
        target = None if sys_capture is None else sys_capture.ingest_frames
        self._far_sink_holder.target = target
        if target is None:
            self._show_error(
                "System audio unavailable in tee mode (aggregate sink missing; INV-6)"
            )

    def _aggregate_sample_rate(self) -> int | None:
        """Return the live aggregate rate used by tee archive writers."""
        handles = (
            self._mic_tap_handle,
            getattr(self._aec_capture, "_handle", None),
        )
        for handle in handles:
            sample_rate = getattr(handle, "sample_rate", None)
            if sample_rate is not None:
                return int(sample_rate)
        return self._tee_sample_rate

    def _remember_aggregate_sample_rate(self, resource) -> None:
        """Persist the rate selected by a newly installed aggregate handle."""
        handle = getattr(resource, "_handle", resource)
        sample_rate = getattr(handle, "sample_rate", None)
        if sample_rate is not None:
            self._tee_sample_rate = int(sample_rate)

    def _stop_replaced_sys_capture_off_loop(
        self, old_sys_capture, new_sys_capture, *, label: str
    ) -> None:
        """Stop a replaced tee writer after the holder swap, off the loop."""
        if (
            not self._sys_tee_active
            or old_sys_capture is None
            or old_sys_capture is new_sys_capture
        ):
            return
        self._discard_off_loop(
            lambda: self._discard_resources(old_sys_capture),
            label=f"{label}-old-sys",
        )

    def _clear_far_sink_target(self) -> None:
        """Clear the tee holder without treating an intentional gap as loss."""
        if self._sys_tee_active:
            self._far_sink_holder.target = None

    def _record_aec_gap_event(self, event: dict[str, object]) -> None:
        """Log and persist one structured tee AEC gap marker."""
        log.info(
            "aec_gap marker phase=%s gap_id=%s outcome=%s expected_frames=%s "
            "missed_frames=%s sample_rate=%s",
            event.get("phase"),
            event.get("gap_id"),
            event.get("outcome", ""),
            event.get("expected_frames"),
            event.get("missed_frames"),
            event.get("sample_rate"),
        )
        if self._session is not None:
            self._session.append_event(
                {
                    **event,
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

    def _record_device_switch_gap(
        self, phase: str, gap_id: str, *, outcome: str | None = None
    ) -> None:
        """Log and persist one intentional device-switch capture gap."""
        event: dict[str, object] = {
            "type": "device_switch_gap",
            "phase": phase,
            "gap_id": gap_id,
        }
        if outcome is not None:
            event["outcome"] = outcome
        log.info(
            "device_switch_gap phase=%s gap_id=%s outcome=%s",
            phase,
            gap_id,
            outcome or "",
        )
        if self._session is not None:
            self._session.append_event(
                {
                    **event,
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

    def _start_aec_tee_gap(self):
        """Open accounting for the far-audio hole caused by tier-2 AEC.

        We account instead of buffering across rebuild. Before unification,
        standalone tap recovery made AEC recovery invisible to system audio;
        after unification, each routine tier-2 recovery punches a hole in the
        archive, so the gap must be explicit and sample-rate based.
        """
        if not self._sys_tee_active or self._sys_capture is None:
            return None
        sys_capture = self._sys_capture
        event = sys_capture.begin_aec_gap()
        if event is None:
            return None
        self._clear_far_sink_target()
        self._record_aec_gap_event(event)
        return sys_capture

    def _end_aec_tee_gap(self, sys_capture, outcome: str) -> None:
        """Close a tier-2 tee gap on completion, error, or stale discard."""
        if sys_capture is None:
            return
        event = sys_capture.end_aec_gap(outcome)
        if event is not None:
            self._record_aec_gap_event(event)

    def _release_standalone_tap_for_tee(self) -> None:
        """Release the pre-created standalone tap when tee is selected."""
        if not self._sys_tee_active or self._tap_handle is None:
            return

        handle = self._tap_handle
        try:
            from scarecrow.audio_tap import destroy_system_tap

            destroy_system_tap(handle)
        except Exception as exc:
            raise RuntimeError(
                "tee source selected but the standalone system-audio tap "
                "could not be released"
            ) from exc
        self._tap_handle = None
        log.info("System audio source path: tee (standalone tap released)")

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
        self._assert_system_audio_source()
        self._release_standalone_tap_for_tee()
        # Read/clear before _start_recording() creates *this* run's session,
        # so a prior run's pending-batch marker is reported even if this
        # run's preflight check fails below.
        self._check_pending_batch_marker()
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

    def _check_pending_batch_marker(self) -> None:
        """Read and clear a ``.pending_batch`` sentinel left by a prior
        run's ``on_unmount()`` (see ``_PENDING_BATCH_MARKER_NAME``), and
        surface it via a toast notification — the tier-1 UI path that
        on_unmount itself can't reach because the widget tree is already
        torn down by the time it runs.
        """
        marker_path = self._pending_batch_marker_path()
        try:
            raw = marker_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError:
            log.exception("Failed to read pending-batch marker %s", marker_path)
            return
        with contextlib.suppress(OSError):
            marker_path.unlink()
        try:
            pending_count = int(json.loads(raw)["pending_count"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            log.warning("Malformed pending-batch marker %s: %r", marker_path, raw)
            return
        noun = "recording" if pending_count == 1 else "recordings"
        verb = "was" if pending_count == 1 else "were"
        self.notify(
            f"{pending_count} {noun} {verb} pending when you last quit",
            severity="warning",
            timeout=8,
        )

    def _preflight_check(self) -> bool:
        import sounddevice as sd

        try:
            device_list = sd.query_devices()
        except Exception as exc:
            log.exception("Audio device query failed")
            self._show_error(f"Could not query audio devices: {exc}")
            return False

        try:
            has_input = any(d.get("max_input_channels", 0) > 0 for d in device_list)
        except TypeError:
            has_input = device_list.get("max_input_channels", 0) > 0

        if not has_input:
            self._show_error("No audio input devices found.")
            return False

        if self._transcriber is None or not self._transcriber.is_ready:
            self._show_error("Batch transcriber not initialized.")
            return False

        # Bluetooth input warning (non-blocking — never prevents startup)
        is_bt, bt_name = devices.is_bluetooth_input()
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
    # Deliberately >> _DEVICE_LOSS_THRESHOLD: tier 2 rebuilds the CoreAudio
    # aggregate and must not retry on the same fast cadence tier 1 uses.
    _AEC_FULL_REBUILD_BACKOFF: ClassVar[float] = 30.0  # seconds
    # Give-up backstop: after this many consecutive tier-2 rebuilds that never
    # reach a confirmed-alive capture, _recover_aec_if_dead stops attempting
    # recovery for the rest of the session instead of re-churning the shared
    # aggregate every _AEC_FULL_REBUILD_BACKOFF seconds indefinitely.
    _AEC_MAX_REBUILD_ATTEMPTS: ClassVar[int] = 3
    # Give-up backstop for _check_sys_capture_loss, mirroring
    # _AEC_MAX_REBUILD_ATTEMPTS. Single-tier (revalidate_tap_index +
    # restart_stream only, no full CoreAudio tap rebuild — see that
    # method's docstring), so this counts consecutive recovery attempts,
    # not rebuild dispatches.
    _SYS_CAPTURE_MAX_RECOVERY_ATTEMPTS: ClassVar[int] = 3
    # Flap-aware give-up (2026-07-23 BT-output-switch storm). After a
    # Bluetooth output-route switch, sys-capture and AEC recovery were each
    # observed to briefly succeed (real callbacks resume) then die again every
    # ~2-4s, forever — the two Process-Tap aggregate streams killing each
    # other's stream on restart in a ping-pong (raw mic, a plain device,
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

    def _refresh_grid(self, *, force_follow: bool = False) -> None:
        """Re-render the two_column grid Static from the current TwoColumnView state.

        Caps bucket_count via prune_oldest before render to bound memory at long
        sessions.  Implements manual stick-to-bottom auto-scroll: if the user is
        already at (or within ``_SCROLL_FOLLOW_TOLERANCE`` lines of) the bottom of
        the grid scroll, follow new content; if they scrolled up further, leave
        their position alone.  Tolerance covers transient perturbations (clicking
        the audio menu, focus shifts, layout reflow during a sys-side batch arrival)
        that otherwise unstick auto-follow.  This is the plan §7 fallback for
        Textual's unreliable ``anchor()`` re-engagement after ``Static.update()``.

        ``force_follow`` skips the ``was_at_bottom`` recomputation entirely and
        scrolls straight to the end.  Used by ``_write_overlay`` (Fix 2): by the
        time its ``call_after_refresh`` callback runs, the overlay's own reflow
        has already grown the grid's ``max_scroll_y``, so recomputing distance
        from bottom here would read a stale/wrong value.
        """
        cap = RICHLOG_MAX_LINES // 4
        if self._view.bucket_count > cap:
            self._view.prune_oldest(cap)
        was_at_bottom = True
        try:
            scroll = self.query_one("#grid-scroll", VerticalScroll)
            if not force_follow:
                distance_from_bottom = scroll.max_scroll_y - scroll.scroll_y
                was_at_bottom = distance_from_bottom <= self._SCROLL_FOLLOW_TOLERANCE
        except NoMatches:
            scroll = None
        with contextlib.suppress(NoMatches):
            self.query_one("#grid", Static).update(self._view.render())
        if (force_follow or was_at_bottom) and scroll is not None:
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
            self._schedule_grid_repin()

    def _schedule_grid_repin(self) -> None:
        """Arm the grid re-pin poll if one is not already running.

        Coalesces a burst of overlay writes onto a single poll chain so N
        back-to-back ``_write_overlay`` calls do not each spawn a competing
        chain.
        """
        if self._grid_repin_pending:
            return
        self._grid_repin_pending = True
        self._grid_repin_ticks = 0
        self._grid_repin_last_max = -1.0
        self.call_after_refresh(self._repin_grid_after_overlay_reflow)

    def _repin_grid_after_overlay_reflow(self) -> None:
        """Re-pin the grid to bottom after the overlay's reflow has settled.

        The overlay panel is ``height: auto`` capped at ``max-height: 12``
        (app.tcss), so an overlay write grows it over a *variable* number of
        refresh ticks; the grid pane's ``max_scroll_y`` only reaches its final
        value once that reflow lands. Textual drains ``call_after_refresh``
        callbacks in ``Screen._on_timer_update`` and only runs layout there if
        ``_layout_required`` is already set — but the overlay's ``Static.update``
        posts its layout-dirty flag on a different queue with no ordering
        guarantee, so a single deferred re-pin routinely fires one tick before
        the reflow and ``scroll_end()`` lands on a stale (smaller) ``max_scroll_y``.
        Once that gap exceeds ``_SCROLL_FOLLOW_TOLERANCE`` the next ordinary
        ``_refresh_grid`` reads ``was_at_bottom = False`` and auto-follow silently
        disengages (plan §5 / CR-2).

        Fix: re-pin on each refresh and reschedule until ``max_scroll_y`` stops
        growing, so the final ``scroll_end`` reads the settled geometry. Bounded
        by ``_GRID_REPIN_MIN_TICKS`` (a stale pre-layout read cannot look settled
        early) and ``_GRID_REPIN_MAX_TICKS`` (the chain always terminates).
        """
        self._grid_repin_ticks += 1
        try:
            scroll = self.query_one("#grid-scroll", VerticalScroll)
        except NoMatches:
            self._grid_repin_pending = False
            return
        current_max = scroll.max_scroll_y
        # force_follow re-renders + re-pins; prune_oldest inside is a no-op once
        # bucket_count <= cap, so re-pinning a few times per burst is cheap and
        # the existing overlay→grid refresh coupling stays intact.
        self._refresh_grid(force_follow=True)
        settled = (
            self._grid_repin_ticks >= self._GRID_REPIN_MIN_TICKS
            and current_max <= self._grid_repin_last_max
        )
        if settled or self._grid_repin_ticks >= self._GRID_REPIN_MAX_TICKS:
            self._grid_repin_pending = False
            return
        self._grid_repin_last_max = current_max
        self.call_after_refresh(self._repin_grid_after_overlay_reflow)

    def _clear_overlay(self) -> None:
        """Drop the overlay's accumulated content. Used by _start_recording."""
        self._overlay_lines.clear()
        self._last_overlay_key = None
        self._last_overlay_count = 0
        with contextlib.suppress(NoMatches):
            self.query_one("#overlay-content", Static).update("")

    def _tick(self) -> None:
        if self._recording_start_time is not None:
            self._elapsed = int(time.monotonic() - self._recording_start_time)
        # Task B.1: snapshot each Process-Tap aggregate's liveness at tick top
        # and clear the per-tick sibling-restart ledger, BEFORE any watchdog
        # runs. "Alive" mirrors each watchdog's own compound liveness predicate
        # (is_alive AND has_received_callback) — a FRESH read, never the stored
        # _*_last_alive_state (that holds LAST tick's value; an independent death
        # landing between ticks would then wrongly read as alive-at-start and get
        # deferred, regressing CV-1).
        self._tick_restarted_aggregates = set()
        sys_cap = self._sys_capture
        aec_cap = self._aec_capture
        self._tick_start_alive = {
            "sys": bool(
                sys_cap is not None
                and sys_cap.is_alive
                and sys_cap.has_received_callback
            ),
            "aec": bool(
                aec_cap is not None
                and aec_cap.is_alive
                and aec_cap.has_received_callback
            ),
        }
        self._check_recorder_warnings()
        self._check_device_loss()
        self._check_sys_capture_loss()
        self._recover_aec_if_dead()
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

        # 1+2. Reap already-completed futures to free submit slots, then
        #    hard-drain all buffered audio and submit for transcription
        #    (drain_buffer, not drain_to_silence — we want everything).
        #    Sys submits before mic so its text is in the echo filter before
        #    mic is checked (mirrors _on_vad_poll's sys-before-mic ordering).
        self._batch.boundary_drain(
            self._stt_mic_source(), self._sys_capture, self._elapsed
        )

        # 3. Poll for flush completion (non-blocking)
        self._rotation_poll_count = 0
        self.set_timer(0.1, self._poll_rotation_flush)

    _ROTATION_POLL_LIMIT: ClassVar[int] = 100  # 10s at 0.1s intervals

    def _poll_rotation_flush(self) -> None:
        """Check if segment rotation flush transcriptions are complete."""
        try:
            self._rotation_poll_count += 1
            if not self._batch.both_done():
                if self._rotation_poll_count < self._ROTATION_POLL_LIMIT:
                    self.set_timer(0.1, self._poll_rotation_flush)
                    return
                log.warning(
                    "Rotation flush timed out after %ds",
                    self._rotation_poll_count // 10,
                )
            # Reap the completed futures
            self._batch.reap()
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

        # A.1a: bump-then-snapshot the rebuild generation for this dispatch.
        self._rebuild_generation += 1
        _generation = self._rebuild_generation

        tee_sample_rate = self._aggregate_sample_rate()

        def build_recorders(*args, **kwargs):
            return self._build_recorders_for_segment(
                *args,
                tee_active=self._sys_tee_active,
                aggregate_sample_rate=tee_sample_rate,
                **kwargs,
            )

        def _blocking():
            # Worker thread — blocking only. Body lives in capture.py.
            built = capture.finalize_rotation_worker(
                old_mic_recorder,
                old_sys_capture,
                build_recorders,
                next_seg,
                mic_device_id,
                tap_handle,
                defer_sys_stop=self._sys_tee_active,
            )
            return built.mic_recorder, built.sys_capture

        def _done(result) -> None:
            try:
                mic_recorder, sys_capture = result

                if _generation != self._rebuild_generation:
                    # A.1a: state moved on (another rebuild started, or the
                    # app is quitting) while this worker was in flight —
                    # discard the stale install. `finally` below still
                    # clears `_rotation_pending`.
                    log.info(
                        "Segment rotation result stale (generation %d != "
                        "%d) — discarding install",
                        _generation,
                        self._rebuild_generation,
                    )
                    # A.1b: tear down the built-but-not-installed recorders
                    # off-loop instead of leaking them.
                    self._discard_off_loop(
                        lambda: self._discard_resources(mic_recorder, sys_capture),
                        label="finalize_rotation",
                    )
                    return

                # Write boundary event (transcript flush has already landed).
                self._session.write_segment_boundary(
                    self._current_segment, self._elapsed
                )

                # Commit the segment bump + swap in the new recorders.
                self._current_segment = next_seg
                self._audio_recorder = mic_recorder
                self._sys_capture = sys_capture
                self._set_far_sink_target(sys_capture)
                self._stop_replaced_sys_capture_off_loop(
                    old_sys_capture,
                    sys_capture,
                    label="finalize_rotation",
                )
                # Fresh sys instance: clear its per-instance alive-run clock so
                # a matured _sys_capture_alive_since from the replaced instance
                # can't reset the give-up budget on the new one's first tick.
                self._sys_capture_alive_since = None

                # Re-apply current mute state (builder doesn't — it's worker-safe
                # and touches no self.* state).
                if self._mic_muted and self._audio_recorder is not None:
                    self._audio_recorder.pause()
                if self._sys_muted and self._sys_capture is not None:
                    self._sys_capture.pause()

                # Reset batch window starts, divider timer, and sys holdoff.
                self._batch.reset_windows(self._elapsed)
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
            _blocking,
            _done,
            on_error=_err,
            discard=lambda result: self._discard_resources(*result),
            label="finalize_rotation",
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

    def _warn_transcript(self, message: str, *, dedup_key: str | None = None) -> None:
        """Write a WARNING line to both the transcript display and session JSONL.

        ``dedup_key`` folds consecutive same-category warnings into one ``(\u00d7N)``
        overlay line even when the message text varies; each event is still
        recorded verbatim in the session JSONL.
        """
        timestamp = datetime.now().strftime("%H:%M:%S")
        styled_line = (
            f"[bold yellow][WARNING][/bold yellow]"
            f" [dim]{timestamp}[/dim] \u2014 {message}"
        )
        self._write_overlay(styled_line, source_label="warn", dedup_key=dedup_key)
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
        """Detect audio device change or loss and restart stream.

        2026-07-23 follow-up (TASKS.md): wires ``has_received_callback`` into
        the liveness decision, mirroring ``_check_sys_capture_loss`` /
        ``_recover_aec_if_dead`` — both require ``is_alive/has_received_
        callback``-style proof before treating a capture as healthy, because
        ``seconds_since_last_callback`` returns a hardcoded ``0.0`` sentinel
        (masked as "not stale") until the very first real callback arrives
        (see ``AudioRecorder.seconds_since_last_callback``). Without this,
        a mic that never produces a single callback — dead from the start —
        looks permanently healthy and this watchdog never fires.

        This is NOT a naive port of the AEC/sys AND-gate: ``AudioRecorder``
        has no ``is_alive`` and, unlike ``SystemAudioCapture.restart_stream``,
        its own ``restart_stream()`` DOES stamp ``_last_callback_time`` to a
        real timestamp (recorder.py), so ``stale`` alone already self-resolves
        correctly after any restart. But ``restart_stream()`` also resets
        ``has_received_callback`` to False, and real callbacks take a moment
        to resume — a literal ``stale < threshold and has_received_callback``
        gate would flag that gap as loss on the very next tick and restart
        again, storming forever. The fix mirrors the OTHER half of the AEC/
        sys pattern instead: a per-instance warm-up clock
        (``AudioRecorder._start_monotonic``, stamped fresh in ``start()``/
        ``restart_stream()``) gives an unproven stream the same widened
        ``threshold`` grace before it's flagged, exactly as
        ``_check_sys_capture_loss`` grades against ``sys_capture.
        _start_monotonic``. Once ``has_received_callback`` is True, behavior
        is unchanged from before this fix (plain staleness check).

        2026-07-31 follow-up (#37 fast-detect): a valid-pointer stream
        (``is_stream_active`` True, ``is_stream_dead`` False) can silently
        stop delivering callbacks — device wedged / driver stall — with no
        exception. That was previously caught only by the slow
        ``_DEVICE_LOSS_THRESHOLD`` staleness path below. ``callback_stalled``
        adds a faster, distinct probe for exactly that case, gated to fire
        only once the session warm-up window has elapsed (BT mics
        legitimately stall for seconds while warming up). State-machine
        transition table (post warm-up; pre warm-up always suppresses
        ``callback_stalled``). Columns: chg=device_changed,
        dead=stream_dead, cb=has_callback, act=is_stream_active,
        CST=_CALLBACK_STALL_THRESHOLD, DLT=_DEVICE_LOSS_THRESHOLD::

            chg dead cb  act  stale     -> action
            T   *    *   *    *         -> restart (device_changed)
            F   T    *   *    *         -> restart (#34 stream_dead)
            F   F    F   *    vs grace  -> restart past warm-up grace
                                           (not-has_callback branch)
            F   F    T   T    >= CST    -> restart (#37 callback_stalled,
                                           POST warm-up only)
            F   F    T   T    <  CST    -> no-op (healthy)
            F   F    T   F    >= DLT    -> restart (slow staleness else)
            F   F    T   F    <  DLT    -> no-op (healthy)

        ``callback_stalled`` is additive only: it is computed as False
        whenever ``not has_callback`` or ``stream_dead`` or pre-warm-up, so
        every existing branch (device_changed, #34 stream_dead, the
        not-has_callback warm-up grace, and the plain slow-staleness path)
        is reachable and behaves exactly as before for streams it doesn't
        apply to. Raw ``AudioRecorder`` only -- deliberately NOT extended to
        AEC/sys aggregates (faster aggregate restarts amplify the confirmed
        tier-1/tier-2 mutual-kill, and ``EchoCancelledCapture`` is stubbed
        ``is_alive=False`` in conftest.py so no hermetic test would catch a
        regression there).
        """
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
        # The callback-staleness path below (stale `seconds_since_last_callback`
        # with an unchanged device count) now ALSO routes its plain
        # `restart_stream()` off-loop (see the note further down) — the "still
        # on-loop, separate follow-up" gap this comment used to flag was
        # closed 2026-08-01 after it froze the TUI on live hardware (see
        # TASKS.md).
        if self._rotation_pending:
            # A teardown/rebuild worker (device switch, rotation, sys-focus,
            # device-refresh, or this function's own off-loop restart) owns
            # the recorders right now. Touching them here would race it.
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
        has_callback = self._audio_recorder.has_received_callback
        # #34 fast-detect: a PortAudio reinit (forced by create_mic_tap_
        # aggregate/create_system_tap on a device-cache miss, audio_tap.py)
        # can kill this raw stream during the tier-2 AEC rebuild path
        # (_recover_aec_if_dead) without changing the net device count —
        # the aggregate it creates AND destroys nets zero, so the topology-
        # rebuild early-return above never fires and this plain-restart
        # branch is the only recovery. is_stream_dead probes .active and
        # catches that case immediately instead of waiting out `threshold`
        # below. Additive only: a slow-but-alive stream (.active==True,
        # no exception) still gets stream_dead=False and is still governed
        # by the ordinary staleness threshold beneath it.
        stream_dead = self._audio_recorder.is_stream_dead

        # CoreAudio/Bluetooth mics can yield one callback then stall for seconds
        # while warming up. Grade this recorder from its own start clock so a
        # mid-session rebuild gets the same grace as a cold start. The same
        # threshold covers both the already-proven stale branch and the
        # never-proven callback branch below.
        threshold = self._warmup_threshold(
            self._audio_recorder._start_monotonic, time.monotonic()
        )
        # The fast detector must use the same per-instance warm-up boundary as
        # the slow detector. Session age is unrelated to a replacement stream
        # and would restart a healthy new recorder during an old session.
        warmed_up = threshold == self._DEVICE_LOSS_THRESHOLD

        # #37 fast-detect: valid pointer (not stream_dead), proven alive at
        # least once (has_callback), positively reports active, but has
        # gone quiet for >= the SHORTER _CALLBACK_STALL_THRESHOLD. Computed
        # only post-warm-up (see docstring table) so a BT mic's legitimate
        # warm-up stall is never misclassified as cessation.
        callback_stalled = (
            warmed_up
            and has_callback
            and not stream_dead
            and self._audio_recorder.is_stream_active
            and stale >= self._CALLBACK_STALL_THRESHOLD
        )

        if (
            not device_changed
            and stale < threshold
            and has_callback
            and not stream_dead
            and not callback_stalled
        ):
            return
        if not device_changed and not has_callback and not stream_dead:
            # Not yet proven alive this instance (mirrors _check_sys_capture_
            # loss's cold-start grace) — grade against this recorder's own
            # warm-up clock rather than `stale`, which is masked to 0.0 until
            # the first real callback ever arrives.
            now = time.monotonic()
            if now - self._audio_recorder._start_monotonic < threshold:
                return
        if device_changed:
            log.warning("Default audio device changed — restarting stream")
            self._warn_transcript("Audio device changed — switching to new default mic")
        elif stream_dead:
            log.warning(
                "Raw mic stream pointer invalid (PortAudio reinit) — "
                "restarting immediately"
            )
            self._warn_transcript("Audio device lost — reconnecting to default mic")
        elif callback_stalled:
            log.warning(
                "Raw mic callbacks ceased (stream active, %.1fs since last "
                "callback) — restarting",
                stale,
            )
            self._warn_transcript("Audio device lost — reconnecting to default mic")
        elif not has_callback:
            log.warning(
                "No audio callback received within %.1fs of stream start — "
                "attempting stream restart",
                threshold,
            )
            self._warn_transcript("Audio device lost — reconnecting to default mic")
        else:
            log.warning(
                "No audio callback for %.1fs (threshold %.1fs) — "
                "attempting stream restart",
                stale,
                threshold,
            )
            self._warn_transcript("Audio device lost — reconnecting to default mic")
        # 2026-08-01 (live hardware freeze, reproduced 2x): restart_stream()
        # calls sd.InputStream(...), which was assumed cheap (a plain reopen,
        # not an aggregate rebuild) and left on-loop like the topology-
        # change branch above already routes off-loop. Directly after a
        # PortAudio reinit (audio_tap's cache-miss fallback, or the AEC
        # rebuild path), sd.InputStream() can BLOCK for tens of seconds
        # instead of returning quickly — on the Textual event-loop thread,
        # that freezes the whole TUI (INV-3). Route it through the same
        # off-loop worker the topology-change/AEC-tier-2 paths already use;
        # _rotation_pending (set before dispatch) blocks every other tick
        # check from touching the recorder while the restart is in flight.
        self._rotation_pending = True
        recorder = self._audio_recorder

        def _blocking():
            recorder.restart_stream()

        def _done(_result) -> None:
            self._rotation_pending = False
            self._set_status("Mic reconnected")

        def _err(exc) -> None:
            self._rotation_pending = False
            log.exception("Failed to restart audio stream")
            self._set_status(f"Mic reconnect failed: {exc}", error=True)

        self._run_teardown_off_loop(
            _blocking, _done, on_error=_err, label="raw_mic_restart"
        )

    def _check_sys_capture_loss(self) -> None:
        """Recover the standalone sys-audio capture when it has gone dead mid-session.

        2026-07-23 sys-audio-silent-death fix, Task A.2. Root cause: the
        standalone sys-only Process Tap (``self._tap_handle`` /
        ``self._sys_capture``, used for archival) is rebuilt differently from
        the mic+tap AEC aggregate on a mid-session device-topology refresh.
        ``_sync_audio_devices_if_stale`` runs ``devices.refresh_devices()``
        (which opens a fresh sys stream against a re-resolved index) and THEN
        ``_build_fresh_aec()`` — whose new ``EchoCancelledCapture`` typically
        constructs a brand-new mic+tap aggregate not yet in PortAudio's
        device cache, forcing a SECOND ``sd._terminate()``/``sd._initialize()``
        cycle. That second re-init silently kills every other already-open
        ``sounddevice`` stream in the process (proven by
        ``scripts/repro_portaudio_reinit_kills_streams.py``) — including the
        sys stream ``refresh_devices()`` just opened moments earlier. The raw
        mic recorder suffers the identical kill but recovers because
        ``_check_device_loss`` is already wired into ``_tick`` and calls its
        own ``restart_stream()``; the sys capture had no equivalent watchdog,
        so once killed it stayed silent for the rest of the session (owner
        hardware test, 2026-07-23, ``audio_sys_seg3.flac`` = 114-byte empty
        FLAC container).

        Single-tier recovery (deliberately, unlike AEC's two-tier design):
        ``revalidate_tap_index(self._tap_handle)`` re-scans the tap's
        PortAudio index by name (cheap, on-loop, no CoreAudio object
        touched) and ``SystemAudioCapture.restart_stream()`` reopens ONLY
        the sys capture's own stream against that index — mirroring
        ``_check_device_loss`` calling the raw recorder's ``restart_stream()``
        directly for the identical class of same-topology callback-staleness
        stall. There is no tier-2 full tap rebuild here: nothing else shares
        this tap's CoreAudio object the way the raw mic shares AEC's
        aggregate, so there is no disruptive-churn hazard to defer against,
        and the plan deliberately scopes a full ``rebuild_system_tap()``
        escalation out of this task pending the owner hardware re-test
        (Task A.3) confirming whether the lighter recovery is sufficient.

        Cold-start / warm-up grace: mirrors ``_check_device_loss``'s and
        ``_recover_aec_if_dead``'s 10s leniency during the first 10 seconds
        of a session, applied against THIS capture instance's own
        ``_start_monotonic`` (per-instance only — deliberately NOT also
        gated on session ``_elapsed``; the two are mutually exclusive and
        only the per-instance one is correct once the capture has already
        been restarted mid-session).

        Give-up backstop: mirrors ``_aec_full_rebuild_failures`` /
        ``_AEC_MAX_REBUILD_ATTEMPTS`` / ``_aec_recovery_abandoned``. Counts
        consecutive recovery attempts (revalidate+restart, or a failed
        revalidate alone) that have not yet reached a confirmed-alive
        capture; once it reaches ``_SYS_CAPTURE_MAX_RECOVERY_ATTEMPTS``,
        recovery is abandoned for the rest of THIS session — no more
        attempts, one clearly distinct warning naming the audio menu as a
        manual fallback (SR-4: a named scope boundary, not a dead end).
        The counter resets only after a SUSTAINED alive-run
        (``_sys_capture_alive_since`` held ``_RECOVERY_STABLE_SECONDS``), NOT
        on the first alive tick: the 2026-07-23 BT-output-switch storm made
        this capture flap (briefly revive after each restart, then die again
        within a couple seconds — sys and AEC recovery killing each other's
        Process-Tap aggregate stream), and an instant reset let each brief
        revival zero the counter so it never gave up. A genuine recovery
        stays alive and resets the budget; ``_start_recording`` resets both
        it and the abandon latch for a genuinely new session.
        """
        if self.state is not AppState.RECORDING or self._rotation_pending:
            return
        if not self._sys_standalone_active:
            return
        if self._sys_muted:
            return
        if self._sys_capture_recovery_abandoned:
            return

        sys_capture = self._sys_capture
        if sys_capture is None:
            return

        now = time.monotonic()
        # Grade this capture from its own start clock. A replacement capture
        # must not inherit the session's already-expired warm-up window.
        threshold = self._warmup_threshold(sys_capture._start_monotonic, now)

        if sys_capture.is_alive and sys_capture.has_received_callback:
            # Task B.1 (2026-07-23 BT-switch diagnostics): transition-only
            # is_alive-flip logging. Fires once, only on a False->True flip
            # of the combined "proven alive" reading -- never on every
            # steady-state alive tick, and distinct in wording from the
            # "confirmed alive" line below. Schema: tag=<sys|aec>
            # event=alive_flip from=<bool> to=<bool> t=<time.monotonic()
            # seconds, ms precision> -- lets this watchdog's and the AEC
            # watchdog's independent log lines be interleaved on one
            # timeline by timestamp. See _recover_aec_if_dead's mirrored
            # block for the AEC-side analogue.
            if self._sys_capture_last_alive_state is False:
                log.debug(
                    "watchdog tag=sys event=alive_flip from=False to=True t=%.3f",
                    now,
                )
            self._sys_capture_last_alive_state = True
            # Flap-aware reset (2026-07-23 BT-switch storm): a brief revival
            # that dies again within _RECOVERY_STABLE_SECONDS must NOT clear
            # the give-up budget, or a capture that keeps flapping every few
            # seconds resets the counter every cycle and never gives up. Only
            # a SUSTAINED alive-run clears it.
            if self._sys_capture_alive_since is None:
                self._sys_capture_alive_since = now
                if self._sys_capture_recovery_failing:
                    log.debug("Sys capture confirmed alive after recovery attempt")
            elif now - self._sys_capture_alive_since >= self._RECOVERY_STABLE_SECONDS:
                self._sys_capture_recovery_failing = False
                self._sys_capture_recovery_failures = 0
            return
        # Not alive this tick — transition-only flip logging (see above),
        # then restart the stability clock so a later brief revival counts
        # from scratch (a flap never matures the clock).
        if self._sys_capture_last_alive_state is True:
            log.debug(
                "watchdog tag=sys event=alive_flip from=True to=False t=%.3f",
                now,
            )
        self._sys_capture_last_alive_state = False
        self._sys_capture_alive_since = None
        if now - sys_capture._start_monotonic < threshold:
            # Still within this instance's own warm-up window.
            return

        # Task B.1 settle-grace: if the SIBLING AEC aggregate was restarted
        # earlier THIS tick and this sys capture was alive at tick start, its
        # death is attributable to that restart (mutual kill) — defer one tick
        # to let it settle. Full no-op (CV-3): no backoff stamp, no give-up
        # increment, no warn. Placed before the backoff stamp (CV-2) so the
        # unstamped timer retries next tick. NOT deferred if it was already dead
        # at tick start (independent death — CV-1). (Given _tick's sys→aec order
        # this sys-side branch is currently dormant — "aec" is never yet in the
        # ledger when sys runs — but the primitive is coded symmetrically so it
        # stays correct if the tick order ever changes.)
        if "aec" in self._tick_restarted_aggregates and self._tick_start_alive["sys"]:
            log.debug(
                "watchdog tag=sys event=settle_defer (sibling aec restarted this tick)"
            )
            return

        if now - self._last_sys_capture_recovery_time < self._DEVICE_LOSS_THRESHOLD:
            return
        self._last_sys_capture_recovery_time = now

        # INV-6: surface the drop so a silently-dead sys capture can't hide
        # as a clean-looking (but empty) archive. Warn-once per episode.
        if not self._sys_capture_recovery_failing:
            self._sys_capture_recovery_failing = True
            log.warning(
                "System audio capture went dead mid-session — attempting recovery"
            )
            self._warn_transcript("System audio dropped — recovering capture")
        else:
            log.debug(
                "Sys capture recovery retry (still dead since last episode start)"
            )

        if (
            self._sys_capture_recovery_failures
            >= self._SYS_CAPTURE_MAX_RECOVERY_ATTEMPTS
        ):
            if not self._sys_capture_recovery_abandoned:
                self._sys_capture_recovery_abandoned = True
                log.warning(
                    "System audio failed to recover after %d attempts — "
                    "staying silent for the rest of this session",
                    self._sys_capture_recovery_failures,
                )
                self._warn_transcript(
                    "System audio failed to recover after multiple attempts — "
                    "reselecting the source from the audio menu (Ctrl+V) may "
                    "recover it"
                )
            return
        self._sys_capture_recovery_failures += 1

        if self._tap_handle is None:
            return

        from scarecrow.audio_tap import revalidate_tap_index

        new_handle = revalidate_tap_index(self._tap_handle)
        if new_handle is None:
            # PM-4: a failed revalidation is NOT a device index to restart
            # against — counted above as a failed attempt; skip the restart
            # this tick and retry (subject to backoff) on a later one.
            return
        self._tap_handle = new_handle
        # Keep _sys_device_id in lockstep with the handle (matches the two
        # other index-update sites, _sync_audio_devices_if_stale and
        # action_sys_focus) — otherwise a moved tap index stays excluded
        # from the Ctrl+V mic menu's name filter under its OLD index while
        # that index has since become a real, selectable mic.
        self._sys_device_id = new_handle.device_index

        # Task B.1: distinct "restart attempted" event, logged the instant
        # restart_stream() is called (not "confirmed alive" -- that's the
        # separate line above, fired on a LATER tick once liveness is
        # actually observed). Same schema as the alive-flip lines above.
        log.debug("watchdog tag=sys event=restart_call t=%.3f", now)
        # 2026-08-01 (live hardware freeze, reproduced 2x): see the matching
        # note in _check_device_loss — sd.InputStream() can block for tens
        # of seconds right after a PortAudio reinit, and this call was
        # on-loop (INV-3). Routed off-loop the same way; _rotation_pending
        # (set before dispatch) makes _recover_aec_if_dead's same-tick
        # settle-defer check redundant while the restart is in flight — it
        # now fully bails via its own _rotation_pending guard instead.
        self._rotation_pending = True
        device_index = new_handle.device_index

        on_phase = self._restart_phase_logger("sys")

        def _blocking():
            sys_capture.restart_stream(device_index, on_phase=on_phase)

        def _done(_result) -> None:
            self._rotation_pending = False
            self._tick_restarted_aggregates.add("sys")  # Task B.1 mutual-kill ledger

        def _err(exc) -> None:
            self._rotation_pending = False
            log.exception("Sys capture restart_stream failed")

        self._run_teardown_off_loop(
            _blocking, _done, on_error=_err, label="sys_capture_restart"
        )

    def _restart_phase_logger(self, tag: str) -> Callable[[str], None]:
        """Build an ``on_phase`` hook that times one capture's stream cycle.

        Task A.3 follow-up. Closing Task A.3 established WHAT happens: a
        tier-1 ``restart_stream()`` kills the *other* capture's independent
        CoreAudio process tap, bidirectionally, in 22 of 27 archived restarts
        where the sibling was demonstrably live (81%), with onset immediate
        (the observed 2.0s lag is exactly ``STALENESS_THRESHOLD_SECONDS``, so
        it measures the watchdog's resolution, not the kill's delay). Five
        survivals kept it from being universal, and each was the terminal
        restart of its flap.

        An 81%-with-immediate-onset rate is a race signature, but the log
        survey cannot prove that: a condition correlating with flap position
        (state accumulating across consecutive restarts, then resetting) fits
        the same data. Distinguishing them needs sub-second timing INSIDE the
        restart, which no archived log has.

        So this hook samples, at each phase boundary of the restarting
        capture's cycle, how stale the SIBLING's last callback is. If the
        sibling's clock stops between ``closed`` and ``opened`` -- the window
        where the shared tap is unclaimed -- the width of that window is the
        mechanism and it is a race. If it stops before ``pre_close`` even
        returns, it is not.

        ``_audio_recorder`` (the raw mic) is sampled too, as a control: it is
        a physical device that always clocks, so raw staying fresh while a
        tap capture stalls separates tap-specific disruption from a
        process-global PortAudio event.

        Diagnostic only -- DEBUG-level, no behavioural effect, and the
        callee suppresses anything this raises.
        """
        t0 = time.monotonic()
        sibling = "sys" if tag == "aec" else "aec"

        def _age(cap: object | None) -> float:
            # -1.0 distinguishes "absent / never delivered a callback" from a
            # genuinely fresh 0.0 -- seconds_since_last_callback returns 0.0
            # as its never-received sentinel on every capture class.
            if cap is None or not cap.has_received_callback:  # type: ignore[attr-defined]
                return -1.0
            return cap.seconds_since_last_callback  # type: ignore[attr-defined]

        def _log_phase(phase: str) -> None:
            now = time.monotonic()
            sib_cap = self._sys_capture if sibling == "sys" else self._aec_capture
            log.debug(
                "watchdog tag=%s event=restart_phase phase=%s t=%.3f dt_ms=%.1f "
                "sib=%s sib_age=%.3f raw_age=%.3f",
                tag,
                phase,
                now,
                (now - t0) * 1000.0,
                sibling,
                _age(sib_cap),
                _age(self._audio_recorder),
            )

        return _log_phase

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
        """Stamp the current AEC instance's warm-up clock and log the event.

        ``_aec_started_at`` is the anchor every AEC warm-up grace check is
        measured against (``_recover_aec_if_dead``: ``now -
        self._aec_started_at < threshold``), but until 2026-08-06 it was
        assigned at four sites and logged at none — so ``debug.log`` recorded
        when a capture first PROVED alive (``event=alive_flip from=False
        to=True``) with nothing to subtract it from. Warm-up duration was
        therefore not measurable from a log; it could only be approximated
        from the session banner, and only for a cold start.

        Emitting the stamp here closes that gap and follows the existing
        Task B.1 watchdog schema (``tag=<sys|aec> event=<name> t=<monotonic,
        ms precision>``) so these lines interleave with the ``alive_flip`` /
        ``restart_call`` / ``settle_defer`` lines on one timeline.

        ``reason`` names WHICH of the five reset paths ran — that distinction
        is what the cold-start grace turns on, since only ``cold_start`` has
        session-elapsed approximately equal to instance age. The other four
        reset a young clock at an arbitrary session elapsed. Note
        ``tier1_restart`` resets the clock WITHOUT constructing a new capture
        (the existing instance's stream is reopened in place), so it is the
        one reason where "instance age" means stream age, not object age.

        ``at`` lets a caller that already computed a ``time.monotonic()`` for
        the current tick pass it in, so the stamp lands on exactly that tick's
        clock rather than a few microseconds later — behavior-preserving for
        the tier-1 path, which stamped the tick's own ``now``.
        """
        self._aec_started_at = time.monotonic() if at is None else at
        log.debug(
            "watchdog tag=aec event=start reason=%s t=%.3f elapsed=%s",
            reason,
            self._aec_started_at,
            getattr(self, "_elapsed", None),
        )

    def _recover_aec_if_dead(self) -> None:
        """Recover the cleaned-mic AEC capture when it has gone dead mid-session.

        Two-tier design (2026-07-22 postmortem, TASKS.md Task 5.3). The FIRST
        fix attempt (``8ea48bd``, reverted ``c1b65b3``) always did a full
        CoreAudio aggregate rebuild (``destroy_mic_tap_aggregate`` ->
        ``create_mic_tap_aggregate``) on any dead capture. Owner hardware
        re-test found that rebuild disrupts the raw ``AudioRecorder``'s own
        independent PortAudio stream — which tripped ``_check_device_loss``'s
        own ``restart_stream()`` ~3s later, which re-killed the freshly-rebuilt
        AEC capture: a self-sustaining feedback loop (continuous warning
        storm, near-total transcription outage for the rest of the session).
        Root cause, confirmed later (2026-07-22 sys-audio-silence
        investigation): ``create_mic_tap_aggregate``'s new (always
        fresh-UID) aggregate is typically not yet in PortAudio's cached
        device list, so ``_find_sounddevice_index`` forces a full
        ``sd._terminate()``/``sd._initialize()`` cycle — and that reinit
        silently kills EVERY other already-open ``sounddevice`` stream in
        the process (proven by direct repro), not specifically "the same
        physical mic sub-device". It happened to hit the raw recorder here;
        the same mechanism was later found to just as easily kill
        ``SystemAudioCapture``'s independent stream instead.

        Tier 1 (default, on-loop, cheap): ``EchoCancelledCapture.restart_stream()``
        reopens ONLY the AEC's own audio stream against the aggregate that
        already exists — the aggregate device itself is never torn down or
        recreated, so it cannot disrupt the raw recorder's stream on the
        shared mic. Mirrors ``_check_device_loss`` calling the raw recorder's
        ``restart_stream()`` directly, on-loop, for the identical class of
        same-topology callback-staleness stall.

        Tier 2 (fallback, off-loop): the original full ``_build_fresh_aec``
        rebuild. Reached ONLY when there's no aggregate to restart against
        (``aec is None``) or tier 1's ``restart_stream()`` itself raises.
        Serialized against every other teardown by ``_rotation_pending`` and
        throttled by its OWN, much longer backoff (``_last_aec_full_rebuild_time``
        / ``_AEC_FULL_REBUILD_BACKOFF``, 30s) — deliberately independent of
        tier 1's fast ``_DEVICE_LOSS_THRESHOLD`` cadence, so a persistently-
        failing tier 1 (or ``aec is None``, meaning tier 1 never even runs)
        can't cause tier 2 to retry on that same short cadence. Without this
        separate backoff, a genuinely-wedged AEC (tier 1 permanently
        unavailable/failing) would re-trigger the full rebuild every time the
        shared ``_last_aec_recovery_time`` backoff elapses (~3s) — the exact
        storm cadence that caused the reverted regression, just gated by
        "tier 1 persistently fails" instead of "any dead detection". Tier 2
        is additionally DEFERRED (not just throttled) for one tick while the
        raw recorder's own stream also looks unsettled, to avoid dispatching
        the disruptive aggregate rebuild at the exact moment
        ``_check_device_loss`` might independently restart the raw stream on
        the same shared mic (the confirmed feedback-loop trigger).

        Cold-start / warm-up grace: mirrors ``_check_device_loss``'s 10s
        leniency during the first 10 seconds of a session — CoreAudio/
        Bluetooth mics can yield one callback then stall for seconds while
        warming up, on the identical shared-mic hardware the raw recorder's
        watchdog already tolerates. Applied uniformly to BOTH ways a capture
        can be "not yet proven alive": ``is_alive`` reading False (the normal
        one-callback-then-stall pattern tripping ``EchoCancelledCapture``'s
        own fixed ``STALENESS_THRESHOLD_SECONDS``, which has no cold-start
        widening of its own) and ``is_alive`` reading True but masked (no
        callback has EVER arrived, so ``seconds_since_last_callback``'s 0.0
        sentinel never trips staleness — mirrored from ``AudioRecorder``,
        added ahead of this fix in ``858253a``). Treating only the masked
        case leniently (and not the far more common "stalled after one
        callback" case) would fire tier 1 within ~2s of a normal warm-up,
        resetting the capture's own warm-up clock and potentially never
        letting it finish settling. Only a capture that is BOTH ``is_alive``
        AND has received a real callback counts as proven alive; past the
        grace window, anything else is treated as needing recovery.

        Give-up backstop (2026-07-22 architectural review): tier 2's 30s
        backoff prevents a STORM, but on its own would let a persistently-
        failing tier 1 (or ``aec`` staying ``None``) re-churn the shared
        aggregate every 30s for the rest of the session — a slow-motion
        recurrence of the exact disruption this whole design exists to
        eliminate, and one that reads as "occasional mystery glitches" in a
        log rather than a clean, diagnosable give-up. ``_aec_full_rebuild_failures``
        counts consecutive tier-2 rebuilds that never reached a confirmed-alive
        capture; once it reaches ``_AEC_MAX_REBUILD_ATTEMPTS``, recovery is
        abandoned for the rest of THIS session (``_aec_recovery_abandoned``) —
        no more tier-1 retries, no more tier-2 rebuilds, one clearly distinct
        warning.

        Flap give-up (2026-07-23 BT-output-switch storm): the tier-2 backstop
        above only fires when tier 2 is reached, but a Bluetooth output-route
        switch produced a failure mode that lives ENTIRELY in tier 1 — sys and
        AEC recovery each killing the OTHER Process-Tap aggregate's stream on
        restart, so each capture briefly revives (real callbacks) then dies
        again every ~2-4s, forever, purely via tier-1 ``restart_stream()``.
        Because the reset above used to fire on ANY confirmed-alive tick, each
        brief revival reset the budget and recovery never gave up. Two changes
        close this: (1) the give-up counters reset ONLY after a SUSTAINED
        alive-run (``_aec_alive_since`` held ``_RECOVERY_STABLE_SECONDS``), so
        a flap can't reset them; (2) ``_aec_recovery_failures`` counts tier-1
        restarts that never stayed alive, and at ``_AEC_MAX_RECOVERY_ATTEMPTS``
        trips the same abandon latch. A genuine recovery (stays alive) matures
        the clock and keeps its full budget; a genuinely-later unrelated death
        still starts from a clean count. A new session (``_start_recording``)
        resets all give-up state.
        """
        if self._mic_muted:
            return
        if self.state is not AppState.RECORDING or self._rotation_pending:
            return
        if self._aec_recovery_abandoned:
            # Recovery permanently gave up earlier this session (see the
            # give-up backstop below) — no more tier-1 retries, no more
            # tier-2 rebuilds. Stay on the raw mic for the rest of the
            # session; only a genuinely new session (_start_recording)
            # clears this latch.
            return

        aec = self._aec_capture
        now = time.monotonic()
        # Each comparison below grades a different capture. Keep the AEC
        # instance threshold separate from the raw recorder threshold used by
        # the tier-2 deferral check, and anchor both to their own clocks.
        threshold = self._warmup_threshold(self._aec_started_at, now)

        if aec is not None:
            if aec.is_alive and aec.has_received_callback:
                # Task B.1 (2026-07-23 BT-switch diagnostics): transition-only
                # is_alive-flip logging, mirroring _check_sys_capture_loss's
                # block (same schema: tag=<sys|aec> event=alive_flip
                # from=<bool> to=<bool> t=<time.monotonic(), ms precision>).
                # Fires once, only on a False->True flip -- never on every
                # steady-state alive tick -- and is distinct in wording from
                # the "confirmed alive" line below.
                if self._aec_last_alive_state is False:
                    log.debug(
                        "watchdog tag=aec event=alive_flip from=False to=True t=%.3f",
                        now,
                    )
                self._aec_last_alive_state = True
                # Real liveness observed (not just the 0.0-callback mask,
                # and not just is_alive with no confirmed callback). The give-
                # up counters reset ONLY after a SUSTAINED alive-run of
                # _RECOVERY_STABLE_SECONDS, not on the first alive tick:
                # otherwise a flap (brief revival then re-death every ~2-4s,
                # the 2026-07-23 BT-switch storm) resets the budget every
                # cycle and recovery never gives up. A capture that recovers
                # and STAYS alive matures the clock and gets its full attempt
                # budget back; a genuinely-later unrelated death still starts
                # from a clean count (the reset's original purpose is kept).
                if self._aec_alive_since is None:
                    self._aec_alive_since = now
                    if self._aec_recovery_failing:
                        log.debug("AEC confirmed alive after recovery attempt")
                elif now - self._aec_alive_since >= self._RECOVERY_STABLE_SECONDS:
                    self._aec_recovery_failing = False
                    self._aec_recovery_failures = 0
                    self._aec_full_rebuild_failures = 0
                return
            # Not alive this tick — transition-only flip logging (see above),
            # then restart the stability clock (a flap never matures it).
            if self._aec_last_alive_state is True:
                log.debug(
                    "watchdog tag=aec event=alive_flip from=True to=False t=%.3f",
                    now,
                )
            self._aec_last_alive_state = False
            self._aec_alive_since = None
            # Not yet proven alive — either not is_alive (the normal
            # one-callback-then-stall warm-up pattern tripping the fixed
            # STALENESS_THRESHOLD_SECONDS) or is_alive-but-masked (no
            # callback ever arrived). Both get the SAME cold-start/warm-up
            # grace against THIS instance's own start time.
            if now - self._aec_started_at < threshold:
                # Still within this instance's own warm-up window — be
                # lenient rather than treat a normal cold start as dead.
                return
            # A mic+tap aggregate can intentionally receive no callbacks until
            # far-end audio starts flowing. If its 0.0 staleness sentinel is
            # masking that idle state while the physical raw mic is healthy,
            # do not churn the aggregate at the warm-up boundary.
            raw = self._audio_recorder
            raw_is_healthy = (
                raw is not None
                and raw.has_received_callback
                and not raw.is_stream_dead
                and raw.seconds_since_last_callback
                < self._warmup_threshold(raw._start_monotonic, now)
            )
            if aec.is_alive and not aec.has_received_callback and raw_is_healthy:
                log.debug(
                    "AEC has no callback while raw mic is healthy — treating "
                    "the capture as idle"
                )
                return
            # else: grace elapsed and still not proven alive — fall through
            # and recover.

        # Task B.1 settle-grace: if the SIBLING sys capture was restarted earlier
        # THIS tick and this AEC aggregate was alive at tick start, its death is
        # attributable to that restart (mutual kill) — defer one tick to settle.
        # Full no-op (CV-3): no backoff stamp, no give-up increment, no warn.
        # Placed before the backoff stamp (CV-2) so the unstamped timer retries
        # next tick. NOT deferred if it was already dead at tick start
        # (independent death — CV-1 shared-kill keeps restarting it same tick).
        if "sys" in self._tick_restarted_aggregates and self._tick_start_alive["aec"]:
            log.debug(
                "watchdog tag=aec event=settle_defer (sibling sys restarted this tick)"
            )
            return

        if now - self._last_aec_recovery_time < self._DEVICE_LOSS_THRESHOLD:
            return
        self._last_aec_recovery_time = now

        # INV-6: the raw-mic fallback was silent (no poll-time warning); surface
        # the drop so a dead AEC can't hide as clean-sounding transcription.
        # Warn-once: only the first retry of a failure episode writes the
        # overlay/session-JSONL warning; a persistently-dead aggregate would
        # otherwise repeat it every backoff window for the rest of the session.
        if not self._aec_recovery_failing:
            self._aec_recovery_failing = True
            log.warning(
                "Signal-level AEC went dead mid-session — STT was falling back "
                "to the raw (uncancelled) mic; attempting recovery"
            )
            self._warn_transcript("Echo cancellation dropped — recovering cleaned mic")
        else:
            log.debug("AEC recovery retry (still dead since last episode start)")

        # Tier 1: lightweight in-place stream restart. Only possible when
        # there's an existing aggregate to restart against.
        if aec is not None:
            # Flap give-up (2026-07-23 BT-switch storm): tier 1's restart keeps
            # briefly reviving the capture, only for it to die again within
            # _RECOVERY_STABLE_SECONDS (sys and AEC recoveries killing each
            # other's aggregate stream in a ~2s ping-pong). Such restarts never
            # mature the stability clock above, so _aec_recovery_failures climbs
            # instead of resetting. Once it hits the cap, stop churning the
            # aggregate — the raw mic is the stable fallback — and warn once
            # with a message distinct from the ordinary dead-episode warning.
            # (Tier 2 has its OWN give-up counter; the flap never reaches it.)
            if self._aec_recovery_failures >= self._AEC_MAX_RECOVERY_ATTEMPTS:
                if not self._aec_recovery_abandoned:
                    self._aec_recovery_abandoned = True
                    log.warning(
                        "Signal-level AEC kept dropping after %d recovery "
                        "attempts (never stayed alive) — staying on raw mic "
                        "for the rest of this session",
                        self._aec_recovery_failures,
                    )
                    self._warn_transcript(
                        "Echo cancellation kept dropping — staying on raw mic "
                        "for the rest of this session"
                    )
                return
            # Task B.1: distinct "restart attempted" event, logged the
            # instant restart_stream() is called -- not "confirmed alive"
            # (the separate line above, fired on a LATER tick once liveness
            # is actually observed). Same schema as the alive-flip lines.
            log.debug("watchdog tag=aec event=restart_call t=%.3f", now)
            try:
                aec.restart_stream(on_phase=self._restart_phase_logger("aec"))
            except Exception:
                log.exception(
                    "AEC tier-1 restart_stream failed — falling back to a full rebuild"
                )
            else:
                self._tick_restarted_aggregates.add(
                    "aec"
                )  # Task B.1 mutual-kill ledger
                self._aec_recovery_failures += 1
                self._stamp_aec_started("tier1_restart", at=now)
                return

        # Tier 2: full off-loop aggregate rebuild — only reached when tier 1
        # isn't possible (no aggregate) or itself failed. Gated by its OWN,
        # deliberately much longer backoff — see class docstring note above
        # and _AEC_FULL_REBUILD_BACKOFF's definition. This must NOT reuse
        # _last_aec_recovery_time/_DEVICE_LOSS_THRESHOLD: those gate entry
        # into this method (and tier 1) on tier 1's fast cadence, and a
        # persistently-failing tier 1 (or aec is None) would otherwise let
        # tier 2 fire on that same ~3s cadence — the reverted regression.
        if now - self._last_aec_full_rebuild_time < self._AEC_FULL_REBUILD_BACKOFF:
            log.debug("AEC tier-2 rebuild throttled by full-rebuild backoff")
            return

        raw_threshold = (
            self._warmup_threshold(self._audio_recorder._start_monotonic, now)
            if self._audio_recorder is not None
            else self._DEVICE_LOSS_THRESHOLD
        )
        if self._audio_recorder is not None and (
            not self._audio_recorder.has_received_callback
            or self._audio_recorder.seconds_since_last_callback >= raw_threshold
        ):
            # The raw recorder's own watchdog (_check_device_loss) is stale
            # enough to restart its own stream on the SAME physical mic this
            # aggregate shares — rebuilding the aggregate concurrently is the
            # confirmed feedback-loop mechanism. Defer; a later tick retries
            # once the raw recorder has settled (or been restarted itself).
            log.debug(
                "AEC tier-2 rebuild deferred — raw recorder stream also unsettled"
            )
            return

        # Give-up backstop (2026-07-22 architectural review): if this many
        # consecutive tier-2 rebuilds have already happened without ever
        # reaching a confirmed-alive capture, tier 1's core assumption is
        # likely wrong for this hardware (restart_stream() doesn't actually
        # resume delivery) or the device itself is bad — either way, keep
        # rebuilding the shared aggregate every _AEC_FULL_REBUILD_BACKOFF
        # seconds for the rest of the session would just be a slower-motion
        # recurrence of the exact disruptive churn this two-tier design
        # exists to eliminate. Give up cleanly instead: stay on the raw mic,
        # warn once with a message distinct from the ordinary dead-episode
        # warning above so the transcript/log is unambiguous that recovery
        # gave up rather than went silently quiet.
        if self._aec_full_rebuild_failures >= self._AEC_MAX_REBUILD_ATTEMPTS:
            if not self._aec_recovery_abandoned:
                self._aec_recovery_abandoned = True
                log.warning(
                    "Signal-level AEC failed to recover after %d rebuild "
                    "attempts — staying on raw mic for the rest of this "
                    "session",
                    self._aec_full_rebuild_failures,
                )
                self._warn_transcript(
                    "Echo cancellation failed to recover after multiple "
                    "attempts — staying on raw mic for the rest of this "
                    "session"
                )
            return

        old_aec = self._aec_capture
        mic_muted = self._mic_muted
        cfg = self._cfg
        # Fall back to raw for the rebuild window (rotation_pending also
        # blocks drains); the worker owns old_aec teardown.
        self._rotation_pending = True
        self._aec_capture = None
        self._last_aec_full_rebuild_time = now
        self._aec_full_rebuild_failures += 1

        # A.1a: bump-then-snapshot the rebuild generation for this dispatch.
        self._rebuild_generation += 1
        _generation = self._rebuild_generation
        # In tee mode, no far callback can reach the archive while the old
        # aggregate is torn down and the rebuilt AEC stream opens. Account for
        # that interval explicitly; standalone sys recovery never enters this
        # path and therefore never emits an AEC tee-gap marker.
        _aec_gap_capture = self._start_aec_tee_gap()

        def _blocking():
            # Worker thread — blocking only (aggregate teardown/create + stream
            # open). Mirrors _sync_audio_devices_if_stale's AEC rebuild.
            return self._build_fresh_aec(
                old_aec,
                cfg,
                mic_muted,
                far_sink_holder=self._far_sink_holder,
            )

        def _done(fresh_aec) -> None:
            outcome = "completed"
            try:
                if _generation != self._rebuild_generation:
                    outcome = "stale"
                    # A.1a: state moved on while this worker was in flight —
                    # discard the stale install.
                    log.info(
                        "AEC recovery result stale (generation %d != %d) — "
                        "discarding install",
                        _generation,
                        self._rebuild_generation,
                    )
                    self._rotation_pending = False
                    self._clear_far_sink_target()
                    # A.1b: tear down the built-but-not-installed fresh_aec
                    # off-loop instead of leaking it.
                    self._discard_off_loop(
                        lambda: self._discard_resources(fresh_aec),
                        label="aec_recovery",
                    )
                    return
                self._aec_capture = fresh_aec
                self._remember_aggregate_sample_rate(fresh_aec)
                self._stamp_aec_started("recovery")
                # Fresh instance: its alive-run clock starts empty so it can't
                # inherit a matured _aec_alive_since from the replaced instance and
                # reset the give-up budget on its very first alive tick.
                self._aec_alive_since = None
                # _aec_recovery_failing is NOT reset here — construction can
                # succeed without raising yet the fresh capture still be a dead
                # end (bad device). The latch only clears once a later tick
                # observes real liveness (see the is_alive early-return above).
                self._set_far_sink_target(self._sys_capture)
                self._rotation_pending = False
            except Exception:
                outcome = "error"
                self._clear_far_sink_target()
                self._aec_capture = None
                self._rotation_pending = False
                raise
            finally:
                self._end_aec_tee_gap(_aec_gap_capture, outcome)

        def _err(exc) -> None:
            log.exception("AEC recovery rebuild failed", exc_info=exc)
            if _generation != self._rebuild_generation:
                self._clear_far_sink_target()
                log.info(
                    "AEC recovery error stale (generation %d != %d) — "
                    "discarding fallback install",
                    _generation,
                    self._rebuild_generation,
                )
                self._rotation_pending = False
                self._end_aec_tee_gap(_aec_gap_capture, "stale")
                return
            # Stay on the raw recorder; a later tick retries (after backoff).
            self._clear_far_sink_target()
            self._aec_capture = None
            self._rotation_pending = False
            self._end_aec_tee_gap(_aec_gap_capture, "error")

        try:
            self._run_teardown_off_loop(
                _blocking,
                _done,
                on_error=_err,
                discard=lambda fresh_aec: self._discard_resources(fresh_aec),
                label="aec_recovery",
            )
        except Exception as exc:
            _err(exc)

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
        self._batch.boundary_drain(
            self._stt_mic_source(), self._sys_capture, self._elapsed, check_busy=True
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
        ``sd._terminate``/``_initialize``, ``rebuild_system_tap``,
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
                    on_batch_result=self._batch.on_batch_result,
                    on_sys_batch_result=self._batch.on_sys_batch_result,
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
            self._recorded_keys.popitem(last=False)
        self._recorded_keys[key] = None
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
        self._batch.set_ignore_results(False)
        # Clear a prior session's bound method before constructing this
        # session's writer; the holder itself remains app-owned and stable.
        self._far_sink_holder.target = None

        # The tap handle is pre-created in __main__ (before PortAudio init).
        if self._sys_standalone_active and self._tap_handle is not None:
            self._sys_device_id = self._tap_handle.device_index
        elif self._sys_standalone_active:
            self._sys_audio_enabled = False
            log.warning("No tap handle — system audio disabled")

        try:
            self._session = Session(
                base_dir=self._cfg.DEFAULT_RECORDINGS_DIR,
                name=self._session_dir_name,
                cfg=self._cfg,
            )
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

        if self._sys_standalone_active and self._tap_handle is not None:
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
            # A brand-new session gets a clean slate on the sys-capture
            # give-up backstop too — scoped to THIS session's recovery
            # attempts, not persisted across sessions (mirrors the AEC
            # give-up reset below).
            self._last_sys_capture_recovery_time = 0.0
            self._sys_capture_recovery_failing = False
            self._sys_capture_recovery_failures = 0
            self._sys_capture_recovery_abandoned = False
            self._sys_capture_alive_since = None

        if self._sys_tee_active:
            from scarecrow.sys_audio import SystemAudioCapture

            if self._mic_tap_handle is None:
                log.error(
                    "Tee system audio unavailable: mic+tap aggregate creation "
                    "failed; no standalone fallback (INV-6)"
                )
                self._show_error(
                    "System audio unavailable in tee mode (aggregate failed; INV-6)"
                )
            else:
                try:
                    sample_rate = getattr(self._mic_tap_handle, "sample_rate", None)
                    if sample_rate is None:
                        raise ValueError("mic+tap aggregate has no sample rate")
                    self._tee_sample_rate = int(sample_rate)
                    self._sys_capture = SystemAudioCapture(
                        output_path=self._session.audio_sys_path,
                        sample_rate=self._tee_sample_rate,
                    )
                    self._sys_capture._gain = self._cfg.SYS_GAIN
                    # Start the writer before the AEC stream can deliver its
                    # first aggregate callback.
                    self._sys_capture.start()
                    self._set_far_sink_target(self._sys_capture)
                except Exception:
                    log.exception(
                        "Failed to start aggregate-fed system audio capture (INV-6)"
                    )
                    self._sys_capture = None
                    self._set_far_sink_target(None)
            self._sys_capture_alive_since = None

        # Signal-level AEC (Stage C) — construct the cleaned-mic capture after
        # the raw recorder + tap exist. INV-4: start() never raises; on any
        # failure is_alive stays False and STT routes through the raw recorder
        # for this session. AEC never blocks recording.
        self._aec_capture = EchoCancelledCapture(
            cfg=self._cfg,
            mic_tap_handle=self._mic_tap_handle,
            far_sink_holder=self._far_sink_holder,
        )
        self._mic_tap_handle = None  # one-shot: consumed above
        self._aec_capture.start()
        self._remember_aggregate_sample_rate(self._aec_capture)
        self._stamp_aec_started("cold_start")
        self._aec_recovery_failing = False
        # A brand-new session gets a clean slate on the give-up backstop
        # too — it is scoped to the CURRENT session's recovery attempts,
        # not persisted across sessions.
        self._aec_full_rebuild_failures = 0
        self._aec_recovery_failures = 0
        self._aec_alive_since = None
        self._aec_recovery_abandoned = False
        if self._aec_capture.is_alive:
            log.info("Signal-level AEC active — STT routed through cleaned mic")
        else:
            log.warning("AEC start failed — STT stays on raw mic (INV-4)")
            self._set_status("AEC unavailable — using raw mic")

        # Baseline the live CoreAudio device topology so a mid-session hot-plug
        # (e.g. a Bluetooth disconnect) or a same-count UID swap is detectable
        # when the menu next opens.
        self._snapshot_device_topology()

        self._batch_timer = self.set_interval(
            self._cfg.VAD_POLL_INTERVAL_MS / 1000,
            self._on_vad_poll,
        )
        self._recording_start_time = time.monotonic()
        self._elapsed = 0
        # Fresh session: force the next _stt_mic_source call to log its
        # resolution (#25 diagnostic), even if the last session ended on the
        # same source kind.
        self._stt_source_kind = None
        self._pending_raw_flush = False
        self._batch.reset_windows(0)
        self._batch_countdown = BATCH_INTERVAL_SECONDS
        self._word_count = 0
        self.state = AppState.RECORDING
        self._tick_timer.resume()
        self._set_status("")

        # Apply initial mute state from launch flags
        if self._mic_muted and self._audio_recorder is not None:
            self._audio_recorder.pause()
            if self._aec_capture is not None:
                self._aec_capture.pause(mic=True, far=False)
            self._write_mute_event("mic", True)
        if self._sys_muted:
            if self._sys_tee_active and self._aec_capture is not None:
                self._aec_capture.pause(mic=False, far=True)
            elif self._sys_capture is not None:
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

    def _stt_mic_source(self) -> AudioRecorder | EchoCancelledCapture | None:
        """Resolve which capture object feeds the STT mic slot right now.

        The single chokepoint (CR-3) every mic drain routes through: the
        AEC-cleaned capture when healthy, else the raw AudioRecorder
        (fallback — INV-4/INV-6). One liveness check governs
        poll, boundary, pause, flush, mute, and shutdown drains alike.

        Liveness is ``is_alive AND has_received_callback`` — the SAME compound
        predicate ``_recover_aec_if_dead`` uses (see there, ~line 1635, and
        the note at ``__init__``). ``is_alive`` alone is not sufficient:
        ``restart_stream()`` stamps ``_last_callback_time = now`` before any
        real callback arrives, so a capture that was reopened but "never
        stayed alive" reads ``is_alive`` True (staleness < 2s) while
        ``has_received_callback`` is still False. During the active-recovery
        FLAP (each ~2s window right after a ``restart_stream`` call), routing
        on ``is_alive`` alone handed STT that not-yet-warm capture — no audio —
        AND let ``_discard_raw_if_aec_alive`` wipe the raw fallback each tick.
        Matching the watchdog's predicate closes that flap-window hazard.

        NOTE (#25, still open): this does NOT by itself explain the
        rest-of-session mic silence observed in ``17-19-32``. After the tier-1
        give-up, ``restart_stream`` stops being called, ``_last_callback_time``
        ages past the 2s staleness threshold within seconds, and ``is_alive``
        goes False — so the OLD ``is_alive``-only predicate already routed to
        the raw recorder through the silent stretch, yet the mic produced zero
        frames. The remaining suspect is the raw ``AudioRecorder`` itself
        delivering nothing once the shared VPIO aggregate has failed; the
        source-flip DEBUG log below is instrumentation to settle that on the
        next ``--debug`` capture.
        """
        aec = self._aec_capture
        if aec is not None and aec.is_alive and aec.has_received_callback:
            resolved: AudioRecorder | EchoCancelledCapture | None = aec
            kind = "aec"
        else:
            resolved = self._audio_recorder
            kind = "raw"
        if kind != self._stt_source_kind:
            rec = self._audio_recorder
            log.debug(
                "STT mic source -> %s (aec: alive=%s callback=%s | "
                "raw: callback=%s stale=%.2fs)",
                kind,
                None if aec is None else aec.is_alive,
                None if aec is None else aec.has_received_callback,
                None if rec is None else rec.has_received_callback,
                -1.0 if rec is None else rec.seconds_since_last_callback,
            )
            if kind == "aec" and self._stt_source_kind == "raw":
                # PM-3 flush-on-handoff: the raw recorder was just the STT
                # source and may hold un-submitted fallback-window audio
                # (AEC never saw it). Flush it once via
                # _discard_raw_if_aec_alive instead of discarding it.
                self._pending_raw_flush = True
            self._stt_source_kind = kind
        return resolved

    def _on_vad_poll(self) -> None:
        """Poll for silence boundaries (parakeet backend)."""
        if self.state is AppState.RECORDING and not self._rotation_pending:
            # Sys drains before mic (retained ordering: the sys line lands
            # before the mic line for a given window). Mic bleed is cancelled
            # upstream by AEC, so there is no transcript-level echo check.
            self._batch.poll_drain(
                self._stt_mic_source(), self._sys_capture, self._elapsed
            )
            # PM-3: when AEC is the live STT source, drop the raw recorder's
            # STT buffer each tick so it stays bounded and never
            # double-transcribes. When AEC is dead/rebuilding the raw recorder
            # IS the fallback source — leave its buffer intact.
            self._discard_raw_if_aec_alive()
        # Always update buffer age display (show whichever source has more)
        rec = self._stt_mic_source()
        mic_buf = float(rec.buffer_seconds) if rec else 0.0
        sys_buf = float(self._sys_capture.buffer_seconds) if self._sys_capture else 0.0
        self._batch_countdown = int(max(mic_buf, sys_buf))
        self._sync_info_bar()

    def _discard_raw_if_aec_alive(self) -> None:
        """Drop the raw recorder's STT buffer when AEC is the live source (PM-3).

        The raw AudioRecorder keeps capturing for the archive + meter (WR-1)
        regardless; only its *STT* buffer (ChunkBuffer) is dropped here, and
        only while AEC is actually the source. Draining the STT buffer does not
        touch the archive file. No-op when AEC is dead/rebuilding so the raw
        recorder stays a complete fallback source, or when mic-muted.

        Liveness must match ``_stt_mic_source`` exactly (``is_alive AND
        has_received_callback``): if this wipes the raw buffer while
        ``_stt_mic_source`` has already fallen back to the raw recorder, the
        fallback source is destroyed every tick and the mic goes silent
        (2026-07-24 bug — see ``_stt_mic_source``). Only wipe the raw buffer
        while the AEC is genuinely delivering audio and therefore genuinely
        the STT source.

        Flush-on-handoff (2026-08-01 bugfix): on the ONE tick right after
        ``_stt_mic_source`` flips raw->aec (``_pending_raw_flush``), the raw
        buffer holds whatever fallback-window audio accumulated while AEC was
        still warming up — AEC never captured it, so a plain discard here was
        genuine data loss (the owner's 2026-08-01 manual test lost ~20s of
        speech this way — see TASKS.md). That one buffer is submitted through
        the normal mic path instead of dropped. Every subsequent tick (flag
        already consumed) goes back to a plain discard: once AEC is the
        settled source, the raw buffer only mirrors what AEC already
        captured, and submitting it too would double-transcribe.
        """
        if self._mic_muted:
            return
        aec = self._aec_capture
        rec = self._audio_recorder
        if (
            aec is not None
            and aec.is_alive
            and aec.has_received_callback
            and rec is not None
        ):
            if self._pending_raw_flush:
                self._pending_raw_flush = False
                audio = None
                with contextlib.suppress(Exception):
                    audio = rec.drain_buffer()
                if audio is not None and len(audio) > 0:
                    log.info(
                        "AEC handoff — flushing %d raw fallback samples "
                        "through mic submit instead of discarding (PM-3)",
                        len(audio),
                    )
                    self._batch.submit("mic", audio, self._elapsed)
                return
            with contextlib.suppress(Exception):
                rec.drain_buffer()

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
            # Sys drains before mic — mirrors _on_vad_poll's ordering (sys line
            # before mic line for a given window). Mic bleed is cancelled
            # upstream by AEC; no transcript-level echo check remains.
            # Force-flushes any remaining pre-pause audio that VAD couldn't
            # drain (e.g. speech without a silence boundary), preventing
            # stale audio from contaminating post-resume transcription. Sys
            # is flushed+submitted before mic (echo ordering). Each source is
            # gated by its own per-source busy check inside submit() (via
            # the coordinator's internal reap) rather than the shared future
            # set — a busy mic slot can no longer cause the sys buffer to be
            # silently discarded, and vice versa.
            self._batch.pause_drain(
                self._stt_mic_source(), self._sys_capture, self._elapsed
            )
            self.state = AppState.PAUSED
            if self._sys_capture is not None:
                try:
                    self._sys_capture.pause()
                except Exception:
                    log.warning("Failed to pause system audio", exc_info=True)
            if self._audio_recorder is not None:
                try:
                    self._audio_recorder.pause()
                except Exception as exc:
                    log.exception("Failed to pause audio recorder")
                    self._set_status(f"Could not pause recorder: {exc}", error=True)
            if self._aec_capture is not None:
                try:
                    self._aec_capture.pause()
                except Exception:
                    log.warning("Failed to pause AEC capture", exc_info=True)
            self._set_status("Paused")
            self._write_pause_marker()
            return

        if self.state is AppState.PAUSED:
            self.state = AppState.RECORDING
            # Only resume sources that aren't muted
            if self._audio_recorder is not None and not self._mic_muted:
                try:
                    self._audio_recorder.resume()
                except Exception as exc:
                    log.exception("Failed to resume audio recorder")
                    self._set_status(f"Could not resume recorder: {exc}", error=True)
            if self._aec_capture is not None:
                try:
                    self._aec_capture.resume(
                        mic=not self._mic_muted,
                        far=not self._sys_muted,
                    )
                except Exception:
                    log.warning("Failed to resume AEC capture", exc_info=True)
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
            # Drain buffer before muting — discard if executor busy. Routes
            # through the resolved STT source so the cleaned buffer is submitted
            # when AEC is live. Also resolves any in-progress low-floor rescue
            # streak (bug-hunter review round 2 2026-07-24, Finding 1) —
            # mute is a drain/gap boundary of the same class as pause, so a
            # pending streak must not survive the mute gap unresolved.
            self._batch.reap()
            src = self._stt_mic_source()
            if src is not None and not self._batch.has_pending():
                audio = src.drain_buffer()
                merged = self._batch.merge_low_floor_pending(audio)
                if merged is not None:
                    merged_audio, batch_elapsed = merged
                    self._batch.swap_window("mic", self._elapsed)
                    self._batch.submit("mic", merged_audio, batch_elapsed)
            elif src is not None:
                src.drain_buffer()
                self._batch.discard_low_floor_pending()
            # pause()/resume() still block the event-loop thread synchronously
            # (pre-existing INV-3 gap; out of scope here — candidate for a
            # future cluster).
            try:
                self._audio_recorder.pause()
            except Exception as exc:
                log.exception("Failed to pause audio recorder")
                self._set_status(f"Could not pause recorder: {exc}", error=True)
            if self._aec_capture is not None:
                try:
                    self._aec_capture.pause(mic=True, far=False)
                except Exception:
                    log.warning("Failed to pause AEC capture", exc_info=True)
        else:
            try:
                self._audio_recorder.resume()
            except Exception as exc:
                log.exception("Failed to resume audio recorder")
                self._set_status(f"Could not resume recorder: {exc}", error=True)
            if self._aec_capture is not None:
                try:
                    self._aec_capture.resume(mic=True, far=False)
                except Exception:
                    log.warning("Failed to resume AEC capture", exc_info=True)
        self._sync_info_bar()

    def action_mute_sys(self) -> None:
        if self.state is not AppState.RECORDING:
            return
        if self._sys_capture is None and not self._sys_tee_active:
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
        if self._sys_muted and self._sys_tee_active and self._aec_capture is not None:
            try:
                self._aec_capture.pause(mic=False, far=True)
            except Exception:
                log.warning("Failed to pause AEC far path", exc_info=True)
        elif self._sys_muted:
            self._batch.reap()
            if self._sys_capture is not None and not self._batch.has_pending():
                sys_audio = self._sys_capture.drain_buffer()
                if sys_audio is not None and len(sys_audio) > 0:
                    sys_elapsed = self._batch.swap_window("sys", self._elapsed)
                    self._batch.submit("sys", sys_audio, sys_elapsed)
            elif self._sys_capture is not None:
                self._sys_capture.drain_buffer()
            # pause()/resume() still block the event-loop thread synchronously
            # (pre-existing INV-3 gap; out of scope here — candidate for a
            # future cluster).
            if self._sys_capture is not None:
                try:
                    self._sys_capture.pause()
                except Exception:
                    log.warning("Failed to pause system audio", exc_info=True)
        else:
            if self._sys_tee_active and self._aec_capture is not None:
                try:
                    self._aec_capture.resume(mic=False, far=not self._sys_muted)
                except Exception:
                    log.warning("Failed to resume AEC far path", exc_info=True)
            elif self._sys_capture is not None:
                try:
                    self._sys_capture.resume()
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

        requested_device_name: str | None = None
        try:
            requested_device_name = sd.query_devices(device_id).get("name")
            dev_name: str = requested_device_name or f"Device {device_id}"
        except Exception:
            dev_name = f"Device {device_id}"

        log.info("Switching input device → %d (%s)", device_id, dev_name)

        # On loop: drain VAD buffer (touches recorder buffer only) BEFORE stop.
        # The drained audio is deliberately DISCARDED, not submitted for
        # transcription — same PM-2 rationale as the device-refresh drain at
        # ~line 3349: the parked "2a-boundary-drain-parity" patch submitted
        # drained mic audio at a rebuild boundary and failed owner hardware
        # Check-1 on 2026-07-18 (duplicate speech on both channels on return
        # to Mac speakers), root-caused to the mic side. Do not wire this
        # discard's result into ``self._batch.submit`` without re-verifying
        # on hardware.
        if not self._mic_muted:
            with contextlib.suppress(Exception):
                self._audio_recorder.drain_to_silence()

        # On loop: reap already-completed futures, then capture the still-
        # pending ones for the worker to wait on.
        self._batch.reap()
        pre_futures = self._batch.pending()

        old_recorder = self._audio_recorder
        next_seg = self._current_segment + 1
        new_mic_path = self._session.audio_path_for_segment(next_seg)
        mic_muted = self._mic_muted
        cfg = self._cfg

        old_aec = self._aec_capture
        # Fall back to raw for the brief rebuild window (rotation_pending
        # also blocks drains). The worker owns old_aec teardown.
        self._aec_capture = None

        # A.1a: bump-then-snapshot the rebuild generation for this dispatch.
        self._rebuild_generation += 1
        _generation = self._rebuild_generation
        _gap_id = f"input-{_generation}-{time.monotonic_ns()}"
        self._record_device_switch_gap("start", _gap_id)

        def _blocking():
            # Worker thread — blocking only. Body lives in devices.py.
            try:
                switch_result = devices.switch_input_device(
                    new_mic_path=new_mic_path,
                    device_id=device_id,
                    device_name=requested_device_name,
                    cfg=cfg,
                    mic_muted=mic_muted,
                    pre_futures=pre_futures,
                    old_recorder=old_recorder,
                    # The replacement InputStream must not be open while the
                    # fresh aggregate/AEC is created: aggregate creation can
                    # force a process-global PortAudio re-init.
                    start_recorder=False,
                    require_old_stop=True,
                )
            finally:
                # The replacement constructor can fail before the old AEC is
                # otherwise reached. Always close the old aggregate here so a
                # failed switch cannot orphan its InputStream after the app
                # cleared the on-loop reference.
                if old_aec is not None:
                    old_aec.stop()
            fresh_aec = None
            try:
                # switch_input_device() has already waited for in-flight
                # futures and strictly stopped the old raw mic. The finally
                # block above closes the old AEC even when replacement
                # construction fails, and propagates a stop failure, so both
                # old InputStreams are closed before aggregate creation.
                fresh_aec = self._build_fresh_aec(
                    None,
                    cfg,
                    mic_muted,
                    far_sink_holder=self._far_sink_holder,
                )
                # The replacement mic starts only after aggregate/AEC setup is
                # complete. This is the final blocking step in the handover.
                actual_device_id = devices.start_input_device(
                    switch_result.mic_recorder,
                    mic_muted=mic_muted,
                    device_id=device_id,
                    device_name=requested_device_name,
                )
            except Exception:
                # The worker owns both resources until the result is returned;
                # clean them up if rebuild or deferred start fails.
                with contextlib.suppress(Exception):
                    switch_result.mic_recorder.stop()
                if fresh_aec is not None:
                    with contextlib.suppress(Exception):
                        fresh_aec.stop()
                raise
            return switch_result, fresh_aec, actual_device_id

        def _done(payload: tuple) -> None:
            if _generation != self._rebuild_generation:
                outcome = "stale"
                # A.1a: state moved on while this worker was in flight —
                # discard the stale install.
                log.info(
                    "Input device switch result stale (generation %d != "
                    "%d) — discarding install",
                    _generation,
                    self._rebuild_generation,
                )
                self._rotation_pending = False
                # A.1b: tear down the built-but-not-installed resources
                # off-loop instead of leaking them.
                stale_result, stale_fresh_aec, _ = payload
                self._discard_off_loop(
                    lambda: self._discard_resources(
                        stale_result.mic_recorder, stale_fresh_aec
                    ),
                    label="switch_input",
                )
                self._rotation_pending = False
                self._record_device_switch_gap("end", _gap_id, outcome=outcome)
                return
            result, fresh_aec, actual_device_id = payload
            self._audio_recorder = result.mic_recorder
            self._aec_capture = fresh_aec
            self._remember_aggregate_sample_rate(fresh_aec)
            self._stamp_aec_started("switch")
            self._aec_alive_since = None  # fresh instance
            self._current_segment = next_seg
            self._batch.drop_pending()
            self._mic_device_id = actual_device_id
            self._batch.reset_mic_window(self._elapsed)
            self._session.append_event(
                {
                    "type": "input_device_changed",
                    "device_id": actual_device_id,
                    "device_name": dev_name,
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )
            self.notify(f"Input switched: {dev_name}", timeout=4)
            log.info("Input device switch complete → %s", dev_name)
            self._rotation_pending = False
            self._record_device_switch_gap("end", _gap_id, outcome="completed")

        def _err(exc) -> None:
            outcome = "stale" if _generation != self._rebuild_generation else "error"
            log.exception("Failed to start recorder on new device", exc_info=exc)
            if _generation != self._rebuild_generation:
                log.info(
                    "Input device switch error stale (generation %d != "
                    "%d) — discarding fallback install",
                    _generation,
                    self._rebuild_generation,
                )
                self._rotation_pending = False
                self._record_device_switch_gap("end", _gap_id, outcome=outcome)
                return
            self._audio_recorder = None
            self._batch.drop_pending()
            self._set_status(f"Failed to switch to {dev_name}", error=True)
            self._rotation_pending = False
            self._record_device_switch_gap("end", _gap_id, outcome=outcome)

        self._run_teardown_off_loop(
            _blocking,
            _done,
            on_error=_err,
            discard=lambda payload: self._discard_resources(
                payload[0].mic_recorder, payload[1]
            ),
            on_cancel=lambda: self._record_device_switch_gap(
                "end", _gap_id, outcome="cancelled"
            ),
            label="switch_input",
        )

    def _self_aggregate_uid(self) -> str | None:
        """UID of the app's OWN mic+tap aggregate, or None if none is live.

        The device-topology staleness compare excludes this UID from BOTH the
        baseline and the live device set, so the app rebuilding its own
        aggregate — which mints a FRESH UID every time — never reads as an
        external device swap and triggers an infinite refresh loop (CR-1).
        Sourced live from the current AEC capture so EVERY rebuild path
        (including AEC-recovery rebuilds that never touch this refresh's
        ``_done``) is covered automatically; falls back to the not-yet-consumed
        one-shot ``_mic_tap_handle`` before the first session's AEC starts.
        """
        aec = self._aec_capture
        if aec is not None:
            # getattr, not attribute access: the AEC capture is duck-typed
            # (BatchCoordinator's mic slot), so fakes/partials may omit it.
            uid = getattr(aec, "aggregate_uid", None)
            if uid:
                return uid
        handle = self._mic_tap_handle
        if handle is not None:
            return getattr(handle, "aggregate_uid", None)
        return None

    def _self_aggregate_device_id(self) -> int | None:
        """Return the live aggregate device ID when the UID read is unstable.

        CoreAudio UID reads can fail briefly while a private aggregate is being
        destroyed or re-enumerated. ``devices.snapshot_device_topology`` then
        keeps the device visible through a stable ``id:<device_id>`` sentinel;
        the handle's numeric aggregate ID lets the staleness check exclude that
        same app-owned device during the handover.
        """
        resources = (self._aec_capture, self._mic_tap_handle)
        for resource in resources:
            if resource is None:
                continue
            handle = getattr(resource, "_handle", resource)
            device_id = getattr(handle, "aggregate_id", None)
            if isinstance(device_id, int):
                return device_id
        return None

    _SELF_OWNED_AUDIO_UID_PREFIXES: ClassVar[tuple[str, ...]] = (
        "com.scarecrow.mictap-",
        "com.scarecrow.tap-",
    )

    @classmethod
    def _self_excluded_uids(
        cls,
        topo: devices.DeviceTopology,
        self_uid: str | None,
        self_device_id: int | None = None,
    ) -> frozenset[str]:
        """Exclude all known Scarecrow virtual-device UIDs from *topo*.

        The aggregate is deliberately re-minted on every refresh. Filtering
        only the currently installed UID leaves the replacement UID looking
        like an external hot-plug during the handover. The namespace filter
        covers both the tee aggregate and the interim standalone tap, while
        *self_uid* and *self_device_id* keep duck-typed/test handles and the
        temporary ``id:<device_id>`` fallback safe.
        """
        fallback_uid = f"id:{self_device_id}" if self_device_id is not None else None
        return frozenset(
            uid
            for uid in topo.uids
            if uid != self_uid
            and uid != fallback_uid
            and not uid.startswith(cls._SELF_OWNED_AUDIO_UID_PREFIXES)
        )

    @classmethod
    def _external_device_count(
        cls,
        topo: devices.DeviceTopology,
        self_device_id: int | None = None,
    ) -> int:
        """Return the topology count after removing Scarecrow virtual devices."""
        excluded = {
            uid
            for uid in topo.uids
            if uid.startswith(cls._SELF_OWNED_AUDIO_UID_PREFIXES)
        }
        if self_device_id is not None:
            fallback_uid = f"id:{self_device_id}"
            if fallback_uid in topo.uids:
                excluded.add(fallback_uid)
        return max(0, topo.count - len(excluded))

    def _snapshot_device_topology(self) -> None:
        """Baseline the live CoreAudio topology (count + self-excluded UID set).

        Sources BOTH ``_ca_device_count`` and ``_ca_device_uids`` from ONE
        ``devices.snapshot_device_topology()`` call. On enumeration failure the
        snapshot is ``None`` and BOTH baselines reset to ``None`` (the next
        staleness tick re-bootstraps), preserving the old
        ``_snapshot_device_count`` None-on-exception contract. The stored UID
        baseline is self-excluded (the app's own aggregate UID removed) so a
        later self-rebuild's fresh UID doesn't read as a device swap (CR-1).
        """
        topo = devices.snapshot_device_topology()
        if topo is None:
            self._ca_device_count = None
            self._ca_device_uids = None
            return
        self_uid = self._self_aggregate_uid()
        self_device_id = self._self_aggregate_device_id()
        self._ca_device_count = self._external_device_count(topo, self_device_id)
        self._ca_device_uids = self._self_excluded_uids(topo, self_uid, self_device_id)
        log.debug(
            "CoreAudio topology baseline raw=%d external=%d self_uid=%r "
            "self_device_id=%r uids=%s",
            topo.count,
            self._ca_device_count,
            self_uid,
            self_device_id,
            sorted(topo.uids),
        )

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
        live_topo = devices.snapshot_device_topology()
        if live_topo is None:
            # Enumeration failed — can't tell if stale. Fail safe: no refresh
            # (a None live topology must never itself TRIGGER one).
            log.debug("CoreAudio enumeration failed; skipping refresh")
            if on_refreshed is not None:
                on_refreshed()
            return False
        self_uid = self._self_aggregate_uid()
        self_device_id = self._self_aggregate_device_id()
        live_count = self._external_device_count(live_topo, self_device_id)
        if live_count != self._ca_device_count:
            log.debug(
                "CoreAudio topology live raw=%d external=%d baseline=%r "
                "self_uid=%r self_device_id=%r uids=%s",
                live_topo.count,
                live_count,
                self._ca_device_count,
                self_uid,
                self_device_id,
                sorted(live_topo.uids),
            )

        if self._ca_device_count is None:
            # First-ever snapshot / None-bootstrap: baseline BOTH count and the
            # self-excluded UID set, don't refresh.
            self._ca_device_count = live_count
            self._ca_device_uids = self._self_excluded_uids(
                live_topo, self_uid, self_device_id
            )
            if on_refreshed is not None:
                on_refreshed()
            return False

        # B.3: a same-count UID SWAP (a distinct UID appearing) must trigger a
        # refresh even though live_count == _ca_device_count. Compare the
        # self-excluded live UID set against the self-excluded baseline.
        #
        # CR-3 residual (expected, NOT a regression — do not "fix"): this
        # detects a same-count UID SWAP (a distinct UID appearing), NOT a
        # same-device REPLUG. A device that unplugs then replugs keeps its
        # persistent UID, so its UID reappearing is indistinguishable from
        # "never left" here; the sys/mic capture watchdogs cover the replug.
        #
        # The UID compare is trusted only when both baselines are known AND —
        # the current self-aggregate UID is known. Mid-rebuild the AEC capture
        # is briefly None (self_uid unknown); excluding nothing
        # from the live set while the baseline WAS self-excluded would be an
        # asymmetric false-positive swap → an infinite self-rebuild loop (CR-1).
        # When untrusted, fall through to the count-only comparison — never
        # suppress a needed resync just because UID exclusion was inconclusive.
        uids_differ = False
        if self._ca_device_uids is not None and self_uid is not None:
            live_uids = self._self_excluded_uids(live_topo, self_uid, self_device_id)
            uids_differ = live_uids != self._ca_device_uids

        if live_count == self._ca_device_count and not uids_differ:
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
        pinned_mic_name = devices.device_name(sd, self._mic_device_id)

        # A.2 (PM-2): drain + submit the sys VAD tail BEFORE the off-loop
        # worker dispatched below stops old_sys_capture in standalone mode
        # before it creates the replacement aggregate — the ONE site that
        # actually tears down standalone sys
        # capture. Sys ONLY — see BatchCoordinator.drain_sys_before_teardown
        # for why mic is deliberately untouched here: the parked
        # "2a-boundary-drain-parity" fix drained BOTH mic and sys at this
        # boundary and failed owner hardware Check 1 on 2026-07-18
        # (duplicate speech on both channels on return to Mac speakers),
        # root-caused to the mic side.
        if self._sys_capture is not None and not self._sys_muted:
            with contextlib.suppress(Exception):
                self._batch.drain_sys_before_teardown(self._sys_capture, self._elapsed)

        # On loop: drain so the last buffered speech isn't lost when recorders
        # rebuild.
        if self._audio_recorder is not None and not self._mic_muted:
            with contextlib.suppress(Exception):
                self._audio_recorder.drain_to_silence()
        self._batch.reap()

        old_mic_recorder = self._audio_recorder
        old_sys_capture = self._sys_capture
        tap_handle = self._tap_handle
        next_seg = self._current_segment + 1

        old_aec = self._aec_capture
        mic_muted = self._mic_muted
        cfg = self._cfg
        tee_sample_rate = self._aggregate_sample_rate()
        self._aec_capture = None
        refresh_preset_handle = None

        def build_recorders(*args, **kwargs):
            sample_rate = getattr(refresh_preset_handle, "sample_rate", None)
            return self._build_recorders_for_segment(
                *args,
                tee_active=self._sys_tee_active,
                aggregate_sample_rate=sample_rate or tee_sample_rate,
                **kwargs,
            )

        # A.1a: bump-then-snapshot the rebuild generation for this dispatch.
        self._rebuild_generation += 1
        _generation = self._rebuild_generation
        _gap_id = f"topology-{_generation}-{time.monotonic_ns()}"
        self._record_device_switch_gap("start", _gap_id)

        from scarecrow.audio_tap import (
            create_mic_tap_aggregate,
            destroy_mic_tap_aggregate,
        )

        # Pre-import CoreAudio on the main loop so that
        # create_mic_tap_aggregate()'s worker-thread ``import CoreAudio``
        # is a cached no-op.  The first-time PyObjC init sequence
        # (objc._objc → Foundation → CoreAudio) must not run from a
        # non-main thread — it hits the "Reload of objc._objc detected"
        # guard in environments where PyObjC's native modules were never
        # loaded on the main thread (e.g. test runners without livekit).
        try:
            import CoreAudio  # noqa: F401
        except Exception:
            log.debug("CoreAudio pre-import failed — worker thread will retry")

        def _blocking():
            nonlocal refresh_preset_handle
            # Worker thread — blocking only. Deliberately stop every old
            # InputStream before minting the aggregate. Creating a fresh
            # aggregate can itself reinitialize PortAudio, so keeping raw-mic
            # continuity was never reliable; stopping first turns that cascade
            # into one deterministic, bounded capture gap.
            #
            # 1. Stop every old InputStream before minting the aggregate. A
            # failed stop is fail-closed: creation must not proceed while any
            # old stream may still be open. Attempt the remaining stops first
            # so one broken resource does not leave another one unclosed, then
            # propagate the first failure to the caller's error path.
            teardown_error: Exception | None = None
            for label, resource in (
                ("old AEC", old_aec),
                ("old mic", old_mic_recorder),
                (
                    "old standalone system capture",
                    None if self._sys_tee_active else old_sys_capture,
                ),
            ):
                if resource is None:
                    continue
                try:
                    resource.stop()
                except Exception as exc:
                    log.exception("Failed to stop %s before aggregate creation", label)
                    if teardown_error is None:
                        teardown_error = exc
            if teardown_error is not None:
                raise teardown_error

            # Tee mode deliberately keeps its archive writer alive until
            # _done installs the replacement holder target; it is not an
            # InputStream and is swapped/drained by the existing fence below.

            # 3. Build the mic+tap aggregate with zero open InputStreams. The
            #     fresh aggregate UUID survives the cycle and the preset handle
            #     bypasses EchoCancelledCapture's own aggregate creation,
            #     avoiding a second aggregate that would trigger another
            #     PortAudio reinit and kill the just-reopened streams (CV-2).
            preset_handle = None
            try:
                preset_handle = create_mic_tap_aggregate()
            except Exception:
                log.exception("Mic+tap aggregate creation failed")
                # CR-4: create_mic_tap_aggregate() internalizes most cleanup
                # on failure. The handle is None here (the assignment above
                # never executed), so this is a defensive no-op — but it
                # matches the analogous cleanup path below at the
                # refresh_devices failure site.
                with contextlib.suppress(Exception):
                    destroy_mic_tap_aggregate(preset_handle)
                preset_handle = None
            refresh_preset_handle = preset_handle

            # 4. Refresh devices, skipping the later PortAudio reinit when we have
            #     a fresh handle to reuse (the aggregate was just created above
            #     with a unique UUID — PortAudio doesn't need to re-enumerate).
            #     skip_reinit only suppresses the later refresh reinitialization
            #     and never protected the raw mic from the creation-time
            #     reinitialization.
            #     PM-1/CR-1: a failed PortAudio re-init inside refresh_devices()
            #     must propagate (via `_run_teardown_off_loop`'s except-clause) to
            #     `_err`, not `_done`, so `_ca_device_count` is left at its stale
            #     value and the next tick retries (INV-6).
            try:
                refresh_result = devices.refresh_devices(
                    # These streams were stopped above before aggregate creation.
                    # Pass None so refresh_devices cannot stop them twice; the
                    # tee writer was intentionally left alive and is swapped on
                    # the loop before its off-loop stop below.
                    old_mic_recorder=None,
                    old_sys_capture=None,
                    tap_handle=tap_handle,
                    pinned_mic_name=pinned_mic_name,
                    next_seg=next_seg,
                    build_recorders=build_recorders,
                    skip_reinit=preset_handle is not None,
                )
            except Exception:
                # CR-4: if refresh_devices() failed after we acquired a preset
                # handle, clean it up so it doesn't leak.
                if preset_handle is not None:
                    with contextlib.suppress(Exception):
                        destroy_mic_tap_aggregate(preset_handle)
                raise

            # 5. CV-2: if aggregate creation failed (preset_handle is None)
            #     and streams are already live from refresh_devices, do NOT let
            #     _build_fresh_aec fall through to
            #     EchoCancelledCapture.start()'s own internal aggregate retry —
            #     that would create a second aggregate and trigger a PortAudio
            #     reinit that kills the just-reopened streams. Leave AEC None
            #     this cycle; _recover_aec_if_dead will detect and recover.
            if preset_handle is None:
                return refresh_result, None

            fresh_aec = self._build_fresh_aec(
                None,
                cfg,
                mic_muted,
                mic_tap_handle=preset_handle,
                far_sink_holder=self._far_sink_holder,
            )
            return refresh_result, fresh_aec

        def _done(payload: tuple) -> None:
            result, fresh_aec = payload
            outcome = "completed"
            try:
                if _generation != self._rebuild_generation:
                    outcome = "stale"
                    # A.1a: state moved on while this worker was in flight —
                    # discard the stale install.
                    log.info(
                        "Audio device refresh result stale (generation %d "
                        "!= %d) — discarding install",
                        _generation,
                        self._rebuild_generation,
                    )
                    # A.1b: tear down the built-but-not-installed recorders
                    # off-loop instead of leaking them (new_tap_idx has no
                    # separate resource to discard — the CoreAudio aggregate
                    # is left OS-reclaimed, matching negative scope).
                    self._discard_off_loop(
                        lambda: self._discard_resources(
                            result.mic_recorder, result.sys_capture, fresh_aec
                        ),
                        label="sync_audio_devices",
                    )
                    return
                new_tap_idx = result.new_tap_idx
                mic_recorder = result.mic_recorder
                sys_capture = result.sys_capture

                if tap_handle is not None and new_tap_idx is not None:
                    tap_handle.device_index = new_tap_idx
                    self._sys_device_id = new_tap_idx
                if pinned_mic_name is not None:
                    self._mic_device_id = result.new_mic_device_id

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
                self._remember_aggregate_sample_rate(refresh_preset_handle)
                self._set_far_sink_target(sys_capture)
                self._stop_replaced_sys_capture_off_loop(
                    old_sys_capture,
                    sys_capture,
                    label="sync_audio_devices",
                )
                self._sys_capture_alive_since = None  # fresh instance
                if fresh_aec is not None:
                    self._aec_capture = fresh_aec
                    self._remember_aggregate_sample_rate(fresh_aec)
                    self._stamp_aec_started("refresh")
                    self._aec_alive_since = None  # fresh instance
                if self._mic_muted and self._audio_recorder is not None:
                    self._audio_recorder.pause()
                if self._sys_muted and self._sys_capture is not None:
                    self._sys_capture.pause()
                self._batch.reset_windows(self._elapsed)

                # B.2/CR-1: re-baseline BOTH count and the self-excluded UID set
                # from a FRESH post-rebuild snapshot — NOT the pre-rebuild
                # live_count — AFTER installing fresh_aec above, so the
                # self-aggregate exclusion uses the NEW aggregate UID. The
                # rebuild mints a fresh aggregate UID; baselining the
                # self-excluded post-rebuild set is what stops the very next
                # poll from reading the app's OWN churn as an external swap and
                # looping forever.
                self._snapshot_device_topology()
            except Exception:
                outcome = "error"
                log.exception("Audio device refresh completion failed")
            finally:
                self._rotation_pending = False
                self._record_device_switch_gap("end", _gap_id, outcome=outcome)
                if on_refreshed is not None:
                    on_refreshed()

        def _err(exc) -> None:
            outcome = "stale" if _generation != self._rebuild_generation else "error"
            log.exception("Audio device refresh failed", exc_info=exc)
            # PM-1/CR-1: leave BOTH `_ca_device_count` and `_ca_device_uids` at
            # their stale values (do NOT re-baseline via
            # `_snapshot_device_topology` here) — the next staleness check sees
            # the count/UID mismatch again and retries. Advancing them here would
            # silently mark a failed PortAudio re-init as "refreshed",
            # suppressing further recovery attempts.
            self._rotation_pending = False
            self._warn_transcript(
                "Audio device refresh failed — will retry automatically"
            )
            self._set_status("Audio device refresh failed", error=True)
            self._record_device_switch_gap("end", _gap_id, outcome=outcome)
            if on_refreshed is not None:
                on_refreshed()

        self._run_teardown_off_loop(
            _blocking,
            _done,
            on_error=_err,
            discard=lambda payload: self._discard_resources(
                payload[0].mic_recorder, payload[0].sys_capture, payload[1]
            ),
            label="sync_audio_devices",
        )
        return True

    def action_force_aec_giveup(self) -> None:
        """DEBUG-only: force the sys-focus-rotation PortAudio reinit on demand.

        Reproduces the field trigger for bug #25 / the #34 latent hazard without
        hand-switching audio outputs: forces a real ``rebuild_system_tap`` with a
        fresh-UID aggregate, whose ``sd._terminate()/_initialize()`` reinit
        silently kills every open PortAudio stream (the running AEC aggregate) —
        exactly as a live sys-focus rotation does. Press ~3-4 times, a couple of
        seconds apart, until the AEC gives up ("staying on raw mic..."); then
        speak to verify the raw mic still captures your voice.

        Deliberately fakes NOTHING: any give-up emerges from the real stream
        death observed by the existing watchdog, so a "voice captured" result is
        honest. No-op unless launched with --debug.
        """
        if not self._debug:
            return
        if self.state is not AppState.RECORDING:
            self._set_status("Force give-up: not recording", error=True)
            return
        log.debug(
            "watchdog tag=debug event=force_aec_giveup sys_focus_pid=%s "
            "rotation_pending=%s aec_failures=%d",
            self._sys_focus_pid,
            self._rotation_pending,
            self._aec_recovery_failures,
        )
        self._set_status("DEBUG: forcing sys-tap reinit (watch for AEC give-up)")
        # Reuse the exact production rotation machinery at the CURRENT focus;
        # force=True skips only the same-target no-op so the fresh-UID reinit
        # fires. Everything downstream (flap detection, give-up, route-to-raw)
        # runs through the unmodified path.
        self.action_sys_focus(self._sys_focus_pid, source="debug", force=True)

    def action_sys_focus(
        self, pid: int | None, *, source: str = "user", force: bool = False
    ) -> None:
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
                process-exit fallback (different transcript event type),
                ``"debug"`` for the force-give-up keybinding (treated as a
                normal source change; the label is recorded in the event).
            force: when True, rebuild the tap even if pid is unchanged
                (debug-only: reproduces the sys-focus-rotation PortAudio reinit
                on demand).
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
        if pid == self._sys_focus_pid and not force:
            return  # CR-6 no-op (skipped when force=True for the debug rebuild)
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
        #
        # MUST snapshot BEFORE boundary_drain() below — draining submits NEW
        # futures into the coordinator, and this snapshot must exclude them
        # so the teardown worker below doesn't block on this drain's own new
        # futures (a ~5s hang otherwise).
        self._batch.reap()
        pre_drain_futures = self._batch.pending()

        # On loop: drain both buffers now (CR-6: drain_buffer, not
        # drain_to_silence — touches batch state/executor, so it stays on
        # the loop). New futures from these submissions remain tracked in the
        # coordinator and land asynchronously after the rotation. Sys submits
        # before mic so its text is in the echo filter before mic is checked
        # (mirrors _on_vad_poll's sys-before-mic ordering). No window-start
        # swap here (quirk preserved verbatim, see boundary_drain's
        # docstring) — the window is reset later by _done() via
        # reset_windows().
        self._batch.boundary_drain(
            self._stt_mic_source(),
            self._sys_capture,
            self._elapsed,
            swap_before_submit=False,
        )

        old_mic_recorder = self._audio_recorder
        old_sys_capture = self._sys_capture
        old_tap = self._tap_handle
        mic_device_id = self._mic_device_id
        next_seg = self._current_segment + 1

        # A.1a: bump-then-snapshot the rebuild generation for this dispatch.
        self._rebuild_generation += 1
        _generation = self._rebuild_generation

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
                if _generation != self._rebuild_generation:
                    # A.1a: state moved on while this worker was in flight —
                    # discard the stale install.
                    log.info(
                        "Sys focus rotation result stale (generation %d != "
                        "%d) — discarding install",
                        _generation,
                        self._rebuild_generation,
                    )
                    # A.1b: tear down the built-but-not-installed recorders
                    # off-loop. `new_tap` is deliberately excluded — on
                    # success rebuild_system_tap() already destroyed the OLD
                    # tap synchronously inside `_blocking()`, and on failure
                    # `new_tap is old_tap` (already live); either way it's a
                    # CoreAudio aggregate handle, not a stoppable resource,
                    # and tearing it down is out of A.1b's scope.
                    _, _, stale_mic_recorder, stale_sys_capture, _, _ = result
                    self._discard_off_loop(
                        lambda: self._discard_resources(
                            stale_mic_recorder, stale_sys_capture
                        ),
                        label="sys_focus",
                    )
                    return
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
                self._set_far_sink_target(sys_capture)
                self._sys_capture_alive_since = None  # fresh instance
                if self._mic_muted and self._audio_recorder is not None:
                    self._audio_recorder.pause()
                if self._sys_muted and self._sys_capture is not None:
                    self._sys_capture.pause()
                self._batch.reset_windows(self._elapsed)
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

        self._run_teardown_off_loop(
            _blocking,
            _done,
            on_error=_err,
            discard=lambda result: self._discard_resources(result[2], result[3]),
            label="sys_focus",
        )

    def _build_recorders_for_segment(
        self,
        segment_number: int,
        *,
        mic_device_id: int | None,
        tap_handle,
        tap_device_index: int | None = None,
        tee_active: bool | None = None,
        aggregate_sample_rate: int | float | None = None,
    ):
        """Worker-safe: CONSTRUCT + start() mic and (if tap) sys recorders for the
        segment; RETURN ``(mic_recorder_or_None, sys_capture_or_None)``. Assigns
        nothing to ``self`` — mute is re-applied by the on-loop completion after
        assignment.

        Thin delegator (Phase 5.1) to ``capture.build_recorders_for_segment``,
        which owns the actual body — see its docstring for the
        ``tap_device_index`` override contract and per-slot failure tolerance.
        This method's only job is supplying ``self._session``/``self._cfg``
        (the two ``self`` reads the original method made) and unpacking the
        returned ``capture.BuiltRecorders`` back to a bare tuple, so its three
        existing callers (``_finalize_rotation`` via
        ``capture.finalize_rotation_worker``, ``devices.refresh_devices``'s
        injection, and ``action_sys_focus``) need no changes. Callable from a
        worker thread (safe — a rotation in flight holds ``_rotation_pending``,
        which blocks any concurrent mutation of ``_session``/``_cfg``, and
        those attributes are not reassigned mid-session).
        """
        built = capture.build_recorders_for_segment(
            self._session,
            self._cfg,
            segment_number,
            mic_device_id=mic_device_id,
            tap_handle=tap_handle,
            tap_device_index=tap_device_index,
            tee_active=self._sys_tee_active if tee_active is None else tee_active,
            aggregate_sample_rate=(
                self._aggregate_sample_rate()
                if aggregate_sample_rate is None
                else aggregate_sample_rate
            ),
        )
        return built.mic_recorder, built.sys_capture

    @staticmethod
    def _build_fresh_aec(
        old_aec,
        cfg,
        mic_muted,
        *,
        mic_tap_handle=None,
        far_sink_holder=None,
    ):
        """Stop the old AEC capture and build a FRESH one (worker-thread only).

        Must be a new object, not stop()->start(): the resampler carries and
        the AEC3 adaptive-filter state are stale for a rebuilt device. Runs off
        the event loop (INV-3) — CoreAudio aggregate teardown/creation + stream
        open all block. ``old_aec`` is stopped first so a later raise in the same
        worker cannot leak its aggregate.

        When ``mic_tap_handle`` is supplied, it is passed through to
        ``EchoCancelledCapture`` so the AEC reuses a pre-built mic-tap aggregate
        instead of creating its own, avoiding a second CoreAudio aggregate
        creation that would trigger a PortAudio reinit and silently kill any
        other open streams.
        """
        if old_aec is not None:
            with contextlib.suppress(Exception):
                old_aec.stop()
        if mic_tap_handle is not None:
            fresh = EchoCancelledCapture(
                mic_tap_handle=mic_tap_handle,
                cfg=cfg,
                far_sink_holder=far_sink_holder,
            )
        else:
            fresh = EchoCancelledCapture(cfg=cfg, far_sink_holder=far_sink_holder)
        try:
            fresh.start()
            if mic_muted:
                fresh.pause(mic=True, far=False)
        except Exception:
            with contextlib.suppress(Exception):
                fresh.stop()
            raise
        return fresh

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
        # A.1a: bump generation at quit INTENT — the instant the 0.3s
        # teardown timer is armed, not inside _deferred_quit after the
        # delay — so an in-flight rebuild worker whose _done fires during
        # that window is neutralized (its snapshot no longer matches).
        self._rebuild_generation += 1
        self.set_timer(0.3, self._deferred_quit)

    def action_quick_quit(self) -> None:
        log.info("action_quick_quit triggered (ctrl+shift+q)")
        self._skip_summary = True
        self._shutdown_summary = self._collect_shutdown_metrics()
        self._set_status("Shutting down (no summary)…")
        # A.1a: bump at quit intent (see action_quit).
        self._rebuild_generation += 1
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

        # A.1a: bump-then-snapshot the rebuild generation for this dispatch
        # (invalidates any earlier in-flight rebuild worker's late install).
        self._rebuild_generation += 1
        _generation = self._rebuild_generation

        def _blocking():
            # Worker thread — the hardware teardown. Phase 1 with discard flag
            # skips flush/metrics/end-header, still does hardware teardown +
            # session finalize (closes handles). include_ui=False: a discard is
            # about to exit immediately, so sub-step errors are logged only —
            # no off-loop InfoBar/query_one DOM access.
            self.cleanup_after_exit(include_ui=False, discard=True)

        def _done(_result) -> None:
            if _generation != self._rebuild_generation:
                # A.1a: state moved on while this worker was in flight (e.g.
                # a normal quit was also triggered) — skip the discard
                # install (rename + _discard_mode), but still exit: whichever
                # quit path is now current owns finishing the shutdown.
                log.info(
                    "Discard-quit result stale (generation %d != %d) — "
                    "discarding install",
                    _generation,
                    self._rebuild_generation,
                )
                self._rotation_pending = False
                self.exit()
                return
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
        duration = _format_elapsed(self._elapsed)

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
                or self._batch.has_pending()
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
                self._batch.set_ignore_results(True)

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

    def _shutdown_context(self, include_ui: bool) -> shutdown.ShutdownContext:
        """Build a fresh ``ShutdownContext`` snapshot of live state.

        Built fresh on every call (rather than cached) so each cleanup step
        sees whatever an earlier step in the same ``cleanup_after_exit`` pass
        already mutated (e.g. ``stop_recorder`` runs before ``flush_audio``
        but doesn't clear ``_audio_recorder`` itself — ``clear_recorder``
        does, later in the same pass).
        """
        return shutdown.ShutdownContext(
            batch=self._batch,
            transcriber=self._transcriber,
            session=self._session,
            audio_recorder=self._audio_recorder,
            sys_capture=self._sys_capture,
            stt_mic_source=self._stt_mic_source(),
            tap_handle=self._tap_handle,
            tick_timer=getattr(self, "_tick_timer", None),
            batch_timer=getattr(self, "_batch_timer", None),
            elapsed=self._elapsed,
            word_count=self._word_count,
            include_ui=include_ui,
            show_error=self._show_error,
            record_transcript=self._record_transcript,
        )

    def _cleanup_pause_timers(self) -> None:
        shutdown.pause_timers(self._shutdown_context(include_ui=False))

    def _cleanup_stop_recorder(self, include_ui: bool) -> None:
        shutdown.stop_recorder(self._shutdown_context(include_ui))
        self._tap_handle = None

    def _cleanup_flush_audio(self, include_ui: bool) -> None:
        """Wait for in-flight batch workers and flush the final audio buffer.

        Catches BaseException so that KeyboardInterrupt during flush does not
        abort the remaining cleanup steps — the finally clause in the caller's
        loop still clears _audio_recorder via _cleanup_clear_recorder.
        """
        shutdown.flush_audio(self._shutdown_context(include_ui))

    def _cleanup_clear_recorder(self) -> None:
        if self._aec_capture is not None:
            with contextlib.suppress(Exception):
                self._aec_capture.stop()
            self._aec_capture = None
        self._audio_recorder = None
        self._sys_capture = None

    def _cleanup_shutdown_executor(self) -> None:
        # Cancel queued futures immediately, then give the running worker a
        # bounded grace period to finish. During final shutdown no new
        # executor is created, so wait=False after the grace period is safe.
        shutdown.shutdown_executor(self._shutdown_context(include_ui=False))

    def _cleanup_shutdown_transcriber(self, include_ui: bool) -> None:
        shutdown.shutdown_transcriber(self._shutdown_context(include_ui))

    def _cleanup_session_metrics(self) -> None:
        shutdown.session_metrics(self._shutdown_context(include_ui=False))

    def _cleanup_session_end_header(self) -> None:
        shutdown.session_end_header(self._shutdown_context(include_ui=False))

    def _cleanup_session_finalize(self, include_ui: bool) -> None:
        try:
            shutdown.finalize_session(self._shutdown_context(include_ui))
        finally:
            self._session = None

    def _cleanup_reset_state(self) -> None:
        try:
            self.state = AppState.IDLE
        except Exception:
            self._reactive_state = AppState.IDLE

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

    def _pending_batch_marker_path(self) -> Path:
        """Path to the app-level ``.pending_batch`` sentinel.

        See ``_PENDING_BATCH_MARKER_NAME`` for why this lives at
        ``DEFAULT_RECORDINGS_DIR`` rather than inside a session directory.
        """
        return self._cfg.DEFAULT_RECORDINGS_DIR / self._PENDING_BATCH_MARKER_NAME

    def _count_pending_batch_futures(self) -> int:
        """Count still-in-flight batch transcription futures.

        Deliberately built from ``BatchCoordinator.pending()`` + a
        ``not future.done()`` filter rather than ``BatchCoordinator.reap()``:
        ``reap()`` calls ``self._bindings.on_warning(...)`` for any future
        that raised, and at ``on_unmount`` time the UI it would try to reach
        is already torn down (see ``on_unmount`` below) — an unguarded
        ``on_warning()`` call there is a real crash risk mid-teardown, not a
        theoretical one.
        """
        return sum(1 for future in self._batch.pending() if not future.done())

    def on_unmount(self) -> None:
        pending_count = self._count_pending_batch_futures()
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
                self._pending_batch_marker_path().write_text(
                    json.dumps(
                        {
                            "pending_count": pending_count,
                            "timestamp": datetime.now().isoformat(timespec="seconds"),
                        }
                    ),
                    encoding="utf-8",
                )
        self._batch.shutdown(wait=False)
