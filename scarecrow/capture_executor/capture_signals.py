"""Quiet capture degradation the liveness monitor turns into owner warnings.

``monitoring.py`` catches sources that stop: no frames, stalled callbacks, a
stuck writer. This module catches sources that keep running but lose audio:

* a microphone delivering exact digital silence (hardware mute, revoked
  microphone access, a dead interface), which a real microphone never does
  because it always has a noise floor;
* counted drops (input overflows, a full AEC queue) that used to reach only a
  log line, or the user once per recorder.

System audio is deliberately not checked for silence: a process tap delivers
exact zeros whenever nothing is playing, so silence there is normal.
"""

from __future__ import annotations

from collections.abc import Mapping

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
