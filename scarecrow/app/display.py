"""
Tick/grid refresh, info-bar sync, state watcher, status line, and transcript/pause-
marker writing.
"""

from __future__ import annotations

import contextlib
import time
from datetime import datetime

from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Static

from scarecrow import (
    capture,
    capture_aec,
    capture_rotation,
    devices,
)

from .state import RICHLOG_MAX_LINES, AppState


class DisplayMixin:
    """
    Tick/grid refresh, info-bar sync, state watcher, status line, and transcript/pause-
    marker writing.
    """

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
