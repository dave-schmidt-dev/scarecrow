"""Argument parser and process entry dispatch (probe/drift/aec subcommands)."""

from __future__ import annotations

import argparse
import logging

from .aec import run_aec
from .constants import DEFAULT_PHASE_B_DURATION_S, MIC_UID_DEFAULT, PROBE_DURATION_S
from .drift import run_drift
from .probe import run_probe

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Mic + Process-Tap-in-one-aggregate spike (Stage C / Step 2, "
            "Signal-Level AEC plan). Phase A ('probe') is headless and safe "
            "to run now. Phase B ('drift', 'aec') needs far-end audio "
            "playing over the speakers -- owner-gated."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="DEBUG-level logging"
    )
    parser.add_argument(
        "--mic-uid",
        default=MIC_UID_DEFAULT,
        help=f"CoreAudio UID of the mic sub-device / clock master (default: {MIC_UID_DEFAULT!r})",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    probe = sub.add_parser(
        "probe",
        help="Phase A: does the mic+tap aggregate instantiate? (headless, safe to run now)",
    )
    probe.add_argument(
        "--duration",
        type=float,
        default=PROBE_DURATION_S,
        help=f"capture duration in seconds (default: {PROBE_DURATION_S:g})",
    )
    probe.set_defaults(func=run_probe)

    drift = sub.add_parser(
        "drift",
        help=(
            "Phase B: measure residual clock drift while far-end audio plays "
            "over speakers (OWNER-GATED)"
        ),
    )
    drift.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_PHASE_B_DURATION_S,
        help=f"capture duration in seconds (default: {DEFAULT_PHASE_B_DURATION_S:g})",
    )
    drift.set_defaults(func=run_drift)

    aec = sub.add_parser(
        "aec",
        help=(
            "Phase B: AEC3 residual-bleed check on the live-captured aggregate "
            "(OWNER-GATED)"
        ),
    )
    aec.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_PHASE_B_DURATION_S,
        help=f"capture duration in seconds (default: {DEFAULT_PHASE_B_DURATION_S:g})",
    )
    aec.set_defaults(func=run_aec)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    # --help exits inside parse_args(), before any CoreAudio/sounddevice/
    # scarecrow import.
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    return args.func(args)
