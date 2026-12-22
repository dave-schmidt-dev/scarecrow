"""Probes and quiet-room checks for ``scripts/hw_pause_mic_release.py``.

Holds the tone player, the callback monitor, the CoreAudio input probes, the
quiet-Resume phase and the archive timeline check. Measured on 2026-11-19: a
restarted echo-cancelled stream delivers no callbacks until system audio
plays, so a quiet Resume must run on the raw microphone, raise no
echo-cancellation alarm, and return to the echo-cancelled stream once audio
starts.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import threading
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np

from scarecrow import _coreaudio
from scarecrow.session_layout import ARCHIVE_ALIGNMENT

PROP_PROCESS_IS_RUNNING_INPUT: int = int.from_bytes(b"piri", "big")
PROP_DEVICE_IS_RUNNING_SOMEWHERE: int = int.from_bytes(b"gone", "big")

DEFAULT_SAMPLE_RATE: int = 48000
DEFAULT_TONE_FREQ: float = 440.0
DEFAULT_TONE_AMP: float = 0.05
DEFAULT_TONE_DURATION_S: float = 180.0
SYSTEM_PEAK_WINDOW_S: float = 1.0
# A stream resumed about 2 s after the tone stopped sometimes got callbacks
# at once (2026-11-19 runs). Likely cause, not isolated: the output device
# is still running. A quiet cycle waits this long after the tone stops.
QUIET_SETTLE_S: float = 8.0

# The one error a quiet Resume shares with a quiet Start: an idle tap cannot
# be told apart from a broken one, so the owner reports it after its grace.
QUIET_TAP_ERROR = "sys delivered no frames within"
AEC_ALARMS = ("aec degraded", "echo cancellation")
_NS = 1_000_000_000


def generate_tone_file(path: Path) -> None:
    """Generate quiet 440 Hz sine tone in scratch directory."""
    n = int(DEFAULT_TONE_DURATION_S * DEFAULT_SAMPLE_RATE)
    t = np.linspace(0, DEFAULT_TONE_DURATION_S, n, endpoint=False, dtype=np.float32)
    wave_data = (
        DEFAULT_TONE_AMP * np.sin(2 * np.pi * DEFAULT_TONE_FREQ * t) * 32767
    ).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(DEFAULT_SAMPLE_RATE)
        wf.writeframes(wave_data.tobytes())


class TonePlayer:
    """Manages quiet tone playback through an afplay subprocess."""

    def __init__(self, tone_path: Path) -> None:
        self._path = tone_path
        self._proc: subprocess.Popen | None = None

    def start(self) -> None:
        """Start afplay subprocess if not currently running."""
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                ["afplay", str(self._path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def stop(self) -> None:
        """Terminate and clean up afplay subprocess."""
        if self._proc is not None:
            with contextlib.suppress(Exception):
                self._proc.terminate()
                self._proc.wait(timeout=1.0)
            if self._proc.poll() is None:
                with contextlib.suppress(Exception):
                    self._proc.kill()
            self._proc = None


class CallbackMonitor:
    """Wraps EchoCancelledCapture._callback_inner to record frame metrics."""

    def __init__(self, aec: object) -> None:
        self.aec = aec
        self.lock = threading.Lock()
        self.armed = False
        self.resume_time: float | None = None
        self.first_nonzero_mic_time: float | None = None
        self.system_peak: float = 0.0
        self.mic_peak: float = 0.0
        self.callbacks_after_resume: int = 0
        self.orig_cb = aec._callback_inner
        aec._callback_inner = self._wrapper

    def update_capture(self, aec: object) -> None:
        """Re-install wrapper on a new capture instance if replaced."""
        self.uninstall()
        self.aec, self.orig_cb = aec, aec._callback_inner
        aec._callback_inner = self._wrapper

    def arm(self, t_resume: float) -> None:
        """Arm monitor to observe frames delivered after resume."""
        with self.lock:
            self.resume_time, self.first_nonzero_mic_time = t_resume, None
            self.system_peak, self.armed = 0.0, True
            self.mic_peak, self.callbacks_after_resume = 0.0, 0

    def disarm(self) -> None:
        """Disarm monitor after post-resume sampling finishes."""
        with self.lock:
            self.armed = False

    def uninstall(self) -> None:
        """Restore original callback method on instance dict."""
        with contextlib.suppress(Exception):
            del self.aec.__dict__["_callback_inner"]

    def _wrapper(self, indata: np.ndarray, status: object, **kwargs: object) -> None:
        try:
            now = time.monotonic()
            with self.lock:
                if self.armed and self.resume_time and now >= self.resume_time:
                    ch = getattr(self.aec, "_mic_channels", 1)
                    self.callbacks_after_resume += 1
                    self.mic_peak = max(
                        self.mic_peak, float(np.max(np.abs(indata[:, :ch])))
                    )
                    if self.first_nonzero_mic_time is None and np.any(
                        indata[:, :ch] != 0
                    ):
                        self.first_nonzero_mic_time = now
                    if (
                        now - self.resume_time <= SYSTEM_PEAK_WINDOW_S
                        and indata.shape[1] > ch
                    ):
                        peak = float(np.max(np.abs(indata[:, ch:])))
                        self.system_peak = max(self.system_peak, peak)
        finally:
            self.orig_cb(indata, status, **kwargs)


def check_mic_running(
    proc_obj: int | None,
    mic_device_id: int | None,
) -> tuple[bool | None, bool, bool, str]:
    """Check whether microphone input is currently active.

    Returns:
        ``(running, own_process_running, device_running, source)``. ``running``
        is ``None`` and ``source`` is ``"unreadable"`` when neither CoreAudio
        property could be read, so an unreadable state never counts as released.
    """
    own = (
        _coreaudio.get_uint32_property(proc_obj, PROP_PROCESS_IS_RUNNING_INPUT)
        if proc_obj
        else None
    )
    dev = (
        _coreaudio.get_uint32_property(mic_device_id, PROP_DEVICE_IS_RUNNING_SOMEWHERE)
        if mic_device_id
        else None
    )
    own_r, dev_r = bool(own), bool(dev)
    if own is not None:
        return own_r, own_r, dev_r, "process"
    if dev is not None:
        return dev_r, own_r, dev_r, "device"
    return None, own_r, dev_r, "unreadable"


def snapshot_devices() -> dict[int, str | None]:
    """Return map of AudioObjectID -> UID for all CoreAudio devices."""
    try:
        return {
            d: _coreaudio.get_string_property(d, _coreaudio.PROP_DEVICE_UID)
            for d in _coreaudio.list_device_ids()
        }
    except Exception:
        return {}


async def run_quiet_resume_phase(
    owner: Any,
    runtime: Any,
    monitor: CallbackMonitor,
    tone_player: TonePlayer,
    t_resume: float,
    *,
    hold_s: float,
    timeout_s: float,
) -> tuple[dict[str, Any], list[str]]:
    """Hold silence after a Resume, then start the tone and time the return.

    Returns:
        The phase metrics and the reasons it failed (empty when it passed).
    """
    failures: list[str] = []
    aec, rec = owner.aec_capture, owner.audio_recorder
    resume_ns = time.monotonic_ns() - int((time.monotonic() - t_resume) * _NS)
    raw_first: float | None = None
    kinds: list[str | None] = []
    alive_throughout = True
    while time.monotonic() - t_resume < hold_s:
        if raw_first is None and int(rec.capture_progress.get("frame_count", 0)) > 0:
            raw_first = time.monotonic() - t_resume
        kinds.append(getattr(owner, "_stt_source_kind", None))
        alive_throughout = alive_throughout and bool(aec.is_alive)
        await asyncio.sleep(0.05)
    with monitor.lock:
        quiet_callbacks = monitor.callbacks_after_resume
    state = getattr(runtime.state, "name", str(runtime.state))
    if raw_first is None or raw_first > timeout_s:
        failures.append(f"Raw mic delivered no frames within {timeout_s:.1f}s")
    if state != "RECORDING":
        failures.append(f"Runtime left RECORDING during the quiet hold ({state})")
    if not alive_throughout:
        failures.append("Echo-cancelled capture read as dead during the quiet hold")
    if quiet_callbacks:
        # Not a code failure, but the quiet path went unchecked this cycle.
        failures.append(
            f"The quiet hold was not quiet ({quiet_callbacks} callbacks): system "
            "audio was still active at Resume. Rerun with nothing else playing"
        )
    elif kinds[-1:] != ["raw"] or aec.has_received_callback:
        failures.append("Transcription did not run on the raw mic while quiet")

    tone_ns, t_tone = time.monotonic_ns(), time.monotonic()
    monitor.arm(t_tone)
    tone_player.start()
    aec_return: float | None = None
    back_on_aec: float | None = None
    while time.monotonic() - t_tone < timeout_s + SYSTEM_PEAK_WINDOW_S:
        with monitor.lock:
            first = monitor.first_nonzero_mic_time
        if aec_return is None and first is not None:
            aec_return = first - t_tone
        if back_on_aec is None and getattr(owner, "_stt_source_kind", None) == "aec":
            back_on_aec = time.monotonic() - t_tone
        if back_on_aec is not None and time.monotonic() - t_tone >= 1.2:
            break
        await asyncio.sleep(0.01)
    with monitor.lock:
        system_peak, mic_peak = monitor.system_peak, monitor.mic_peak
        callbacks = monitor.callbacks_after_resume
    if aec_return is None or aec_return > timeout_s:
        failures.append(f"Echo-cancelled audio not back {timeout_s:.1f}s after tone")
    if system_peak == 0.0:
        failures.append("System peak after the tone started is exactly 0.0")
    if back_on_aec is None:
        failures.append("Transcription did not return to the echo-cancelled mic")
    return {
        "quiet_hold_s": hold_s,
        "quiet_callbacks": quiet_callbacks,
        "raw_first_frame_seconds": raw_first,
        "stt_kinds_during_quiet": sorted({str(kind) for kind in kinds}),
        "aec_alive_throughout": alive_throughout,
        "runtime_state": state,
        "aec_return_seconds": aec_return,
        "stt_back_on_aec_seconds": back_on_aec,
        "system_peak_after_tone": system_peak,
        "mic_peak_after_tone": mic_peak,
        "callbacks_after_tone": callbacks,
        "resume_ns": resume_ns,
        "tone_ns": tone_ns,
    }, failures


def _spans(entry: dict[str, Any]) -> list[tuple[int, int]]:
    """Host-clock ``(start_ns, end_ns)`` of each anchored run of frames."""
    anchors, rate = entry.get("anchors") or [], int(entry.get("sample_rate") or 0)
    ends = [frame for frame, _ns in anchors[1:]] + [entry.get("mapped_end_frame") or 0]
    return [
        (int(ns), int(ns) + max(0, end - frame) * _NS // rate)
        for (frame, ns), end in zip(anchors, ends, strict=True)
        if rate
    ]


def check_archive_alignment(
    recordings_root: Path, quiet_windows: list[tuple[int, int]]
) -> dict[str, Any]:
    """Check both archives sit correctly on the host clock around a quiet Resume.

    For each ``(resume_ns, tone_ns)`` window the microphone archive must cover
    the quiet stretch, and the system archive must hold no frames inside it
    and must restart with an anchor at the tone, not earlier. A system track
    appended without a new anchor would play shifted against the microphone.
    """
    result: dict[str, Any] = {"sources": {}, "windows": [], "failures": []}
    paths = sorted(
        ARCHIVE_ALIGNMENT.at(folder)
        for folder in recordings_root.rglob("*")
        if folder.is_dir() and ARCHIVE_ALIGNMENT.at(folder).is_file()
    )
    if not paths:
        result["failures"].append("The archive alignment sidecar was not written")
        return result
    spans: dict[str, list[tuple[int, int]]] = {}
    for entry in json.loads(paths[0].read_text(encoding="utf-8")).get("assets", []):
        source = str(entry.get("source"))
        spans.setdefault(source, []).extend(_spans(entry))
        result["sources"][source] = {
            "anchors": len(entry.get("anchors") or []),
            "written_frames": entry.get("written_frames"),
            "unknown_reason": entry.get("unknown_reason"),
        }
    mic, system = spans.get("mic", []), spans.get("sys", [])
    if not mic or not system:
        result["failures"].append(f"No anchored mic and sys archive: {sorted(spans)}")
        return result
    for resume_ns, tone_ns in quiet_windows:
        lo, hi = resume_ns + _NS // 2, tone_ns - _NS // 2
        covered = sum(max(0, min(e, hi) - max(s, lo)) for s, e in mic)
        inside = sum(max(0, min(e, hi) - max(s, lo)) for s, e in system)
        restart = min((s for s, _e in system if s >= hi), default=None)
        offset = None if restart is None else (restart - tone_ns) / _NS
        result["windows"].append(
            {
                "quiet_seconds": (tone_ns - resume_ns) / _NS,
                "mic_coverage": covered / max(1, hi - lo),
                "sys_seconds_inside_quiet": inside / _NS,
                "sys_restart_after_tone_seconds": offset,
            }
        )
        if hi > lo and covered < 0.9 * (hi - lo):
            result["failures"].append("Mic archive does not cover the quiet stretch")
        if inside > _NS // 10:
            result["failures"].append("System frames are placed in the quiet stretch")
        if offset is None or not -0.5 <= offset <= 2.0:
            result["failures"].append("System archive did not re-anchor at the tone")
    return result
