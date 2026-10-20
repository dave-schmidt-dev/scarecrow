"""Live host adapters for ``hw_app_routing_probe.py``: players, capture, CoreAudio.

Everything here touches real hardware or the real OS (CoreAudio, sounddevice,
subprocesses, the filesystem), so tests replace ``LiveHost`` with a fake. Module
import itself is hermetic: heavy libraries load inside methods.
"""

from __future__ import annotations

import contextlib
import hashlib
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import ClassVar

from scarecrow.tap_routing_binding import (
    _DESCRIPTION_FIELDS,
    native_macos_version,
    strict_process_observations,
)
from scripts import app_routing_probe_eval as grade

ROOT = Path(__file__).resolve().parents[1]
ABSENT_BUNDLE_ID = "com.zerodelta.scarecrow.routeprobe.absent"
SCRATCH_LABEL = "hwroute"


class ProbeError(RuntimeError):
    """A setup step failed in a way that makes the run unusable."""


# --- players ------------------------------------------------------------------


class _Role:
    """One tone source: the frequency, the process and its HAL identity."""

    def __init__(self, freq: int, expected_bundle: str | None):
        self.freq, self.expected_bundle = freq, expected_bundle
        self.process = None
        self.seen = False
        self.reported: str | None = None
        self.bundle_id: str | None = None

    def observe(self, rows) -> None:
        for row in rows:
            if self.process is not None and row.get("pid") == self.process.pid:
                self.seen = True
                self.reported = row.get("bundle_id")
                matches = self.expected_bundle in (None, self.reported)
                self.bundle_id = self.reported if self.reported and matches else None

    def describe(self) -> dict:
        return {
            "frequency_hz": self.freq,
            "pid": getattr(self.process, "pid", None),
            "seen_in_hal_process_list": self.seen,
            "expected_bundle_id": self.expected_bundle,
            "reported_bundle_id": self.reported,
            "bundle_id": self.bundle_id,
        }


class Players:
    """Common start/resolve/stop behavior for the disposable tone sources."""

    FREQS: ClassVar[dict[str, int]] = {}

    def __init__(self, scratch: Path, log):
        self.scratch, self.log = scratch, log
        self.roles: dict[str, _Role] = {}

    @property
    def freqs(self) -> dict[str, int]:
        """Tone frequency per role, known before the players start."""
        return dict(self.FREQS)

    @property
    def other_bundle(self) -> str:
        other = self.roles.get("other")
        return other.bundle_id if other and other.bundle_id else ABSENT_BUNDLE_ID

    def resolve(self, rows) -> None:
        for role in self.roles.values():
            role.observe(rows)

    def all_seen(self) -> bool:
        return all(role.seen for role in self.roles.values())

    def resolved(self) -> bool:
        return all(role.bundle_id for role in self.roles.values())

    def alive(self) -> bool:
        return all(r.process and r.process.poll() is None for r in self.roles.values())

    def stop(self) -> bool:
        clean = True
        for role in self.roles.values():
            process = role.process
            if process is None:
                continue
            try:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=5)
            except Exception:
                clean = False
                with contextlib.suppress(Exception):
                    process.kill()
                    process.wait(timeout=5)
        return clean


