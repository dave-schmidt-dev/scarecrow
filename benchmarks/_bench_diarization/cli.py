"""Model aliases, prerequisite checks, and the CLI entrypoint."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from pathlib import Path

from .diarization import load_pipeline, run_diarization
from .input_prep import discover_audio_files, load_transcript, prepare_audio
from .models import AudioFile, DiarResult
from .reports import _fmt_duration, write_session_report, write_summary_report

# Model aliases -> HuggingFace pipeline IDs
MODEL_ALIASES = {
    "3.1": "pyannote/speaker-diarization-3.1",
    "community-1": "pyannote/speaker-diarization-community-1",
}

MIN_AUDIO_SECONDS = 5.0  # skip files shorter than this

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "diarization_eval"


# ---------------------------------------------------------------------------
# Preflight checks
# ---------------------------------------------------------------------------


def preflight_checks() -> str | None:
    """Check prerequisites. Returns HF token or exits with error."""
    # HF token
    hf_token = os.environ.get("HF_TOKEN")
    if not hf_token:
        print("ERROR: HF_TOKEN environment variable not set.")
        print("")
        print("Set your HuggingFace token:")
        print("  export HF_TOKEN=hf_...")
        print("")
        print("You must also accept the model licenses:")
        print("  https://huggingface.co/pyannote/speaker-diarization-3.1")
        print("  https://huggingface.co/pyannote/segmentation-3.0")
        sys.exit(1)

    # ffmpeg
    if not shutil.which("ffmpeg"):
        print("ERROR: ffmpeg not found. Required by pyannote-audio (torchcodec).")
        print("  brew install ffmpeg")
        sys.exit(1)

    # pyannote
    try:
        import pyannote.audio  # noqa: F401
    except ImportError:
        print("ERROR: pyannote-audio not installed.")
        print("  uv sync --extra diarization")
        sys.exit(1)

    return hf_token


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(
        description="Evaluate pyannote speaker diarization on scarecrow recordings",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "sessions",
        nargs="+",
        type=Path,
        help="Session directories to evaluate",
    )
    parser.add_argument(
        "--clip-seconds",
        type=float,
        default=None,
        help="Process only the first N seconds of each file",
    )
    parser.add_argument(
        "--num-speakers",
        type=int,
        default=None,
        help="Expected number of speakers (hint to pyannote)",
    )
    parser.add_argument(
        "--channels",
        choices=["mic", "sys", "both"],
        default="both",
        help="Which audio channels to evaluate (default: both)",
    )
    parser.add_argument(
        "--device",
        choices=["cpu", "mps"],
        default="cpu",
        help="Torch device (default: cpu; mps has known accuracy bugs)",
    )
    parser.add_argument(
        "--model",
        default="3.1",
        choices=list(MODEL_ALIASES.keys()),
        help="Diarization model (default: 3.1)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help=f"Output directory (default: {OUTPUT_DIR})",
    )
    args = parser.parse_args()

    hf_token = preflight_checks()
    model_id = MODEL_ALIASES[args.model]
    output_dir = args.output_dir or OUTPUT_DIR
    output_dir.mkdir(parents=True, exist_ok=True)

    # Discover all audio files
    all_files: list[tuple[Path, list[AudioFile]]] = []
    total_audio_s = 0.0

    for session_dir in args.sessions:
        session_dir = session_dir.expanduser().resolve()
        if not session_dir.is_dir():
            print(f"WARNING: {session_dir} is not a directory, skipping")
            continue
        files = discover_audio_files(session_dir, args.channels)
        # Filter by minimum duration
        files = [f for f in files if f.duration_s >= MIN_AUDIO_SECONDS]
        if not files:
            print(f"WARNING: no audio files found in {session_dir.name}")
            continue
        all_files.append((session_dir, files))
        for f in files:
            dur = min(f.duration_s, args.clip_seconds or f.duration_s)
            total_audio_s += dur

    if not all_files:
        print("ERROR: no valid sessions found")
        sys.exit(1)

    # Estimate runtime
    n_files = sum(len(files) for _, files in all_files)
    rtf_estimate = 2.0 if args.device == "cpu" else 0.5
    est_minutes = total_audio_s * rtf_estimate / 60
    print(f"\n{'=' * 60}")
    print("  Diarization Evaluation")
    print(f"  Model:    {model_id}")
    print(f"  Device:   {args.device}")
    print(f"  Sessions: {len(all_files)}")
    print(f"  Files:    {n_files}")
    print(f"  Audio:    {_fmt_duration(total_audio_s)}")
    print(f"  Est time: ~{_fmt_duration(est_minutes * 60)}")
    if args.clip_seconds:
        print(f"  Clip:     first {args.clip_seconds:.0f}s per file")
    print(f"{'=' * 60}\n")

    # Load pipeline once
    pipeline, load_time = load_pipeline(model_id, args.device, hf_token)

    # Process sessions
    all_results: list[tuple[Path, list[DiarResult]]] = []

    with tempfile.TemporaryDirectory(prefix="scarecrow_diar_") as tmp_dir:
        tmp_path = Path(tmp_dir)

        for session_dir, files in all_files:
            print(f"\n--- {session_dir.name} ---")
            transcript = load_transcript(session_dir)
            session_results: list[DiarResult] = []

            for af in files:
                print(
                    f"  {af.channel} seg{af.segment}: "
                    f"{af.path.name} ({_fmt_duration(af.duration_s)}, "
                    f"{af.sample_rate}Hz, {af.channels}ch)"
                )

                audio_path = prepare_audio(af, args.clip_seconds, tmp_path)
                eff_dur = (
                    min(af.duration_s, args.clip_seconds)
                    if args.clip_seconds
                    else af.duration_s
                )
                result = run_diarization(
                    pipeline, audio_path, af, args.num_speakers, eff_dur
                )
                session_results.append(result)

                # Print summary
                rtf = result.wall_time_s / eff_dur
                print(
                    f"    -> {result.speaker_count} speakers, "
                    f"{result.coverage_pct:.0f}% coverage, "
                    f"RTF {rtf:.2f}x, {result.wall_time_s:.1f}s wall"
                )
                for flag in result.flags:
                    print(f"    ** {flag}")

            # Write per-session report
            report = write_session_report(
                session_dir,
                session_results,
                transcript,
                model_id,
                args.device,
                output_dir,
            )
            print(f"  -> {report}")
            all_results.append((session_dir, session_results))

    # Write aggregate summary
    summary = write_summary_report(all_results, model_id, args.device, output_dir)
    print(f"\nSummary: {summary}")

    # Final stats
    total_wall = sum(r.wall_time_s for _, results in all_results for r in results)
    print(f"\nPipeline load: {load_time:.1f}s")
    print(f"Total diarization: {_fmt_duration(total_wall)}")
    if total_audio_s > 0:
        print(f"Overall RTF: {total_wall / total_audio_s:.2f}x")
    print("Done.")
