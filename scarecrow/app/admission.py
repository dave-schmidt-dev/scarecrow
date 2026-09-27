"""Recording-admission guards and start-of-capture impl helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from scarecrow import (
    capture,
    pipeline,
)
from scarecrow.native_runtime import (
    CommandName,
    RuntimeCommand,
)

from .state import AppState

if TYPE_CHECKING:
    from scarecrow.aec_capture import EchoCancelledCapture
    from scarecrow.recorder import AudioRecorder


class AdmissionMixin:
    """Recording-admission guards and start-of-capture impl helpers."""

    def _check_interrupted_sessions(self) -> None:
        return pipeline._check_interrupted_sessions(self)

    def _preflight_check(self) -> bool:
        return capture._preflight_check(self)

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
