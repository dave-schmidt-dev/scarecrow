"""
Pause/mute/gain actions, the VAD/context menu, and context-menu selection handling.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from scarecrow import (
    capture,
    capture_factories,
)
from scarecrow.native_runtime import (
    CommandName,
    RuntimeCommand,
)

from . import state
from .state import AppState


class ControlsMixin:
    """
    Pause/mute/gain actions, the VAD/context menu, and context-menu selection handling.
    """

    def action_pause(self) -> None:
        """Route pause/resume through the shared runtime owner."""
        if self._capture_busy:
            state.log.info("Pause/resume skipped — teardown in progress")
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
            state.log.info("Mic mute skipped — teardown in progress")
            self._set_status("Mute skipped — rotation in progress")
            return
        self._mic_muted = not self._mic_muted
        state.log.info("Mic %s", "muted" if self._mic_muted else "unmuted")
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
                state.log.exception("Failed to pause audio recorder")
                self._set_status(f"Could not pause recorder: {exc}", error=True)
            if self._runtime_capture.resource_view.aec is not None:
                try:
                    self._runtime_capture.resource_view.aec.pause(mic=True, far=False)
                except Exception:
                    state.log.warning("Failed to pause AEC capture", exc_info=True)
        else:
            try:
                self._runtime_capture.resource_view.mic.resume()
            except Exception as exc:
                state.log.exception("Failed to resume audio recorder")
                self._set_status(f"Could not resume recorder: {exc}", error=True)
            if self._runtime_capture.resource_view.aec is not None:
                try:
                    self._runtime_capture.resource_view.aec.resume(mic=True, far=False)
                except Exception:
                    state.log.warning("Failed to resume AEC capture", exc_info=True)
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
            state.log.info("Sys mute skipped — teardown in progress")
            self._set_status("Mute skipped — rotation in progress")
            return
        self._sys_muted = not self._sys_muted
        state.log.info("Sys %s", "muted" if self._sys_muted else "unmuted")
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
                state.log.warning("Failed to pause AEC far path", exc_info=True)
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
                    state.log.warning("Failed to pause system audio", exc_info=True)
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
                    state.log.warning("Failed to resume AEC far path", exc_info=True)
            elif self._runtime_capture.resource_view.system is not None:
                try:
                    self._runtime_capture.resource_view.system.resume()
                except Exception:
                    state.log.warning("Failed to resume system audio", exc_info=True)
        self._sync_info_bar()

    def action_vad_menu(self) -> None:
        """Open the combined VAD sensitivity menu via keybinding."""
        self.push_context_menu(None)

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
            state.log.info("Mic gain → %s (%.1fx)", preset, gain)
        else:
            self._sys_vad_sensitivity = preset
            self._cfg.SYS_GAIN = gain
            if self._runtime_capture.resource_view.system:
                self._runtime_capture.resource_view.system._gain = gain
            state.log.info("Sys gain → %s (%.1fx)", preset, gain)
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
