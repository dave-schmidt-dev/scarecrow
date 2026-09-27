"""
Overlay rendering, AEC warm-up-clock stamping, flush/meeting-name handling, and
help/error dialogs.
"""

from __future__ import annotations

import contextlib

from rich.console import Group
from rich.markup import escape
from rich.text import Text
from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Input, Static

from scarecrow import (
    capture_aec,
)

from . import state
from .runtime_glue import _schedule_grid_repin
from .state import AppState


class OverlayHelpMixin:
    """
    Overlay rendering, AEC warm-up-clock stamping, flush/meeting-name handling, and
    help/error dialogs.
    """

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
            state.log.info("Flush skipped — teardown in progress")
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
            state.log.exception("Failed to rename session")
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
            state.log.error("UI error before mount: %s", message)
            return
        state.log.error("%s", message)
        self._write_overlay(
            f"[bold red]Error:[/bold red] {escape(message)}", source_label="error"
        )

    def _post_to_ui(self, callback, *args) -> None:
        try:
            self.call_from_thread(callback, *args)
        except RuntimeError:
            if self.state is not AppState.IDLE:
                state.log.error(
                    "UI callback failed while app still active: %s", callback
                )
            else:
                state.log.debug("UI callback skipped during shutdown: %s", callback)
