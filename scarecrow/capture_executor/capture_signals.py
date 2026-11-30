"""Quiet capture degradation the liveness monitor turns into owner warnings.

``monitoring.py`` catches sources that stop: no frames, stalled callbacks, a
stuck writer. This module catches sources that keep running but lose audio:

* a microphone delivering exact digital silence (hardware mute, revoked
  microphone access, a dead interface), which a real microphone never does
  because it always has a noise floor;
* counted drops (input overflows, a full AEC queue) that used to reach only a
  log line, or the user once per recorder;
* another app's call voice processing quieting the built-in mic by about
  32 dB, which is compensated live (``scarecrow/mic_call_mode.py``).

System audio is deliberately not checked for silence: a process tap delivers
exact zeros whenever nothing is playing, so silence there is normal.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from scarecrow import mic_call_mode

log = logging.getLogger(__name__)

_DROP_LABELS = {
    "input_overflow": "input overflow",
    "queue_full": "processing queue full",
}


class CaptureSignalsMixin:
    """Silence and drop-count checks run from ``_monitor_capture_liveness``."""

    # Long enough that a hardware buffer warm-up never trips it; short enough
    # that a muted interface is reported before much of a meeting is lost.
    _SILENCE_SECONDS = 12.0
    # Drops come in bursts under load; one warning per window carries the
    # running total instead of one warning per poll.
    _DROP_REPORT_INTERVAL_SECONDS = 60.0

    def _check_mic_silence(self, mic: object | None, *, active: bool) -> None:
        """Warn once per incident while the raw mic delivers only zero samples."""
        snapshot = getattr(mic, "capture_progress", None) if active else None
        if not isinstance(snapshot, Mapping) or "last_signal_at" not in snapshot:
            self._liveness_event("mic:silence", None)
            return
        first_frame = float(snapshot.get("first_frame_at", 0.0) or 0.0)
        if not int(snapshot.get("frame_count", 0) or 0) or not first_frame:
            self._liveness_event("mic:silence", None)
            return
        baseline = max(
            float(snapshot.get("last_signal_at", 0.0) or 0.0),
            first_frame,
            self._liveness_rearm.get("mic", 0.0),
        )
        silent = self._monotonic() - baseline >= self._SILENCE_SECONDS
        self._liveness_event(
            "mic:silence",
            (
                "Microphone is sending only silence. Check that it is not muted "
                "and that Scarecrow has microphone access."
            )
            if silent
            else None,
            warning=True,
        )

    def _check_mic_call_mode(self, mic: object | None, aec: object | None) -> None:
        """Apply or clear the call-mode make-up gain from a live device reading."""
        if mic is None and aec is None:
            self._clear_mic_call_mode()
            return
        state = mic_call_mode.read_call_mode(self._call_mode_mic_uid(mic, aec))
        if state is None:  # failed read: keep the last known state
            return
        if state == bool(getattr(self, "_mic_call_mode", False)):
            return
        self._mic_call_mode = state
        self._default_cfg().MIC_CALL_MODE_GAIN = (
            mic_call_mode.CALL_MODE_GAIN if state else 1.0
        )
        log.warning(
            "mic_call_mode %s: built-in mic %s; make-up gain %+.0f dB",
            "on" if state else "off",
            "in call voice-processing mode" if state else "back to normal",
            mic_call_mode.CALL_MODE_GAIN_DB if state else 0.0,
        )
        # The transition already deduplicates this informational status. Do not
        # put successful compensation in the active incident set.
        self._runtime_status(
            "Microphone adjusted for call"
            if state
            else "Microphone returned to normal",
            warning=False,
        )

    def _clear_mic_call_mode(self) -> None:
        """Drop the make-up gain at a capture boundary; the next poll re-reads."""
        if getattr(self, "_mic_call_mode", False):
            self._mic_call_mode = False
            self._default_cfg().MIC_CALL_MODE_GAIN = 1.0

    def _call_mode_mic_uid(self, mic: object | None, aec: object | None) -> str | None:
        """CoreAudio UID of the mic being captured, cached per raw recorder."""
        uid = getattr(aec, "_mic_uid", None) if aec is not None else None
        if isinstance(uid, str) and uid:
            return uid
        cached = getattr(self, "_call_mode_uid_cache", None)
        if cached is not None and cached[0] is mic:
            return cached[1]
        uid = None
        try:
            import sounddevice as sd

            index = getattr(mic, "_opened_device_id", None)
            name = None if index is None else sd.query_devices(index).get("name")
            uid = self._selected_mic_uid(name)
        except Exception:
            log.debug("Could not resolve the recording mic UID", exc_info=True)
        self._call_mode_uid_cache = (mic, uid)
        return uid

    def _check_drop_counts(self, source: str, resource: object | None) -> None:
        """Report new drops at most once per window, with the running total."""
        counts = getattr(resource, "drop_counts", None)
        if resource is None or not isinstance(counts, Mapping):
            return
        reports = self._drop_reports
        previous = reports.get(source)
        if previous is None or previous[0] is not resource:
            # A rebuilt source counts from zero; never diff across resources.
            # Holding the resource (not its id) rules out address reuse.
            previous = (resource, 0, float("-inf"))
            reports[source] = previous
        _, reported, reported_at = previous
        total = sum(int(value or 0) for value in counts.values())
        now = self._monotonic()
        if total <= reported or now - reported_at < self._DROP_REPORT_INTERVAL_SECONDS:
            return
        reports[source] = (resource, total, now)
        detail = ", ".join(
            f"{_DROP_LABELS.get(name, name)} {int(value)}"
            for name, value in sorted(counts.items())
            if int(value or 0) > 0
        )
        # The status line has no timestamp; the log line dates each burst so it
        # can be matched against slow-STT warnings and machine load afterward.
        log.warning(
            "Capture drops: source=%s new=%d total=%d (%s)",
            source,
            total - reported,
            total,
            detail,
        )
        plural = "" if total == 1 else "s"
        if source == "aec":
            message = (
                f"Echo-cancelled audio dropped {total} block{plural} ({detail}). "
                "The live transcript may have gaps; the raw recording is unaffected."
            )
        else:
            message = (
                f"Microphone audio dropped {total} time{plural} ({detail}). The "
                "recording may have short gaps."
            )
        self._runtime_status(message, warning=True)
