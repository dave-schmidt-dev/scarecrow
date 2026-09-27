"""
Argument parser and process entry dispatch (--diagnose routes to diagnose.run_diagnose,
else ceiling.run).
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from measure import (
    DEFAULT_BLEED_CHUNK_S,
)

from .ceiling import run
from .constants import (
    DEFAULT_EVIDENCE_DIR,
    DEFAULT_MAX_SECONDS,
    DEFAULT_SESSION_DIR,
    DEFAULT_SWEEP_COARSE_STEP_PPM,
    DEFAULT_SWEEP_FINE_RADIUS_PPM,
    DEFAULT_SWEEP_FINE_STEP_PPM,
    DEFAULT_SWEEP_PPM_MAX,
    DEFAULT_SWEEP_PPM_MIN,
    DEFAULT_SWEEP_WINDOW_S,
    DEFAULT_TIME_WINDOW_S,
)
from .diagnose import run_diagnose


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline AEC3 ceiling test (Stage C / Step 1, Signal-Level AEC "
            "plan). Answers ONE question: with ideal offline alignment, can "
            "livekit's AEC3 (AudioProcessingModule) cancel Scarecrow's real "
            "mic/sys echo bleed at all? Throwaway spike -- see module "
            "docstring for footguns (esp. the SIGABRT-on-partial-frame one)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="DEBUG-level logging"
    )
    parser.add_argument(
        "--session",
        type=Path,
        default=DEFAULT_SESSION_DIR,
        help=f"session directory containing audio.flac + audio_sys.flac "
        f"(default: fixture {DEFAULT_SESSION_DIR})",
    )
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=DEFAULT_MAX_SECONDS,
        help=f"process only the first N seconds of both tracks, to bound "
        f"runtime (default: {DEFAULT_MAX_SECONDS:g})",
    )
    parser.add_argument(
        "--chunk-seconds",
        type=float,
        default=DEFAULT_BLEED_CHUNK_S,
        help="STT chunk width in seconds "
        f"(default: {DEFAULT_BLEED_CHUNK_S:g}, matches scarecrow's BATCH_INTERVAL)",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help=f"directory for the cleaned WAV (default: {DEFAULT_EVIDENCE_DIR}); "
        "gitignored -- never commit its contents (CR-1)",
    )
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="run the drift-vs-fundamental diagnostic instead of the normal "
        "ceiling test: time-resolved ERLE + a drift ppm sweep + a "
        "transcription-based confirmation at the best ppm found. Use this "
        "as a follow-up when the normal run reports FAIL-ceiling, to tell "
        "whether the failure is drift-misaligned audio (fixable by the "
        "future mic+tap aggregate) or a fundamental AEC3 limit.",
    )
    parser.add_argument(
        "--time-window-seconds",
        type=float,
        default=DEFAULT_TIME_WINDOW_S,
        help="--diagnose: width of each time-resolved ERLE window "
        f"(default: {DEFAULT_TIME_WINDOW_S:g})",
    )
    parser.add_argument(
        "--sweep-window-seconds",
        type=float,
        default=DEFAULT_SWEEP_WINDOW_S,
        help="--diagnose: bounded sub-window (seconds) used per drift-sweep "
        f"grid point, to keep the sweep fast (default: {DEFAULT_SWEEP_WINDOW_S:g})",
    )
    parser.add_argument(
        "--sweep-ppm-min",
        type=float,
        default=DEFAULT_SWEEP_PPM_MIN,
        help=f"--diagnose: drift sweep lower bound, ppm (default: {DEFAULT_SWEEP_PPM_MIN:g})",
    )
    parser.add_argument(
        "--sweep-ppm-max",
        type=float,
        default=DEFAULT_SWEEP_PPM_MAX,
        help=f"--diagnose: drift sweep upper bound, ppm (default: {DEFAULT_SWEEP_PPM_MAX:g})",
    )
    parser.add_argument(
        "--sweep-coarse-step-ppm",
        type=float,
        default=DEFAULT_SWEEP_COARSE_STEP_PPM,
        help="--diagnose: coarse sweep step, ppm "
        f"(default: {DEFAULT_SWEEP_COARSE_STEP_PPM:g})",
    )
    parser.add_argument(
        "--sweep-fine-radius-ppm",
        type=float,
        default=DEFAULT_SWEEP_FINE_RADIUS_PPM,
        help="--diagnose: fine sweep +/- radius around the coarse best ppm "
        f"(default: {DEFAULT_SWEEP_FINE_RADIUS_PPM:g})",
    )
    parser.add_argument(
        "--sweep-fine-step-ppm",
        type=float,
        default=DEFAULT_SWEEP_FINE_STEP_PPM,
        help=f"--diagnose: fine sweep step, ppm (default: {DEFAULT_SWEEP_FINE_STEP_PPM:g})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    # --help exits inside parse_args(), before any soundfile/scipy/livekit/
    # scarecrow import.
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    args.session = args.session.expanduser()
    args.evidence_dir = args.evidence_dir.expanduser()

    if args.diagnose:
        return run_diagnose(args)
    return run(args)
