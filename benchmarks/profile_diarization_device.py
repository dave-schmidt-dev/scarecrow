#!/usr/bin/env python3
"""Task 10c — profile the pyannote diarization embedder device + RTF-vs-length.

Answers the three open 10c questions (see TASKS.md Task 10) on the M5 Max,
using scarecrow's *own* diarizer internals so the numbers reflect production:

  1. Does diarization RTF degrade super-linearly with mic-audio length?
     -> tile one source clip UP to several lengths, measure wall / audio RTF.
  2. What device does the WeSpeaker embedder ACTUALLY run on under an
     mps-configured pipeline?  -> capture scarecrow.diarizer._probe_embedder_device
     (a DEBUG line this harness turns on and records).
  3. Is any MPS->CPU embedder fallback numerically benign at the library's
     0.55-0.70 match thresholds?  -> diarize the same short clip once with an
     mps-configured pipeline and once cpu-configured, match speakers by best
     cosine, and report the matched cosines (want >= 0.99).

Watch GPU utilisation in a second terminal while the sweep runs:

    sudo ./benchmarks/gpu_monitor.sh 2000        # GPU active % / power
    # or, for the smoking gun, sample the process mid-run:
    #   sample <pid> 2 -f /tmp/diar.sample && grep -c _cpu /tmp/diar.sample

Prerequisites (same as bench_diarization.py):
    uv sync --extra diarization
    export HF_TOKEN=...            # licenses accepted for 3.1 + segmentation-3.0

Usage:
    uv run python benchmarks/profile_diarization_device.py \
        --minutes 5,15,30,45 --num-speakers 3

    # A different / real long-form mic file:
    uv run python benchmarks/profile_diarization_device.py \
        --audio ~/recordings/<session>/audio.flac --minutes 10,30,50
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import soundfile as sf

# scarecrow's real diarization internals — the point of this harness is to
# measure exactly what production runs, not a re-implementation.
from scarecrow import config
from scarecrow.diarizer import _load_pipeline, _run_diarization

DEFAULT_AUDIO = (
    Path(__file__).parent / "diarization_eval" / "signal_call_sys_10m-15m.wav"
)


# ---------------------------------------------------------------------------
# Probe capture — _probe_embedder_device logs at DEBUG on "scarecrow.diarizer"
# ---------------------------------------------------------------------------
class _ProbeCapture(logging.Handler):
    """Records the embedder-device probe line so we can read it back per load."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.last: str | None = None

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if "embedder device probe" in msg.lower():
            self.last = msg

    def pop(self) -> str:
        val = self.last or "(no probe line — old pyannote / probe raised)"
        self.last = None
        return val


def _install_probe_capture() -> _ProbeCapture:
    cap = _ProbeCapture()
    diar_log = logging.getLogger("scarecrow.diarizer")
    diar_log.setLevel(logging.DEBUG)
    diar_log.addHandler(cap)
    return cap


# ---------------------------------------------------------------------------
# Audio tiling — loop a source clip up to an exact target duration
# ---------------------------------------------------------------------------
def tile_audio(src: Path, target_seconds: float, out: Path) -> float:
    """Write *out* as mono WAV of exactly *target_seconds* by tiling *src*.

    Returns the actual duration written (== target_seconds).
    """
    data, sr = sf.read(str(src), dtype="float32", always_2d=True)
    mono = data.mean(axis=1)  # downmix
    target_frames = round(target_seconds * sr)
    if mono.shape[0] == 0:
        raise ValueError(f"empty audio: {src}")
    reps = int(np.ceil(target_frames / mono.shape[0]))
    tiled = np.tile(mono, reps)[:target_frames]
    sf.write(str(out), tiled, sr)
    return target_frames / sr


# ---------------------------------------------------------------------------
# Cosine matching between two embedding sets
# ---------------------------------------------------------------------------
def _best_match_cosines(a: np.ndarray, b: np.ndarray) -> list[float]:
    """Greedy 1:1 best-match cosine for each row of *a* against *b*."""
    an = a / (np.linalg.norm(a, axis=1, keepdims=True) + 1e-9)
    bn = b / (np.linalg.norm(b, axis=1, keepdims=True) + 1e-9)
    sim = an @ bn.T
    used: set[int] = set()
    matched: list[float] = []
    for i in range(sim.shape[0]):
        for j in np.argsort(-sim[i]):
            j = int(j)
            if j not in used:
                used.add(j)
                matched.append(float(sim[i, j]))
                break
    return matched


