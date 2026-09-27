"""Argument parser and process entry dispatch (ducking/bleed subcommands)."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from vpio_capture_spike import (
    DEFAULT_EVIDENCE_DIR,
)

from .bleed_helpers import cmd_bleed
from .constants import (
    DEFAULT_BLEED_AUDIO,
    DEFAULT_BLEED_CHUNK_S,
    DEFAULT_BLEED_DURATION_S,
    DEFAULT_DUCKING_CYCLES,
    DEFAULT_DUCKING_WINDOW_S,
)
from .ducking import cmd_ducking


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "AEC spike measurement runner -- Tasks 1.2 (ducking/K-1) and 1.3 "
            "(bleed/K-3), Signal-Level AEC plan. Automates the scriptable half "
            "of each protocol; the owner's listen-back (ducking, CR-10) and "
            "the scripted double-talk read (bleed/K-6) are NOT automated -- "
            "see signal-level-aec-2026-07-19.md Sec.5, Tasks 1.2/1.3."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="DEBUG-level logging"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ducking = sub.add_parser(
        "ducking",
        help="Task 1.2 / K-1: does enabling VPIO duck other apps' audio?",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ducking.add_argument(
        "--audio",
        type=Path,
        default=None,
        help="podcast/music file to play over speakers (required unless --no-playback)",
    )
    ducking.add_argument(
        "--window",
        type=float,
        default=DEFAULT_DUCKING_WINDOW_S,
        help=f"seconds per VPIO-on/VPIO-off window (default: {DEFAULT_DUCKING_WINDOW_S:g})",
    )
    ducking.add_argument(
        "--cycles",
        type=int,
        default=DEFAULT_DUCKING_CYCLES,
        help=f"on/off cycle repeats (default: {DEFAULT_DUCKING_CYCLES})",
    )
    ducking.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help=f"directory for captured WAVs (default: {DEFAULT_EVIDENCE_DIR}); "
        "gitignored -- never commit its contents (CR-1)",
    )
    ducking.add_argument(
        "--no-playback",
        action="store_true",
        help="dry mode -- skip afplay, still run the capture/measure control flow",
    )
    ducking.set_defaults(func=cmd_ducking)

    bleed = sub.add_parser(
        "bleed",
        help="Task 1.3 / K-3: does speaker audio leak into the VPIO-processed mic stream?",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bleed.add_argument(
        "--audio",
        type=Path,
        default=DEFAULT_BLEED_AUDIO,
        help=f"sys audio to play over speakers (default: fixture {DEFAULT_BLEED_AUDIO})",
    )
    bleed.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_BLEED_DURATION_S,
        help=f"capture duration in seconds (default: {DEFAULT_BLEED_DURATION_S:g})",
    )
    bleed.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help=f"directory for the captured VPIO WAV (default: {DEFAULT_EVIDENCE_DIR}); "
        "gitignored -- never commit its contents (CR-1)",
    )
    bleed.add_argument(
        "--chunk-seconds",
        type=float,
        default=DEFAULT_BLEED_CHUNK_S,
        help="line-count chunk width in seconds "
        f"(default: {DEFAULT_BLEED_CHUNK_S:g}, matches scarecrow's BATCH_INTERVAL)",
    )
    bleed.add_argument(
        "--transcribe-file",
        type=Path,
        default=None,
        help="verification-only: transcribe this file directly (no playback, no "
        "capture), print ONLY the non-empty line count",
    )
    bleed.set_defaults(func=cmd_bleed)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    # --help exits inside parse_args(), before any hardware/daemon touch.
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    if getattr(args, "audio", None) is not None:
        args.audio = args.audio.expanduser()
    if getattr(args, "transcribe_file", None) is not None:
        args.transcribe_file = args.transcribe_file.expanduser()
    if getattr(args, "evidence_dir", None) is not None:
        args.evidence_dir = args.evidence_dir.expanduser()

    return args.func(args)
