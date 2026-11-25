"""Stream suspend and resume mixin for EchoCancelledCapture."""

from __future__ import annotations

import logging

from scarecrow._coreaudio import mic_is_bluetooth

log = logging.getLogger(__name__)


class SuspendMixin:
    """Stream suspend and resume for EchoCancelledCapture."""

    @property
    def is_suspended(self) -> bool:
        """True if the capture audio stream is currently suspended."""
        return getattr(self, "_is_suspended", False)

    @property
    def resume_failed(self) -> bool:
        """True after a resume that left the stream stopped; cleared by start."""
        return getattr(self, "_resume_failed", False)

    def suspend_stream(self) -> bool:
        """Suspend the capture audio stream without tearing down the aggregate.

        Returns:
            True if the stream is now suspended, False otherwise.
        """
        if getattr(self, "_is_suspended", False):
            return True

        if (
            getattr(self, "_stream", None) is None
            or getattr(self, "_handle", None) is None
        ):
            return False

        if mic_is_bluetooth(self._handle.mic_uid):
            return False

        was_alive = self.is_alive
        self._was_alive_at_suspend = was_alive

        try:
            with self._open_admission():
                stream = self._stream
                if stream is None:
                    return False

                stopped_ok = True
                try:
                    stream.stop(ignore_errors=False)
                except Exception as exc:
                    log.warning(
                        "EchoCancelledCapture.suspend_stream: stream.stop failed: %s",
                        exc,
                    )
                    try:
                        stopped_ok = bool(stream.stopped)
                    except Exception:
                        stopped_ok = False

                if not stopped_ok:
                    return False

                self._is_suspended = True
                if was_alive:
                    self._last_callback_time = 0.0
                if self._support_archive is not None:
                    self._support_archive.record_event("stream_suspend")
                return True
        except Exception as exc:
            log.warning("EchoCancelledCapture.suspend_stream failed: %s", exc)
            return False

    def resume_stream(self) -> bool:
        """Resume the suspended capture audio stream.

        Returns:
            True if the stream is running, False on resume failure.
        """
        if not getattr(self, "_is_suspended", False):
            return True

        try:
            with self._open_admission():
                stream = self._stream
                if stream is None:
                    log.warning("EchoCancelledCapture.resume_stream: no stream present")
                    self._resume_failed = True
                    return False

                # A restarted stream is a fresh start: with nothing playing the
                # aggregate delivers no callbacks until system audio flows
                # (measured 2026-11-19). Clear the first-callback flag before
                # start so the owner reads the raw microphone until then,
                # exactly as on a cold start, instead of a stalled capture.
                # A capture that was already dead at suspend keeps its stale
                # stamp so recovery still sees it.
                if getattr(self, "_was_alive_at_suspend", False):
                    self._first_callback_received = False
                    self._first_callback_monotonic_ns = None
                    self._arm_callback_silence_diagnostic()
                try:
                    stream.start()
                except Exception as exc:
                    log.warning(
                        "EchoCancelledCapture.resume_stream: stream.start failed: %s",
                        exc,
                    )
                    self._resume_failed = True
                    return False

                active = False
                try:
                    active = bool(stream.active)
                except Exception:
                    active = False

                if not active:
                    log.warning(
                        "EchoCancelledCapture.resume_stream: "
                        "stream is not active after start"
                    )
                    self._resume_failed = True
                    return False

                self._was_alive_at_suspend = False
                self._is_suspended = False
                self._resume_failed = False
                if self._support_archive is not None:
                    self._support_archive.record_event("stream_resume")
                return True
        except Exception as exc:
            log.warning("EchoCancelledCapture.resume_stream failed: %s", exc)
            self._resume_failed = True
            return False
