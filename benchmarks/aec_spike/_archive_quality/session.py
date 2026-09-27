"""
Interactive guided-round driver (capture both formats back to back, then compare) and
the `session` subcommand.
"""

from __future__ import annotations

import argparse
import threading
from collections.abc import Callable
from pathlib import Path

from .capture import (
    _capture_raw,
    _capture_vpio,
    _raw_format_str,
    _validate_label,
    _vpio_format_str,
)
from .compare import _run_compare
from .constants import LOG, RAINBOW_PASSAGE, EmptyCaptureError


# ---------------------------------------------------------------------------
# `session` subcommand -- guided interactive A/B, owner-driven start/stop
# ---------------------------------------------------------------------------
def _wait_for_enter_with_ticker() -> None:
    """Block until ENTER is pressed, printing a once-a-second elapsed ticker.

    This is `session`'s interactive stop signal, passed as the wait_for_stop
    callable to _capture_raw/_capture_vpio -- the audio capture is already
    running in its own callback/thread by the time this is called; this
    function only decides WHEN the capture functions should stop it. Any
    text typed before ENTER is discarded (input()'s return value is ignored)
    -- only the keypress itself matters.
    """
    stop_ticker = threading.Event()

    def _tick() -> None:
        n = 0
        while not stop_ticker.wait(timeout=1.0):
            n += 1
            print(f"  … {n}s", flush=True)

    ticker = threading.Thread(target=_tick, name="archqual-session-ticker", daemon=True)
    ticker.start()
    try:
        input()
    finally:
        stop_ticker.set()
        ticker.join(timeout=2.0)


def _run_guided_round(
    round_label: str,
    start_prompt: str,
    capture_fn: Callable[[Callable[[], None], Path], tuple],
    out_path: Path,
    fmt_fn: Callable[..., str],
) -> tuple:
    """Run one guided capture round: prompt -> record -> report, with retry on empty.

    *capture_fn* is `_capture_raw` or `_capture_vpio` (bound to nothing else --
    called as `capture_fn(_wait_for_enter_with_ticker, out_path)`); *fmt_fn*
    formats that capture_fn's trailing return values into a format string.
    Shared by both rounds so `session` doesn't duplicate the prompt/retry loop
    (spec: reuse the same capture + compare internals, don't copy-paste).

    Returns capture_fn's full return tuple (elapsed, rms_dbfs, ...) for the
    caller to log/inspect further if needed.
    """
    print(f"--- {round_label} ---")
    while True:
        input(start_prompt)
        print()
        print(">>> RECORDING -- READ THE PASSAGE NOW <<<")
        print("Press ENTER the moment you finish.")
        print()
        try:
            result = capture_fn(_wait_for_enter_with_ticker, out_path)
        except EmptyCaptureError:
            print(
                "No audio captured (ENTER pressed instantly?) -- let's try that again."
            )
            print()
            continue
        break

    elapsed, rms_dbfs, *rest = result
    print(f"Saved: {out_path}")
    print(f"duration={elapsed:.2f}s format={fmt_fn(*rest)} rms_dbfs={rms_dbfs:.2f}")
    print()
    return result


def cmd_session(args: argparse.Namespace) -> int:
    label_err = _validate_label(args.label)
    if label_err:
        LOG.error(label_err)
        return 2

    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    off_path = args.evidence_dir / f"archqual_{args.label}_off.wav"
    on_path = args.evidence_dir / f"archqual_{args.label}_on.wav"

    print("=== Archive-quality guided session ===")
    print("Two rounds, SAME passage both times -- you control start/stop with ENTER.")
    print("Round 1: unprocessed baseline. Round 2: VPIO voice processing enabled.")
    print()
    print("Passage to read aloud (both rounds):")
    print()
    print(f"  {RAINBOW_PASSAGE}")
    print()

    _run_guided_round(
        "ROUND 1 of 2 -- VPIO OFF (baseline)",
        "Press ENTER when you're ready to read: ",
        _capture_raw,
        off_path,
        lambda: _raw_format_str(),
    )

    _run_guided_round(
        "ROUND 2 of 2 -- VPIO ON (processed)",
        "Press ENTER when ready -- this enables voice processing on the mic: ",
        _capture_vpio,
        on_path,
        lambda vpio_ch, vpio_sr: _vpio_format_str(vpio_sr, vpio_ch),
    )

    print("=== Running compare (embedded Rainbow Passage as reference) ===")
    return _run_compare(off_path, on_path, RAINBOW_PASSAGE, args.chunk_seconds)
