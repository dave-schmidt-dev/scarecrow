#!/usr/bin/env python3
"""Replay recorded audio through Scarecrow's pipeline for automated testing.

Feeds a WAV file chunk-by-chunk through the real AudioRecorder or
SystemAudioCapture callback, exercises VAD silence detection, and
optionally transcribes via Parakeet. Results are printed or compared
against a saved baseline.

Usage:
    # VAD-only (no transcription, fast):
    python scripts/replay_test.py recordings/standup.wav --vad-only

    # Full transcription (requires Parakeet model):
    python scripts/replay_test.py recordings/standup.wav

    # Record a baseline from a known-good run:
    python scripts/replay_test.py recordings/standup.wav --save-baseline

    # Compare against saved baseline:
    python scripts/replay_test.py recordings/standup.wav --check-baseline

    # Replay as system audio (stereo, sys thresholds):
    python scripts/replay_test.py recordings/meeting.wav --source sys
"""

from __future__ import annotations

import argparse
import json  # noqa: F401
import sys
import time  # noqa: F401
from pathlib import Path
from typing import TypedDict  # noqa: F401
from unittest.mock import MagicMock  # noqa: F401

# ---------------------------------------------------------------------------
# Ensure the project root is on sys.path so `scarecrow` is importable whether
# the script is run as `python scripts/replay_test.py` or from any CWD.
# ---------------------------------------------------------------------------

_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _SCRIPT_DIR.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# isort: off
from _replay_test.audio_mocks import _real_soundfile as _real_soundfile  # noqa: E402
from _replay_test.audio_mocks import _mock_sd as _mock_sd  # noqa: E402
from _replay_test.audio_mocks import _mock_sf as _mock_sf  # noqa: E402
from _replay_test.segment_types import CHUNK_SIZE as CHUNK_SIZE  # noqa: E402
from _replay_test.segment_types import SegmentResult as SegmentResult  # noqa: E402
from _replay_test.segment_types import BaselineFile as BaselineFile  # noqa: E402
from _replay_test.segment_types import format_duration as format_duration  # noqa: E402
from _replay_test.segment_types import format_offset as format_offset  # noqa: E402
from _replay_test.recorder_factories import _make_mic_recorder as _make_mic_recorder  # noqa: E402
from _replay_test.recorder_factories import _make_sys_capture as _make_sys_capture  # noqa: E402
from _replay_test.replay_engine import _transcriber_available as _transcriber_available  # noqa: E402
from _replay_test.replay_engine import Transcriber as Transcriber  # noqa: E402
from _replay_test.replay_engine import load_wav as load_wav  # noqa: E402
from _replay_test.replay_engine import _build_segment as _build_segment  # noqa: E402
from _replay_test.replay_engine import replay as replay  # noqa: E402
from _replay_test.replay_engine import (  # noqa: E402
    REFERENCE_WINDOW_SECONDS as REFERENCE_WINDOW_SECONDS,
)
from _replay_test.replay_engine import _reference_path as _reference_path  # noqa: E402
from _replay_test.replay_engine import generate_reference as generate_reference  # noqa: E402
from _replay_test.reference_compare import _compute_wer as _compute_wer  # noqa: E402
from _replay_test.reference_compare import compare_to_reference as compare_to_reference  # noqa: E402
from _replay_test.baseline import baseline_path as baseline_path  # noqa: E402
from _replay_test.baseline import save_baseline as save_baseline  # noqa: E402
from _replay_test.baseline import _jaccard as _jaccard  # noqa: E402
from _replay_test.baseline import check_baseline as check_baseline  # noqa: E402
import numpy as np  # noqa: E402, F401
from scarecrow.config import Config  # noqa: E402
from scarecrow.recorder import AudioRecorder  # noqa: E402, F401
from scarecrow.sys_audio import SystemAudioCapture  # noqa: E402, F401
# isort: on

__all__ = [
    "CHUNK_SIZE",
    "REFERENCE_WINDOW_SECONDS",
    "BaselineFile",
    "SegmentResult",
    "Transcriber",
    "_build_segment",
    "_compute_wer",
    "_jaccard",
    "_make_mic_recorder",
    "_make_sys_capture",
    "_mock_sd",
    "_mock_sf",
    "_real_soundfile",
    "_reference_path",
    "_transcriber_available",
    "baseline_path",
    "build_parser",
    "check_baseline",
    "compare_to_reference",
    "format_duration",
    "format_offset",
    "generate_reference",
    "load_wav",
    "main",
    "replay",
    "save_baseline",
]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Replay a WAV file through Scarecrow's audio pipeline.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("wav_file", type=Path, help="Path to input WAV file")
    p.add_argument(
        "--source",
        choices=["mic", "sys"],
        default="mic",
        help="Pipeline source: 'mic' (default) or 'sys' (system audio thresholds)",
    )
    p.add_argument(
        "--vad-only",
        action="store_true",
        help="Skip transcription — show VAD drain points only (fast)",
    )
    p.add_argument(
        "--save-baseline",
        action="store_true",
        help="Save results to {wav_file}.baseline for future comparison",
    )
    p.add_argument(
        "--check-baseline",
        action="store_true",
        help="Compare output against previously saved baseline",
    )
    p.add_argument(
        "--save-reference",
        action="store_true",
        help="Transcribe full audio in fixed 2-min windows (no VAD) as ground truth",
    )
    p.add_argument(
        "--compare-reference",
        action="store_true",
        help="Compare VAD replay output against saved reference transcript",
    )
    p.add_argument(
        "--silence-threshold",
        type=float,
        default=None,
        metavar="FLOAT",
        help="Override VAD silence threshold (default: from config)",
    )
    p.add_argument(
        "--min-silence-ms",
        type=int,
        default=None,
        metavar="MS",
        help="Override VAD minimum silence duration in ms (default: from config)",
    )
    p.add_argument(
        "--min-buffer",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Override minimum buffer before VAD drain (default: 5.0s sys, 0.5s mic)",
    )
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    wav_path: Path = args.wav_file.expanduser().resolve()
    if not wav_path.exists():
        print(f"Error: WAV file not found: {wav_path}", file=sys.stderr)
        return 1

    # Build config, applying any overrides
    cfg = Config()
    if args.silence_threshold is not None:
        if args.source == "sys":
            cfg.SYS_VAD_SILENCE_THRESHOLD = args.silence_threshold
        else:
            cfg.VAD_SILENCE_THRESHOLD = args.silence_threshold
    if args.min_silence_ms is not None:
        if args.source == "sys":
            cfg.SYS_VAD_MIN_SILENCE_MS = args.min_silence_ms
        else:
            cfg.VAD_MIN_SILENCE_MS = args.min_silence_ms

    # --save-reference is standalone — transcribe without VAD.
    if args.save_reference:
        generate_reference(wav_path)
        return 0

    # --check-baseline implies we need transcription (to compare text)
    # unless user also passed --vad-only (VAD-only baseline comparison
    # ignores text similarity and only checks segment count).
    vad_only = args.vad_only
    if args.compare_reference and vad_only:
        print("Note: --compare-reference needs transcription, ignoring --vad-only.")
        vad_only = False

    segments = replay(
        wav_path=wav_path,
        source=args.source,
        cfg=cfg,
        vad_only=vad_only,
        min_buffer_override=args.min_buffer,
    )

    if args.compare_reference:
        passed = compare_to_reference(wav_path, segments)
        if not passed:
            return 1

    if args.save_baseline:
        save_baseline(wav_path, args.source, cfg, segments)

    if args.check_baseline:
        passed = check_baseline(wav_path, segments)
        return 0 if passed else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