# ---------------------------------------------------------------------------
def run_rtf_sweep(
    audio: Path,
    minutes: list[float],
    num_speakers: int | None,
    model_id: str,
    cap: _ProbeCapture,
    tmp: Path,
) -> None:
    print("\n=== Q1/Q2: RTF-vs-length sweep (mps-configured pipeline) ===")
    t0 = time.monotonic()
    pipeline, device_used = _load_pipeline(model_id, "mps")
    print(
        f"  pipeline loaded in {time.monotonic() - t0:.1f}s (device_used={device_used})"
    )
    print(f"  embedder probe @ load: {cap.pop()}")
    print()
    print(f"  {'length':>8}  {'audio_s':>8}  {'wall_s':>8}  {'RTF':>7}  {'spk':>4}")
    print(f"  {'-' * 8}  {'-' * 8}  {'-' * 8}  {'-' * 7}  {'-' * 4}")

    base_rtf: float | None = None
    for m in minutes:
        clip = tmp / f"tile_{m:g}min.wav"
        dur = tile_audio(audio, m * 60.0, clip)
        w0 = time.monotonic()
        _segments, labels, _emb = _run_diarization(pipeline, clip, num_speakers)
        wall = time.monotonic() - w0
        rtf = wall / dur if dur else 0.0
        if base_rtf is None:
            base_rtf = rtf
        marker = ""
        if base_rtf and rtf > 2.0 * base_rtf:
            marker = f"  <- {rtf / base_rtf:.1f}x the {minutes[0]:g}-min RTF"
        print(
            f"  {m:>6g}m  {dur:>8.0f}  {wall:>8.1f}  {rtf:>6.3f}x  "
            f"{len(set(labels)):>4}{marker}"
        )
        clip.unlink(missing_ok=True)

    print(
        "\n  Q1 verdict: RTF is super-linear if the longest clip's RTF is well\n"
        "  above the shortest's (the 2026-06-10 evidence was ~15x). Watch\n"
        "  gpu_monitor.sh — GPU ~0% during the embedding stage is the tell.\n"
        "  Q2 verdict: if the probe above says actual=...CPU/CPUExecutionProvider\n"
        "  while device_used=mps, the WeSpeaker embedder is the CPU-bound stage."
    )


def run_cosine_check(
    audio: Path,
    seconds: float,
    num_speakers: int | None,
    model_id: str,
    cap: _ProbeCapture,
    tmp: Path,
) -> None:
    print(f"\n=== Q3: MPS-vs-CPU embedding precision ({seconds:g}s clip) ===")
    clip = tmp / "cosine_clip.wav"
    tile_audio(audio, seconds, clip)

    results: dict[str, np.ndarray | None] = {}
    for dev in ("mps", "cpu"):
        pipeline, device_used = _load_pipeline(model_id, dev)
        print(f"  [{dev}] device_used={device_used}  probe: {cap.pop()}")
        _segments, _labels, emb = _run_diarization(pipeline, clip, num_speakers)
        results[dev] = emb

    clip.unlink(missing_ok=True)
    a, b = results["mps"], results["cpu"]
    if a is None or b is None:
        print("  Embeddings unavailable (legacy pipeline / empty) — cannot compare.")
        return
    matched = _best_match_cosines(a, b)
    if not matched:
        print("  No speaker rows to match.")
        return
    lo, mean = min(matched), sum(matched) / len(matched)
    verdict = "BENIGN (>=0.99)" if lo >= 0.99 else "DIVERGENT (<0.99) — investigate"
    print(f"  matched cosines: {', '.join(f'{c:.4f}' for c in matched)}")
    print(f"  min={lo:.4f}  mean={mean:.4f}  -> {verdict}")
    print(
        "  Q3 verdict: >=0.99 means mic-bootstrap (mps-configured) and sys\n"
        "  (mps-configured) embeddings are interchangeable at the 0.55-0.70\n"
        "  match thresholds — the fallback, if any, is noise-level."
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--audio", type=Path, default=DEFAULT_AUDIO)
    ap.add_argument(
        "--minutes",
        default="5,15,30,45",
        help="comma-separated clip lengths in minutes for the RTF sweep",
    )
    ap.add_argument("--num-speakers", type=int, default=None)
    ap.add_argument("--model", default=config.DIARIZATION_MODEL)
    ap.add_argument(
        "--cosine-seconds",
        type=float,
        default=120.0,
        help="clip length for the MPS-vs-CPU precision check",
    )
    ap.add_argument("--no-cosine", action="store_true")
    args = ap.parse_args()

    # WARNING+ from everything, but DEBUG for the diarizer so the probe emits.
    logging.basicConfig(
        level=logging.WARNING, format="%(name)s %(levelname)s %(message)s"
    )

    if not args.audio.exists():
        print(f"audio not found: {args.audio}", file=sys.stderr)
        return 1
    if not os.environ.get("HF_TOKEN"):
        print("warning: HF_TOKEN not set — pipeline load may fail", file=sys.stderr)

    minutes = [float(x) for x in args.minutes.split(",") if x.strip()]
    cap = _install_probe_capture()

    print(f"source audio : {args.audio}")
    print(f"model        : {args.model}")
    print(f"pid          : {os.getpid()}  (sample <pid> 2 to catch _cpu frames)")

    with tempfile.TemporaryDirectory(prefix="diar10c_") as td:
        tmp = Path(td)
        run_rtf_sweep(args.audio, minutes, args.num_speakers, args.model, cap, tmp)
        if not args.no_cosine:
            run_cosine_check(
                args.audio, args.cosine_seconds, args.num_speakers, args.model, cap, tmp
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
