"""Live capture health sidecar, so an agent can read capture state mid-recording.

Every few seconds while a recording runs, the capture monitor replaces
``.logs/capture_health.json`` (project-local, beside the bridge log) with the
mic device, levels, mute and gain state, call-mode compensation and active
alerts. ``scripts/capture_status.py`` reads it without touching the recording.
The file lives outside the recording folder on purpose: recording folders hold
only artifacts the library, recovery and export paths understand.

The same poll runs the low-mic backstop: an unmuted mic far below speech level
for 30 s while system audio plays is reported to the owner, whatever caused it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger(__name__)

HEALTH_SCHEMA = 1
HEALTH_FILE = "capture_health.json"
HEALTH_INTERVAL_SECONDS = 5.0
# -60 dBFS peak: well under quiet speech, above the built-in mic's floor.
LOW_MIC_PEAK = 10.0 ** (-60.0 / 20.0)
# System audio at least -40 dBFS peak counts as something playing.
SYS_ACTIVE_PEAK = 10.0 ** (-40.0 / 20.0)
LOW_MIC_SECONDS = 30.0


def default_health_path() -> Path:
    """``<project>/.logs/capture_health.json``, the bridge log's directory."""
    return Path(__file__).resolve().parents[2] / ".logs" / HEALTH_FILE


def _dbfs(peak: float | None) -> float | None:
    if peak is None:
        return None
    return round(20.0 * math.log10(peak), 1) if peak > 0 else -120.0


def _peak(resource: object | None) -> float | None:
    # ``peak_level`` decays on every read and belongs to the meter; peek at the
    # held peak instead so this monitor never drains what the owner sees.
    value = getattr(resource, "_held_peak", None)
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _since(resource: object | None, now: float) -> float | None:
    stamp = getattr(resource, "_last_callback_time", None)
    if stamp is None:
        # System capture has no callback stamp; its ingest progress does.
        progress = getattr(resource, "capture_progress", None)
        if isinstance(progress, dict):
            stamp = progress.get("last_frame_at")
    if not isinstance(stamp, (int, float)) or stamp <= 0:
        return None
    return round(max(0.0, now - float(stamp)), 2)


def write_health(path: Path, payload: dict) -> None:
    """Replace *path* atomically (readers never see a partial file)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


class CaptureHealthMixin:
    """Window levels each monitor poll; publish the sidecar every interval."""

    def _capture_health_path(self) -> Path | None:
        """Sidecar path; None (tests, scripts) publishes nothing."""
        return getattr(self, "_health_path", None)

    def _observe_capture_health(
        self,
        mic: object | None,
        system: object | None,
        aec: object | None,
        *,
        mic_muted: bool,
        sys_muted: bool,
    ) -> None:
        """Track window peaks, run the low-mic rule, publish when due."""
        now = self._monotonic()
        mic_peak = None if mic_muted else _peak(mic)
        sys_peak = None if sys_muted else _peak(system)
        window = getattr(self, "_health_window", None)
        if window is None:
            window = self._health_window = {"mic": 0.0, "sys": 0.0}
        window["mic"] = max(window["mic"], mic_peak or 0.0)
        window["sys"] = max(window["sys"], sys_peak or 0.0)
        self._check_low_mic(mic_peak, sys_peak, now)
        last = getattr(self, "_health_published_at", None)
        if last is not None and now - last < HEALTH_INTERVAL_SECONDS:
            return
        self._health_published_at = now
        payload = self._health_payload(
            mic, system, aec, mic_muted=mic_muted, sys_muted=sys_muted, now=now
        )
        self._health_window = {"mic": 0.0, "sys": 0.0}
        path = self._capture_health_path()
        if path is None:
            return
        try:
            write_health(path, payload)
        except OSError:
            log.debug("capture health sidecar write failed", exc_info=True)

    def _check_low_mic(
        self, mic_peak: float | None, sys_peak: float | None, now: float
    ) -> None:
        """Warn when an unmuted mic stays near-silent while system audio plays."""
        quiet = (
            mic_peak is not None
            and mic_peak < LOW_MIC_PEAK
            and sys_peak is not None
            and sys_peak >= SYS_ACTIVE_PEAK
        )
        if not quiet:
            if mic_peak is None or mic_peak >= LOW_MIC_PEAK:
                self._low_mic_since = None
                self._liveness_event("mic:level_low", None)
            return
        since = getattr(self, "_low_mic_since", None)
        if since is None:
            self._low_mic_since = since = now
        if now - since >= LOW_MIC_SECONDS:
            self._liveness_event(
                "mic:level_low",
                "Microphone level is very low while other audio plays. Check the "
                "Mic menu and that the right microphone is selected.",
                warning=True,
            )

    def _health_payload(
        self,
        mic: object | None,
        system: object | None,
        aec: object | None,
        *,
        mic_muted: bool,
        sys_muted: bool,
        now: float,
    ) -> dict:
        cfg = self._default_cfg()
        session = getattr(self, "_session", None)
        session_dir = getattr(session, "session_dir", None)
        window = self._health_window
        call_mode = bool(getattr(self, "_mic_call_mode", False))
        cached = getattr(self, "_call_mode_uid_cache", None)
        mic_uid = getattr(aec, "_mic_uid", None) if aec is not None else None
        if not mic_uid and cached is not None and cached[0] is mic:
            mic_uid = cached[1]
        return {
            "schema": HEALTH_SCHEMA,
            "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "pid": os.getpid(),
            "state": "paused" if getattr(self, "_paused", False) else "recording",
            "session_dir": str(session_dir) if session_dir else None,
            "elapsed": getattr(self, "_elapsed", None),
            "mic": {
                "uid": mic_uid,
                "muted": mic_muted,
                "window_peak_dbfs": None if mic_muted else _dbfs(window["mic"]),
                "seconds_since_callback": _since(mic, now),
                "gain": getattr(cfg, "MIC_GAIN", 1.0),
                "call_mode": call_mode,
                "call_mode_gain": getattr(cfg, "MIC_CALL_MODE_GAIN", 1.0),
            },
            "sys": {
                "present": system is not None,
                "muted": sys_muted,
                "window_peak_dbfs": None if sys_muted else _dbfs(window["sys"]),
                "seconds_since_callback": _since(system, now),
                "gain": getattr(cfg, "SYS_GAIN", 1.0),
            },
            "aec": {
                "present": aec is not None,
                "seconds_since_callback": _since(aec, now),
            },
            "alerts": sorted(getattr(self, "_liveness_alerts", ())),
        }

    def _observe_capture_held(self) -> None:
        """Publish a muted-level sample while paused or lease-fenced."""
        with self._lock:
            if not self._recording:
                return
            mic = self._audio_recorder
            system = self._sys_capture
            aec = self._aec_capture
        self._observe_capture_health(mic, system, aec, mic_muted=True, sys_muted=True)

    def _publish_capture_idle(self) -> None:
        """Mark the sidecar idle once after a recording ends."""
        if getattr(self, "_health_published_at", None) is None:
            return
        self._health_published_at = None
        self._health_window = None
        self._low_mic_since = None
        path = self._capture_health_path()
        if path is None:
            return
        with contextlib.suppress(OSError):
            write_health(
                path,
                {
                    "schema": HEALTH_SCHEMA,
                    "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "pid": os.getpid(),
                    "state": "idle",
                },
            )