class ToneApps(Players):
    """Two disposable background apps with their own bundle IDs and tones."""

    FREQS: ClassVar[dict[str, int]] = {"player": 719, "other": 1237}

    def start(self) -> None:
        from scripts.qualify_app_audio_route import TONE_SWIFT

        source = self.scratch / "Tone.swift"
        source.write_text(TONE_SWIFT)
        suffix = "".join(c for c in self.scratch.name if c.isalnum())
        for name, freq in self.FREQS.items():
            bundle = f"com.zerodelta.scarecrow.routeprobe.{suffix}.{name}"
            contents = self.scratch / f"{name}.app" / "Contents"
            binary = contents / "MacOS" / "Tone"
            binary.parent.mkdir(parents=True)
            (contents / "Info.plist").write_bytes(
                plistlib.dumps(
                    {
                        "CFBundleIdentifier": bundle,
                        "CFBundleExecutable": "Tone",
                        "CFBundlePackageType": "APPL",
                        "LSBackgroundOnly": True,
                    }
                )
            )
            self.log(f"compiling disposable tone app '{name}' ({bundle})")
            subprocess.run(
                ["xcrun", "swiftc", str(source), "-o", str(binary)],
                check=True,
                timeout=120,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            role = self.roles[name] = _Role(freq, bundle)
            role.process = subprocess.Popen(
                [str(binary), str(freq)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.log(f"started '{name}' pid {role.process.pid} at {freq} Hz")


class AfplayPlayer(Players):
    """``afplay`` on a generated WAV; a bare CLI, so it may have no bundle ID."""

    FREQS: ClassVar[dict[str, int]] = {"player": 719}
    DURATION_S = 150

    def start(self) -> None:
        import math
        import struct
        import wave

        rate, freq = 48000, self.FREQS["player"]
        path = self.scratch / "tone.wav"
        self.log(f"writing {self.DURATION_S} s scratch tone {path.name}")
        with wave.open(str(path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            second = struct.pack(
                f"<{rate}h",
                *(
                    int(0.08 * 32767 * math.sin(2 * math.pi * freq * i / rate))
                    for i in range(rate)
                ),
            )
            for _ in range(self.DURATION_S):  # 719 Hz is whole cycles per second
                out.writeframes(second)
        role = self.roles["player"] = _Role(freq, None)
        role.process = subprocess.Popen(
            ["/usr/bin/afplay", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.log(f"started afplay pid {role.process.pid} at {freq} Hz")


# --- capture ------------------------------------------------------------------


class LiveCapture:
    """One input stream on the aggregate; keeps tap-mix blocks with timestamps."""

    MAX_BLOCKS = 60000

    def __init__(self, handle, clock=time.monotonic):
        self.handle, self.clock = handle, clock
        self.stream = None
        self.blocks: list = []
        self.truncated = False

    def start(self) -> None:
        import sounddevice as sd

        mic = self.handle.mic_channels
        channels = mic + self.handle.tap_channels

        def callback(indata, frames, _time, status):
            if len(self.blocks) >= self.MAX_BLOCKS:
                self.truncated = True
                return
            mono = indata[:, mic:].mean(axis=1).astype("float32")
            text = str(status) if status else ""
            self.blocks.append((self.clock(), mono, text))

        self.stream = sd.InputStream(
            device=self.handle.device_index,
            samplerate=self.handle.sample_rate,
            channels=channels,
            dtype="float32",
            callback=callback,
        )
        self.stream.start()

    def collect(self, t_lo: float, t_hi: float) -> grade.CaptureSlice:
        picked = tuple(b for b in list(self.blocks) if t_lo < b[0] <= t_hi)
        return grade.CaptureSlice(int(self.handle.sample_rate), picked, t_lo, t_hi)

    def close(self) -> bool:
        clean = True
        if self.stream is not None:
            for action in (self.stream.stop, self.stream.close):
                try:
                    action()
                except Exception:
                    clean = False
        return clean and not self.truncated


# --- host ---------------------------------------------------------------------


def _run_text(command: list[str], cwd: Path | None = None) -> str:
    """Return a command's stripped stdout, or ``unavailable``; never raises."""
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=15, cwd=cwd, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return "unavailable"
    return (
        done.stdout.strip() if done.returncode == 0 and done.stdout else "unavailable"
    )


class LiveHost:
    """Real CoreAudio, sounddevice, subprocess and filesystem access."""

    def preflight(self) -> None:
        if sys.platform != "darwin":
            raise ProbeError("macOS is required")

    def environment(self) -> dict:
        sdk_path = _run_text(["xcrun", "--show-sdk-path"])
        header = (
            Path(sdk_path)
            / "System/Library/Frameworks/CoreAudio.framework/Headers/CATapDescription.h"
        )
        evidence: dict = {"path": str(header)}
        try:
            text = header.read_text(errors="replace")
            evidence.update(
                sha256=hashlib.sha256(text.encode()).hexdigest(),
                declares_bundleIDs="bundleIDs" in text,
                declares_processRestoreEnabled="processRestoreEnabled" in text,
                declares_muteBehavior="muteBehavior" in text,
            )
        except OSError:
            evidence["error"] = "unreadable"
        try:
            from importlib.metadata import version

            pyobjc = version("pyobjc-framework-CoreAudio")
        except Exception:
            pyobjc = "unavailable"
        return {
            "macos_version": _run_text(["sw_vers", "-productVersion"]),
            "macos_build": _run_text(["sw_vers", "-buildVersion"]),
            "native_macos_version": native_macos_version(),
            "sdk_version": _run_text(["xcrun", "--show-sdk-version"]),
            "sdk_path": sdk_path,
            "catapdescription_header": evidence,
            "description_fields": [getter for getter, _ in _DESCRIPTION_FIELDS],
            "pyobjc_framework_coreaudio": pyobjc,
            "git_head": _run_text(["git", "rev-parse", "HEAD"], cwd=ROOT),
            "python": sys.version.split()[0],
        }

    def make_api(self):
        from scarecrow.tap_routing_binding import LazyCoreAudioTapAPI

        return LazyCoreAudioTapAPI()

    def create_aggregate(self, mic_uid: str):
        from scarecrow.audio_tap import create_mic_tap_aggregate

        return create_mic_tap_aggregate(mic_uid)

    def destroy_aggregate(self, handle) -> None:
        from scarecrow.audio_tap import destroy_mic_tap_aggregate

        destroy_mic_tap_aggregate(handle)

    def open_capture(self, handle) -> LiveCapture:
        return LiveCapture(handle)

    def observe(self) -> list[dict]:
        return [
            {"pid": r.pid, "bundle_id": r.bundle_id, "output_active": r.output_active}
            for r in strict_process_observations()
        ]

    def make_scratch(self) -> Path:
        tool = Path.home() / ".agent/bin/scratch-dir"
        if tool.exists():
            text = _run_text([str(tool), SCRATCH_LABEL])
            if text != "unavailable":
                return Path(text)
        return Path(tempfile.mkdtemp(prefix=f"{SCRATCH_LABEL}."))

    def remove_scratch(self, path: Path) -> bool:
        """Delete exactly *path*, which this process created, and nothing else."""
        if (
            not path.is_absolute()
            or path.is_symlink()
            or not path.name.startswith(SCRATCH_LABEL + ".")
        ):
            return False
        shutil.rmtree(path)
        return not path.exists()

    def make_players(self, kind: str, scratch: Path, log) -> Players:
        return (AfplayPlayer if kind == "afplay" else ToneApps)(scratch, log)
