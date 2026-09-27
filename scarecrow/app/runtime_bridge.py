"""
Batch-marker bookkeeping, mount/resize/unmount handling, and the CaptureExecutor <->
Textual runtime adapters.
"""

from __future__ import annotations

import contextlib
import json
from datetime import datetime
from pathlib import Path

from rich.console import Group
from textual.css.query import NoMatches
from textual.events import Resize
from textual.widgets import Input, Static

from scarecrow import (
    devices,
    shutdown,
)

from . import state
from .state import AppState


class RuntimeBridgeMixin:
    """
    Batch-marker bookkeeping, mount/resize/unmount handling, and the CaptureExecutor <->
    Textual runtime adapters.
    """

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
            state.log.warning(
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
