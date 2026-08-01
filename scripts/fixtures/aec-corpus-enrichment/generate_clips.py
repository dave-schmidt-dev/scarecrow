#!/usr/bin/env python3
"""Generate the B2-resolved synthetic enrichment corpus (Task A1.5).

**PROVISIONAL synthetic fallback** for the corpus-enrichment work the plan
doc tracks as B2/A0.4 (see `README.md` in this directory for the full
provenance/status note) -- owner-RESOLVED to "synthetic fallback for now,
revisit before certification" rather than blocking A1.5 on hardware
re-capture. This script is the reproducible, idempotent generator for that
fallback: re-running it regenerates byte-identical output from the pinned
`scripts/fixtures/aec-corpus/` source clips (no randomness, no external
input), so the enrichment corpus never has to be hand-edited or
regenerated inconsistently.

Deliberately does NOT touch or duplicate the pinned `scripts/fixtures/
aec-corpus/` directory -- reads from it, writes only into this sibling
directory.

Four clips, two per label, each documented below with the exact transform
and the reasoning for why it produces a genuinely different per-buffer
energy pattern than its source (not a bit-identical or trivial copy):

1. `enrichment-bleed-shifted.wav` (EXPECTED_SILENCE)
   Source: `aec-corpus-20260731T164411.wav` (continuous-floor-bleed clip),
   full 61.35s duration, gain x1.2. A0.5a measured this clip's raw
   chunk-level mean energy at 0.001431; x1.2 gain scales RMS linearly
   (RMS(k*x) = k*RMS(x)) to a projected per-buffer mean around 0.0015-0.0018
   (empirically confirmed below), closer to -- but still under -- the A1.4
   candidate `VAD_MIC_ABS_ENERGY_FLOOR=0.002`. This is the HARD case for the
   abs-floor lever: does the candidate value still suppress continuous
   bleed when the bleed sits nearer the floor than what it was tuned on.

   GAIN WAS DELIBERATELY CAPPED AT 1.2, NOT PUSHED HIGHER -- empirically
   probed first (not guessed): `ChunkBuffer.drain_to_silence`'s own
   chunk-level silence scan uses `VAD_SILENCE_THRESHOLD` (0.003, NOT the
   0.002 abs-floor candidate) as its per-CHUNK silence cutoff, independent
   of whatever buffer-level abs-floor gate this fixture exists to
   stress-test. At gain>=1.4 the scan starts finding SIGNIFICANTLY fewer
   sub-threshold chunk runs, so `drain_to_silence` stops finding silence
   boundaries and instead hard-drains at `VAD_MAX_BUFFER_SECONDS` (30s) --
   collapsing ~42 short near-silence buffers into 2-5 giant ones. That is
   EXACTLY the "a single 60s decode washes hallucinations out" artifact
   this module's own top-of-file docstring warns about for mode (a)'s
   whole-clip-decode precursor bug -- a gain that breaks buffer
   segmentation doesn't test "louder bleed against the abs floor", it tests
   an unrelated failure mode (giant-buffer STT averaging) and would produce
   a misleadingly clean 0-hallucination result for the wrong reason. Probed
   empirically at gain in {1.1, 1.2, 1.3, 1.4, 1.5}: buffer count
   degrades from 38 (g=1.1) -> 33 (g=1.2) -> 23 (g=1.3) -> 10 (g=1.4) -> 5
   (g=1.5), with g>=1.4 producing multi-second/giant buffers unlike the
   source clip's own ~1.35s cadence. g=1.2 was the largest gain still
   producing buffer durations/counts recognizably in the source clip's own
   near-silence regime (mostly 1.35-2.1s, not tens of seconds).

2. `enrichment-bleed-quiet-segment.wav` (EXPECTED_SILENCE)
   Source: `aec-corpus-20260731T164023.wav` (intermittent-floor-bleed
   clip), seconds [10, 40) only (a different 30s sub-segment than the
   full-clip boundaries the pinned fixture uses), gain x0.6. Combines a
   segment trim (different drain-boundary alignment -- the VAD silence
   scanner sees different chunk sequences at different start offsets) with
   a gain shift, per the task brief's "resampled/trimmed segments"
   guidance. Tests whether `VAD_LOW_FLOOR_STREAK=4` still collapses
   intermittent bleed at a materially different energy level and a
   different specific chunk sequence than the clip A1.4 tuned on.

3. `enrichment-speech-quiet.wav` (EXPECTED_SPEECH)
   Source: `aec-corpus-20260731T164309.wav` (the pinned speech clip), full
   54.01s duration, gain x0.15 -- a whisper-quiet simulation. A0.5a's own
   caveats section flagged this exact gap: "this fixture's speech clip is
   not exclusively quiet ... this diagnostic has not yet tested a
   genuinely whisper-quiet real-speech window against the bleed floor."
   A0.5a measured this clip's buffer-mean energy at ~0.020693; x0.15 gain
   projects a buffer-mean around 0.0031 -- just above the A1.4 candidate
   floor (0.002), i.e. deliberately placed in the risk zone where a
   too-aggressive abs floor would start eating real (quiet) speech. This
   is the single most direct test of the overfit-guard's recall
   criterion.

4. `enrichment-speech-segment.wav` (EXPECTED_SPEECH)
   Source: `aec-corpus-20260731T164309.wav`, seconds [28, 53) only (the
   back half of the clip), NO gain change -- included specifically to
   avoid the enrichment corpus being 100% synthetic-gain-derived. This is
   real recorded speech at its original recorded amplitude, just a
   different specific span (different words, different pause structure,
   different VAD drain-boundary placement) than the full pinned clip.

5. `enrichment-speech-quieter.wav` (EXPECTED_SPEECH)
   Source: `aec-corpus-20260731T164309.wav`, full 54.01s duration, gain
   x0.10 (quieter than clip 3's x0.15). Added after an advisor review of
   this task's methodology flagged that x0.15 alone was hand-picked to sit
   comfortably above the 0.002 candidate floor (measured buffer-mean
   ~0.0031, a ~55% margin) and so demonstrates the floor works when clearly
   correct, not where the margin is actually thin. x0.10 projects a
   buffer-mean around 0.0021 -- roughly 5% above the floor, deliberately at
   the edge of the decision boundary rather than safely clear of it. This
   clip exists specifically to report a RECALL MARGIN (retained down to
   roughly buffer-mean X) instead of a single comfortable pass/fail point --
   see `scripts/fixtures/aec-corpus/A1.5-overfit-guard-report.md` §3.

Usage:
    .venv/bin/python scripts/fixtures/aec-corpus-enrichment/generate_clips.py
"""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

