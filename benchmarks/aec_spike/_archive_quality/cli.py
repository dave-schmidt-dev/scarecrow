"""Argument parser and process entry dispatch (capture/compare/session subcommands)."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from measure import (
    DEFAULT_BLEED_CHUNK_S,
)
from vpio_capture_spike import (
    DEFAULT_EVIDENCE_DIR,
)

from .capture import cmd_capture
from .compare import cmd_compare
from .constants import DEFAULT_CAPTURE_DURATION_S
from .session import cmd_session


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Archive-quality comparison (VPIO AEC spike). Answers ONE "
            "question: does enabling VPIO degrade the near-end mic voice "
            "for transcription and speaker-diarization embeddings, vs an "
            "unprocessed capture? Throwaway spike tool -- see module "
            "docstring for footguns (esp. on/off must be separate runs)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="DEBUG-level logging"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    capture = sub.add_parser(
        "capture",
        help=(
            "Record one clip: plain raw stream (--vpio off) or the "
            "VPIO-processed tap, channel 0 only (--vpio on)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    capture.add_argument(
        "--vpio",
        choices=("on", "off"),
        required=True,
        help=(
            "capture path: plain raw stream (off) or VPIO-processed tap, "
            "channel 0 (on). NEVER run on/off concurrently -- VPIO "
            "processes the shared mic globally; capture each side as a "
            "separate process run."
        ),
    )
    capture.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_CAPTURE_DURATION_S,
        help=f"capture duration in seconds (default: {DEFAULT_CAPTURE_DURATION_S:g})",
    )
    capture.add_argument(
        "--label",
        required=True,
        help=(
            "evidence filename label -- written to evidence/archqual_<label>_<vpio>.wav"
        ),
    )
    capture.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help=f"directory for captured WAVs (default: {DEFAULT_EVIDENCE_DIR}); "
        "gitignored -- never commit its contents (CR-1)",
    )
    capture.set_defaults(func=cmd_capture)

    compare = sub.add_parser(
        "compare",
        help=(
            "Transcribe + embed both captures; print WER-or-counts and "
            "cosine similarity (CR-1: numbers only, never transcript text)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    compare.add_argument(
        "--pristine",
        type=Path,
        required=True,
        help="unprocessed (--vpio off) capture WAV",
    )
    compare.add_argument(
        "--processed",
        type=Path,
        required=True,
        help="VPIO-processed (--vpio on) capture WAV",
    )
    compare.add_argument(
        "--reference-text",
        type=Path,
        default=None,
        help=(
            "ground-truth transcript file; enables per-capture Word Error "
            "Rate instead of word/line counts. Contents are never printed "
            "(CR-1) -- used only for in-memory WER math."
        ),
    )
    compare.add_argument(
        "--chunk-seconds",
        type=float,
        default=DEFAULT_BLEED_CHUNK_S,
        help="STT chunk width in seconds "
        f"(default: {DEFAULT_BLEED_CHUNK_S:g}, matches measure.py's bleed default)",
    )
    compare.set_defaults(func=cmd_compare)

    session = sub.add_parser(
        "session",
        help=(
            "Guided interactive A/B: two ENTER-controlled rounds (VPIO off "
            "then on) reading the same built-in passage, then auto-compare."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    session.add_argument(
        "--label",
        required=True,
        help=(
            "evidence filename label -- written to "
            "evidence/archqual_<label>_{off,on}.wav"
        ),
    )
    session.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help=f"directory for captured WAVs (default: {DEFAULT_EVIDENCE_DIR}); "
        "gitignored -- never commit its contents (CR-1)",
    )
    session.add_argument(
        "--chunk-seconds",
        type=float,
        default=DEFAULT_BLEED_CHUNK_S,
        help="STT chunk width in seconds for the auto-compare step "
        f"(default: {DEFAULT_BLEED_CHUNK_S:g}, matches measure.py's bleed default)",
    )
    session.set_defaults(func=cmd_session)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    # --help exits inside parse_args(), before any hardware/model/daemon touch.
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    if getattr(args, "evidence_dir", None) is not None:
        args.evidence_dir = args.evidence_dir.expanduser()
    if getattr(args, "pristine", None) is not None:
        args.pristine = args.pristine.expanduser()
    if getattr(args, "processed", None) is not None:
        args.processed = args.processed.expanduser()
    if getattr(args, "reference_text", None) is not None:
        args.reference_text = args.reference_text.expanduser()

    return args.func(args)
