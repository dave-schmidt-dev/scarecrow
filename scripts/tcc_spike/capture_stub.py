#!/usr/bin/env python3
"""Capture a short mic and Process Tap sample and emit one JSON health line.

This intentionally does not share the recorder's persistence or threading
machinery.  It is a disposable attribution probe, not a recording service.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# launchd starts with a minimal, arbitrary working directory.  Make the
# production read-only import below deterministic without requiring install.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@dataclass
class _SampleStats:
    frames: int = 0
    sum_squares: float = 0.0

    def add(self, block: Any) -> None:
        """Accumulate a sounddevice callback block without retaining audio."""
        try:
            values = block.reshape(-1)
        except AttributeError:
            values = block
        for value in values:
            normalized = float(value)
            # int16 callbacks are deliberately requested below.
            if abs(normalized) > 1.0:
                normalized /= 32768.0
            self.sum_squares += normalized * normalized
            self.frames += 1

    @property
    def rms(self) -> float:
        return math.sqrt(self.sum_squares / self.frames) if self.frames else 0.0


def _capture(device: int | None, seconds: float) -> tuple[_SampleStats, str | None]:
    """Open a bounded input stream and return aggregate stats and any error."""
    stats = _SampleStats()
    try:
        import sounddevice as sd

        def callback(indata: Any, frames: int, _time: Any, status: Any) -> None:
            del frames, _time
            if status:
                # Callback status does not make the data unusable, so retain it
                # in the surrounding result instead of raising in audio thread.
                nonlocal callback_status
                callback_status = str(status)
            stats.add(indata)

        callback_status: str | None = None
        with sd.InputStream(
            device=device,
            channels=1,
            dtype="int16",
            callback=callback,
        ):
            time.sleep(seconds)
        return stats, callback_status
    except Exception as exc:  # Health output must preserve permission/device failures.
        return stats, f"{type(exc).__name__}: {exc}"


def collect_health(seconds: float = 2.0) -> dict[str, Any]:
    """Sample microphone and the existing Process Tap path, then clean up."""
    result: dict[str, Any] = {
        "mic_frames": 0,
        "mic_rms": 0.0,
        "tap_frames": 0,
        "tap_rms": 0.0,
        "ts": datetime.now(UTC).isoformat(),
        "tap_api_status": None,
    }
    mic, mic_error = _capture(None, seconds)
    result.update(mic_frames=mic.frames, mic_rms=mic.rms)
    if mic_error:
        result["mic_error"] = mic_error

    handle = None
    try:
        from scarecrow.audio_tap import create_system_tap, destroy_system_tap

        handle = create_system_tap()
        if handle is None:
            result["tap_unavailable"] = True
            result["tap_error"] = "create_system_tap returned None"
        else:
            # The existing API returns no CoreAudio status.  A created handle is
            # the closest honest signal; non-silent frames remain the TCC gate.
            result["tap_api_status"] = 0
            tap, tap_error = _capture(handle.device_index, seconds)
            result.update(tap_frames=tap.frames, tap_rms=tap.rms)
            if tap_error:
                result["tap_error"] = tap_error
    except Exception as exc:
        result["tap_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if handle is not None:
            try:
                destroy_system_tap(handle)
            except Exception as exc:
                result["tap_cleanup_error"] = f"{type(exc).__name__}: {exc}"
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=2.0)
    parser.add_argument(
        "--output",
        type=Path,
        help="atomically write the health JSON for a launchd harness",
    )
    args = parser.parse_args()
    if args.seconds <= 0:
        parser.error("--seconds must be positive")
    health = collect_health(args.seconds)
    payload = json.dumps(health, sort_keys=True)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.output.with_suffix(args.output.suffix + ".tmp")
        temporary.write_text(payload + "\n")
        os.replace(temporary, args.output)
    print(payload, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