_THIS_DIR = Path(__file__).resolve().parent
SRC_DIR = _THIS_DIR.parent / "aec-corpus"
OUT_DIR = _THIS_DIR

_EXPECTED_SAMPLE_RATE = 16000


def _read_wav_int16(path: Path) -> tuple[np.ndarray, int]:
    """Read a mono 16-bit PCM WAV as a float64 sample array (int16 scale)."""
    with wave.open(str(path), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            raise ValueError(
                f"{path}: expected mono 16-bit PCM, got "
                f"channels={wf.getnchannels()} sampwidth={wf.getsampwidth()}"
            )
        sample_rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    samples = np.frombuffer(raw, "<i2").astype(np.float64)
    return samples, sample_rate


def _write_wav_int16(path: Path, samples: np.ndarray, sample_rate: int) -> None:
    """Write a float64 sample array (int16 scale) as a mono 16-bit PCM WAV.

    Clips to the valid int16 range before casting -- a documented, visible
    clamp rather than silent integer wraparound, in case a transform's
    gain factor is ever changed to something that would overflow.
    """
    clipped = np.clip(samples, -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(clipped.tobytes())


def _gain(samples: np.ndarray, factor: float) -> np.ndarray:
    return samples * factor


def _trim_seconds(
    samples: np.ndarray, sample_rate: int, start_s: float, end_s: float
) -> np.ndarray:
    return samples[int(start_s * sample_rate) : int(end_s * sample_rate)]


def main() -> None:
    bleed_continuous, sr1 = _read_wav_int16(SRC_DIR / "aec-corpus-20260731T164411.wav")
    bleed_intermittent, sr2 = _read_wav_int16(
        SRC_DIR / "aec-corpus-20260731T164023.wav"
    )
    speech, sr3 = _read_wav_int16(SRC_DIR / "aec-corpus-20260731T164309.wav")
    assert sr1 == sr2 == sr3 == _EXPECTED_SAMPLE_RATE, (
        f"source clips must all be {_EXPECTED_SAMPLE_RATE}Hz, got {sr1}/{sr2}/{sr3}"
    )
    sr = _EXPECTED_SAMPLE_RATE

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # 1. bleed-shifted: continuous-bleed clip, full duration, gain x1.2
    # (capped at 1.2, not higher -- see module docstring's silence-scan/
    # hard-drain confound note; empirically the largest gain that still
    # preserves near-silence buffer segmentation on this clip).
    out1 = _gain(bleed_continuous, 1.2)
    _write_wav_int16(OUT_DIR / "enrichment-bleed-shifted.wav", out1, sr)

    # 2. bleed-quiet-segment: intermittent-bleed clip, seconds [10,40), gain x0.6
    seg2 = _trim_seconds(bleed_intermittent, sr, 10.0, 40.0)
    out2 = _gain(seg2, 0.6)
    _write_wav_int16(OUT_DIR / "enrichment-bleed-quiet-segment.wav", out2, sr)

    # 3. speech-quiet: full speech clip, gain x0.15 (whisper simulation)
    out3 = _gain(speech, 0.15)
    _write_wav_int16(OUT_DIR / "enrichment-speech-quiet.wav", out3, sr)

    # 4. speech-segment: speech clip, seconds [28,53), no gain change
    out4 = _trim_seconds(speech, sr, 28.0, 53.0)
    _write_wav_int16(OUT_DIR / "enrichment-speech-segment.wav", out4, sr)

    # 5. speech-quieter: full speech clip, gain x0.10 -- margin probe, sits
    # ~5% above the 0.002 candidate floor rather than the ~55%-margin x0.15
    # of clip 3 (see module docstring item 5 for the advisor-review rationale).
    out5 = _gain(speech, 0.10)
    _write_wav_int16(OUT_DIR / "enrichment-speech-quieter.wav", out5, sr)

    for name, samples in [
        ("enrichment-bleed-shifted.wav", out1),
        ("enrichment-bleed-quiet-segment.wav", out2),
        ("enrichment-speech-quiet.wav", out3),
        ("enrichment-speech-segment.wav", out4),
        ("enrichment-speech-quieter.wav", out5),
    ]:
        dur = len(samples) / sr
        rms = float(np.sqrt(np.mean((samples / 32768.0) ** 2)))
        peak = float(np.abs(samples).max() / 32768.0)
        print(
            f"{name}: duration={dur:.2f}s whole-clip-rms={rms:.6f} peak_frac={peak:.4f}"
        )


if __name__ == "__main__":
    main()
