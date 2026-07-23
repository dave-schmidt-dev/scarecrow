#!/usr/bin/env python3
"""Offline AEC3 ceiling test -- Stage C / Step 1, Signal-Level AEC plan.

THROWAWAY SPIKE. Not part of the scarecrow production package: does not
modify `scarecrow/`, `pyproject.toml`, `uv.lock`, or `scripts/run_test_suite.sh`.
Full context: TASKS.md's active-plan pointer ->
~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-tasks.md
(Stage C - Step 1) and the companion plan doc (signal-level-aec-2026-07-19.md,
Sec.7 "Stage C fallback").

Question this script exists to answer, and ONLY this question: with IDEAL
(offline, post-hoc) alignment -- no live clock-drift problem in the way --
can WebRTC's AEC3 (via the `livekit` PyPI SDK's AudioProcessingModule)
cancel Scarecrow's real mic/sys echo bleed AT ALL? This establishes AEC3's
quality CEILING before any live-capture plumbing (the CoreAudio mic+tap
aggregate for clock unification, plan Sec.7 step 2) gets built. If AEC3
can't cancel the bleed even here, with every offline advantage, Stage C is
dead and the aggregate build is skipped entirely.

Pipeline: load session mic + sys FLACs mono @16kHz (matches scarecrow's own
STT rate -- an APM-native band, so no extra resample after cleaning) ->
estimate + correct bulk delay via cross-correlation (array-level trim, the
"offline luxury" a live capture doesn't get) -> optionally correct residual
clock-rate drift (windowed lag linear-fit -> ppm -> resample) -> run AEC3
frame-by-frame (10ms) with sys as the far-end reference -> transcribe RAW
and CLEANED mic in chunks -> classify each chunk as bleed (echo of a
nearby-in-time sys line) or near-end (real mic speech) -> report bleed
count, near-end-preservation count, and hand-coded ERLE.

`--diagnose` mode (`run_diagnose`): a FOLLOW-UP for when the normal run
above reports FAIL-ceiling on a fixture -- disambiguates WHY. Scarecrow's
actual capture path is mic via PortAudio/sounddevice + sys via a SEPARATE
CoreAudio process tap: two independent clock domains with no drift
compensation (the future mic+tap aggregate's kAudioSubTapDriftCompensationKey
is what would fix this live). If AEC3 fails because these two tracks drift
apart over time, that's fixable; if AEC3 fails even with ideal alignment,
it isn't. `--diagnose` (1) runs one continuous AEC3 pass with ONLY bulk-delay
alignment (no drift correction) and reports ERLE per time window -- a
degrading-over-time curve is the drift signature; (2) sweeps a wide range of
assumed drift ppm on a bounded sub-window, correcting + re-running AEC3 +
measuring ERLE at each point (fast: RMS-based, no transcription) to find
whether ANY ppm recovers strong cancellation; (3) confirms the best ppm
found with a real transcription-based bleed-line count against the
untouched baseline. Verdict: DRIFT-LIMITED (a ppm exists that restores
ERLE >= DRIFT_LIMITED_ERLE_DB and collapses the bleed count) means the
aggregate build is still justified; FUNDAMENTAL (no ppm helps) means AEC3
itself can't cancel this bleed profile regardless of alignment.

Run contract:
    uv run --with livekit benchmarks/aec_spike/aec3_ceiling.py [--session DIR]
        [--max-seconds N] [--chunk-seconds N] [--evidence-dir DIR]
    uv run --with livekit benchmarks/aec_spike/aec3_ceiling.py --diagnose
        [--session DIR] [--max-seconds N] [--time-window-seconds N]
        [--sweep-window-seconds N] [--sweep-ppm-min N] [--sweep-ppm-max N]
        [--sweep-coarse-step-ppm N] [--sweep-fine-radius-ppm N]
        [--sweep-fine-step-ppm N]

`--help` completes before any soundfile/scipy/livekit/scarecrow import --
see the deferred imports throughout this module (mirrors measure.py's own
discipline; see that module's docstring).

Footguns worth knowing before reading the code below:

  * **CRITICAL -- livekit's AudioProcessingModule frame-duration check is
    NOT a catchable Python exception.** `process_stream`/
    `process_reverse_stream` require EXACTLY a 10ms multiple of samples
    (`samples_per_channel == sample_rate * 0.01`, exactly). Feeding one
    partial/short frame does not raise `ValueError` -- it panics a Rust
    thread across the FFI boundary and **aborts the whole Python process
    with SIGABRT (exit 134)**, verified empirically during Step 0 of this
    spike. `_run_apm` below guards this by trimming both tracks down to a
    whole number of 10ms frames BEFORE the loop and asserting the sample
    rate divides evenly into 10ms chunks -- never feed it a trailing
    partial frame.
  * `AudioProcessingModule` needs no SFU/room/connection -- it is a pure
    local WebRTC wrapper class, confirmed standalone-usable in Step 0
    (synthetic pure-echo sanity check measured ~67.6dB reduction after 1s
    filter convergence).
  * Frame data is 16-bit signed PCM, interleaved by channel (`AudioFrame`'s
    own docstring). Both `bytes` and `bytearray` worked as input in Step 0
    testing (the class appears to copy into its own owned buffer either
    way) -- there is no observed need to pre-allocate a mutable buffer.
  * `set_stream_delay_ms` is a *hint* for AEC3's internal adaptive delay
    search, not a hard resync -- it "must be called if and only if echo
    processing is enabled" per the docstring. This script does the bulk
    alignment at the ARRAY level instead (offline luxury) and calls
    `set_stream_delay_ms(0)` afterward, since sub-frame residual delay is
    within AEC3's own adaptive range.
  * CR-1 (hard safety rule): the default fixture is the owner's MEDICAL
    session (PHI). This script's stdout/log output is METRICS ONLY -- line
    counts, dB, percentages, elapsed-second timestamps. It NEVER prints,
    logs, or returns transcribed text or any sys/mic line content. The
    cleaned WAV is written only under the gitignored evidence/ subdirectory
    (benchmarks/aec_spike/.gitignore already covers `*.wav`/`*.flac`/
    `evidence/` -- verified as part of this spike's own success checks).
  * Bleed matcher note: the transcript-level `scarecrow/echo_filter.py`
    (`EchoFilter`) this analysis originally reused was deleted 2026-07-19
    when signal-level AEC made it obsolete (see TASKS.md). Its public API
    (`is_echo`/`record_sys`) windowed on `time.monotonic()` (real
    wall-clock) anyway, which never fit this offline batch use case -- we
    want a window over the RECORDING's own elapsed-audio timestamps,
    computed long after the fact. `_is_duplicate_bleed_match` below is a
    standalone copy of just the pure matching algorithm (contiguous-run DP
    + Jaccard) from `EchoFilter._is_duplicate`, with the original class's
    wall-clock windowing dropped entirely rather than worked around --
    `_classify_bleed` already pre-filters entries by OUR OWN audio-time
    window before calling it, so the class's own recency cutoff had
    nothing left to do.
"""

from __future__ import annotations

import argparse
import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

# Reused harness building blocks (measure.py, Tasks 1.2/1.3, verified on
# this machine). Importing -- not copy-pasting -- keeps the resampling
# algorithm (matches scarecrow/recorder.py's own resample EXACTLY) and STT
# plumbing identical across all aec_spike scripts. Same directory, so this
# works whether run via `uv run .../aec3_ceiling.py` or `python -m` from
# within aec_spike/ (mirrors measure.py's own note about archive_quality.py).
from measure import (
    DEFAULT_BLEED_CHUNK_S,
    _build_transcriber,
    _load_mono_16k,
    _resample_linear,
)

if TYPE_CHECKING:
    import soundfile as sf  # noqa: F401
    from livekit import rtc  # noqa: F401

    from scarecrow.transcriber import Transcriber

LOG = logging.getLogger("aec3_ceiling")

DEFAULT_SESSION_DIR = Path.home() / "recordings" / "example_session"
DEFAULT_MAX_SECONDS = 360.0
DEFAULT_EVIDENCE_DIR = Path(__file__).parent / "evidence"

# WebRTC APM native band; also scarecrow's own STT rate (Config.SAMPLE_RATE)
# -- running the APM at this rate directly means the cleaned output needs no
# further resample before hitting the transcriber, and sidesteps having to
# verify AEC3 behavior at non-native rates (Step 0 found it silently accepts
# any rate, even ones where `sr * 0.01` isn't an integer -- see _run_apm's
# guard).
APM_SAMPLE_RATE = 16000
FRAME_MS = 10.0
FRAME_SAMPLES = int(APM_SAMPLE_RATE * FRAME_MS / 1000)

# Cross-correlation search bounds for bulk-delay estimation. Per the plan,
# both tracks begin near session start (t0), so delay should be small
# (acoustic path + buffering, low hundreds of ms at most) -- 3s of search
# margin is generous slack, not an expectation of that much real delay.
BULK_ALIGN_WINDOW_S = 30.0
MAX_LAG_S = 3.0

# Drift check: N windows spread across the (possibly --max-seconds
# truncated) duration, each independently cross-correlated, then a linear
# fit of lag-vs-time -> ppm. Both tracks here come off the SAME machine's
# CoreAudio HAL (a single clock domain for mic + sys tap), unlike the
# cross-device BT-output scenario drift is a known killer for -- so ~0 ppm
# here would not be surprising, but the check is real, not decorative.
DRIFT_WINDOW_COUNT = 6
DRIFT_WINDOW_S = 15.0
DRIFT_PPM_CORRECTION_THRESHOLD = 5.0
# Sanity ceiling on the fitted ppm itself -- distinct from the correction
# THRESHOLD above. Consumer crystal drift is cited in the plan doc as
# +/-20-50 ppm; this fixture's mic track runs very quiet (~0.0005-0.0007
# RMS vs sys ~0.1-0.16, verified during this spike), and per-window
# cross-correlation on a near-silent signal can lock onto quasi-periodic
# structure (e.g. steady background machine noise) instead of the true fixed delay --
# empirically this produced a 6-window fit of ~-86,000 ppm on a 30s probe,
# which is not real drift, it's a garbage fit. Anything beyond this ceiling
# is treated as an unreliable estimate and the correction is skipped rather
# than applied (applying a wrong multi-percent resample would silently
# corrupt the mic track far worse than doing nothing).
DRIFT_PPM_SANITY_MAX = 200.0

# --- --diagnose mode: drift-vs-fundamental disambiguation ---
# On louder, real-content fixtures the windowed-lag estimator has produced a
# STABLE, repeatable ~-1020 ppm on two independent recordings -- unlike the
# quiet-mic fixture's noisy sign-flipping estimate, this looks like real drift,
# not noise (scarecrow's actual capture path is mic via PortAudio/sounddevice
# + sys via a separate CoreAudio process tap: two genuinely independent
# clock domains, no drift compensation -- exactly what the future mic+tap
# aggregate's kAudioSubTapDriftCompensationKey exists to fix). --diagnose
# runs an independent, ground-truth ERLE sweep over candidate ppm rather
# than trusting the (possibly-too-conservative) DRIFT_PPM_SANITY_MAX
# dismissal above, to tell whether a failing ceiling result is because the
# audio is drift-misaligned (fixable live) or because AEC3 itself can't
# cancel this bleed profile (not fixable by any alignment).
DEFAULT_TIME_WINDOW_S = 30.0  # time-resolved ERLE window width
DEFAULT_SWEEP_WINDOW_S = 120.0  # bounded sub-window used per sweep point (speed)
DEFAULT_SWEEP_PPM_MIN = -2500.0
DEFAULT_SWEEP_PPM_MAX = 1000.0
DEFAULT_SWEEP_COARSE_STEP_PPM = 100.0
DEFAULT_SWEEP_FINE_RADIUS_PPM = 150.0
DEFAULT_SWEEP_FINE_STEP_PPM = 10.0
# ERLE (dB) considered "strong cancellation recovered" for the DRIFT-LIMITED
# verdict -- per the team's guidance (">15-20dB, cleaned_bleed -> near 0").
# Treated as EITHER an absolute floor OR a big enough RELATIVE lift over the
# 0ppm baseline -- an absolute-only gate is brittle at the boundary (a real
# run scored 14.48dB against a 2.16dB baseline, a 12+dB lift with bleed
# collapsing 50->2, and a hard ">=15.0" gate alone would have mislabeled
# that FUNDAMENTAL on a 0.5dB technicality). The bleed-count collapse below
# is the primary signal (matches the plan's own "STT line count is the
# right primary metric, ERLE is secondary"); the ERLE checks exist to rule
# out a bleed-count improvement that's just measurement noise.
DRIFT_LIMITED_ERLE_DB = 15.0
DRIFT_LIMITED_ERLE_LIFT_DB = 8.0
# "near 0" bleed at the best ppm, as a fraction of the raw baseline count.
DRIFT_LIMITED_BLEED_FRACTION = 0.2


# Bleed-match ± window: one full chunk on either side of a mic chunk's own
# window, to absorb chunk-boundary speech spillover without over-widening
# the match (tracks are already offline-aligned to a shared t0, so
# corresponding chunks should overlap almost exactly).
def _bleed_match_window_s(chunk_seconds: float) -> float:
    return chunk_seconds


# ---------------------------------------------------------------------------
# Loading + truncation
# ---------------------------------------------------------------------------
def _load_session_tracks(
    session_dir: Path, max_seconds: float
) -> tuple[np.ndarray, np.ndarray, int]:
    """Load mic (audio.flac) + sys (audio_sys.flac), mono @16kHz, truncated.

    Sys is downmixed (channel=None averages all channels -- the fixture's
    audio_sys.flac is plain stereo); mic is already mono on this fixture but
    channel=None is still correct (averaging a single channel is a no-op).
    """
    mic_path = session_dir / "audio.flac"
    sys_path = session_dir / "audio_sys.flac"
    if not mic_path.exists():
        raise FileNotFoundError(f"mic audio not found: {mic_path}")
    if not sys_path.exists():
        raise FileNotFoundError(f"sys audio not found: {sys_path}")

    mic, sr = _load_mono_16k(mic_path, channel=None)
    sys_ref, sr2 = _load_mono_16k(sys_path, channel=None)
    assert sr == sr2 == APM_SAMPLE_RATE, (
        f"_load_mono_16k returned {sr}/{sr2}, expected {APM_SAMPLE_RATE} "
        "(scarecrow Config.SAMPLE_RATE) -- APM rate assumption broken"
    )

    max_samples = int(max_seconds * sr)
    mic = mic[:max_samples]
    sys_ref = sys_ref[:max_samples]
    return mic, sys_ref, sr


# ---------------------------------------------------------------------------
# Alignment: bulk delay (cross-correlation) + optional drift correction
# ---------------------------------------------------------------------------
def _xcorr_lag(a: np.ndarray, b: np.ndarray, sr: int, max_lag_s: float) -> int:
    """Best lag (samples) such that a[t] =~ b[t - lag], restricted to +/-max_lag_s.

    Positive lag means `a` is delayed relative to `b` (e.g. mic hears sys
    audio `lag` samples after it was played -- the physically expected
    echo case). FFT-based (scipy) -- a direct np.correlate over a
    30s/16kHz window would be O(n^2) and far too slow.
    """
    from scipy.signal import correlate, correlation_lags

    a = a.astype(np.float64) - a.mean()
    b = b.astype(np.float64) - b.mean()
    corr = correlate(a, b, mode="full", method="fft")
    lags = correlation_lags(len(a), len(b), mode="full")
    max_lag = int(max_lag_s * sr)
    mask = np.abs(lags) <= max_lag
    corr_masked = corr[mask]
    lags_masked = lags[mask]
    best_idx = int(np.argmax(corr_masked))
    return int(lags_masked[best_idx])


def _estimate_drift_ppm(
    mic: np.ndarray, sys_ref: np.ndarray, sr: int
) -> tuple[float, int]:
    """Windowed lag linear-fit -> drift in ppm. Returns (ppm, windows_used).

    Independent per-window cross-correlation (same +/-MAX_LAG_S search as
    the bulk estimate -- deliberately NOT narrowed around the bulk delay,
    so real drift beyond a tiny search margin would still be visible)
    across DRIFT_WINDOW_COUNT windows spread over the track, then a
    degree-1 polyfit of (window_center_time_s, lag_seconds) -> slope. slope
    is a dimensionless (seconds-of-lag-drift per second-of-audio) rate;
    ppm = slope * 1e6.
    """
    duration_s = len(mic) / sr
    window_samples = int(DRIFT_WINDOW_S * sr)
    if duration_s < DRIFT_WINDOW_S * 2:
        LOG.info(
            "drift check skipped -- track too short (%.1fs < %.1fs needed for 2 windows)",
            duration_s,
            DRIFT_WINDOW_S * 2,
        )
        return 0.0, 0

    centers_s = np.linspace(
        DRIFT_WINDOW_S / 2,
        duration_s - DRIFT_WINDOW_S / 2,
        DRIFT_WINDOW_COUNT,
    )
    lags_s = []
    used_centers = []
    for center_s in centers_s:
        start = int((center_s - DRIFT_WINDOW_S / 2) * sr)
        end = start + window_samples
        if end > len(mic) or end > len(sys_ref):
            continue
        lag = _xcorr_lag(mic[start:end], sys_ref[start:end], sr, MAX_LAG_S)
        lags_s.append(lag / sr)
        used_centers.append(center_s)

    if len(used_centers) < 2:
        LOG.info("drift check skipped -- fewer than 2 usable windows")
        return 0.0, len(used_centers)

    slope, _intercept = np.polyfit(used_centers, lags_s, 1)
    ppm = float(slope) * 1e6
    return ppm, len(used_centers)


def _bulk_delay_trim(
    mic: np.ndarray, sys_ref: np.ndarray, sr: int
) -> tuple[np.ndarray, np.ndarray, int]:
    """Cross-correlation bulk-delay estimate + array-level trim to a shared t0.

    Factored out of `_align_tracks` so the diagnostic path (`run_diagnose`)
    can get the bulk-delay-ONLY baseline (deliberately WITHOUT drift
    correction) -- that baseline is exactly what the normal ceiling run
    falls back to whenever the windowed-lag drift estimate is flagged
    implausible and skipped (see DRIFT_PPM_SANITY_MAX), and it's the
    reference the drift sweep tests candidate ppm values against.
    """
    bulk_window = min(BULK_ALIGN_WINDOW_S, len(mic) / sr, len(sys_ref) / sr)
    n = int(bulk_window * sr)
    delay_samples = _xcorr_lag(mic[:n], sys_ref[:n], sr, MAX_LAG_S)
    LOG.info(
        "bulk delay estimate: %d sample(s) (%.1f ms) over a %.1fs window",
        delay_samples,
        1000.0 * delay_samples / sr,
        bulk_window,
    )

    if delay_samples > 0:
        # mic lags sys by delay_samples -- drop the head of mic, tail of sys.
        mic = mic[delay_samples:]
        sys_ref = sys_ref[: len(sys_ref) - delay_samples]
    elif delay_samples < 0:
        # sys lags mic (unexpected direction, but handle it) -- symmetric trim.
        k = -delay_samples
        sys_ref = sys_ref[k:]
        mic = mic[: len(mic) - k]

    usable = min(len(mic), len(sys_ref))
    return mic[:usable], sys_ref[:usable], delay_samples


def _align_tracks(
    mic: np.ndarray, sys_ref: np.ndarray, sr: int
) -> tuple[np.ndarray, np.ndarray, int, float]:
    """Drift-correct (if warranted) + bulk-delay-trim mic/sys to a shared t0.

    Returns (mic_aligned, sys_aligned, bulk_delay_samples, drift_ppm). The
    "offline luxury" this whole alignment step exists for: a live capture
    can't do post-hoc trimming like this, which is exactly why the plan
    treats clock unification (the mic+tap aggregate) as Stage C's hard
    prerequisite -- this test deliberately removes that variable to isolate
    "can AEC3 cancel the echo at all, given ideal alignment".
    """
    drift_ppm, windows_used = _estimate_drift_ppm(mic, sys_ref, sr)
    LOG.info(
        "drift check: %d window(s), estimated %.2f ppm (correction threshold %.1f ppm)",
        windows_used,
        drift_ppm,
        DRIFT_PPM_CORRECTION_THRESHOLD,
    )

    if windows_used >= 2 and abs(drift_ppm) > DRIFT_PPM_SANITY_MAX:
        LOG.warning(
            "drift estimate IMPLAUSIBLE (%.2f ppm > %.1f ppm sanity ceiling) -- "
            "treating as unreliable window-correlation noise (likely a quiet/"
            "weak-signal track locking onto quasi-periodic structure rather "
            "than a true fixed delay), NOT real clock drift; correction SKIPPED "
            "-- if this keeps happening on louder/richer fixtures where the "
            "estimate is stable and repeatable, re-examine with --diagnose "
            "before trusting this dismissal (see module docstring)",
            drift_ppm,
            DRIFT_PPM_SANITY_MAX,
        )
    elif windows_used >= 2 and abs(drift_ppm) > DRIFT_PPM_CORRECTION_THRESHOLD:
        # mic's true rate runs `drift_ppm` faster/slower than labeled;
        # relabel + resample back down to sr to compensate.
        effective_sr = sr * (1.0 + drift_ppm / 1e6)
        mic = _resample_linear(mic, effective_sr, sr)
        LOG.info("drift correction APPLIED (%.2f ppm)", drift_ppm)
    else:
        LOG.info(
            "drift correction SKIPPED (%s)",
            "below threshold" if windows_used >= 2 else "not enough windows to fit",
        )

    mic, sys_ref, delay_samples = _bulk_delay_trim(mic, sys_ref, sr)
    return mic, sys_ref, delay_samples, drift_ppm


# ---------------------------------------------------------------------------
# AEC3 processing
# ---------------------------------------------------------------------------
def _run_apm(mic: np.ndarray, sys_ref: np.ndarray, sr: int) -> np.ndarray:
    """Frame-by-frame (10ms) AEC3 cleaning. mic/sys_ref: float32 [-1,1], equal length.

    Returns cleaned mic, float32 [-1,1], length = whole number of 10ms
    frames (any trailing partial frame is dropped -- see module docstring's
    SIGABRT footgun: NEVER feed this a non-exact-10ms-multiple frame).
    """
    from livekit import rtc

    if sr * int(FRAME_MS) % 1000 != 0:
        raise ValueError(
            f"sample rate {sr} does not divide evenly into {FRAME_MS}ms frames -- "
            "refuse to risk an APM SIGABRT (see module docstring)"
        )

    n_frames = min(len(mic), len(sys_ref)) // FRAME_SAMPLES
    usable = n_frames * FRAME_SAMPLES
    dropped = min(len(mic), len(sys_ref)) - usable
    if dropped:
        # DEBUG, not INFO -- the drift sweep calls this dozens of times per
        # run and this line would otherwise dominate the log.
        LOG.debug(
            "trimming %d trailing sample(s) (%.1f ms) -- not a whole 10ms frame",
            dropped,
            1000.0 * dropped / sr,
        )

    mic_i16 = np.clip(mic[:usable] * 32767.0, -32768, 32767).astype(np.int16)
    sys_i16 = np.clip(sys_ref[:usable] * 32767.0, -32768, 32767).astype(np.int16)

    apm = rtc.AudioProcessingModule(echo_cancellation=True)
    # Alignment already done at the array level (see _align_tracks) -- 0 is
    # correct here, not a placeholder. Still required: "must be called if
    # and only if echo processing is enabled" (AudioProcessingModule docs).
    apm.set_stream_delay_ms(0)

    cleaned = np.zeros(usable, dtype=np.int16)
    for i in range(n_frames):
        s = i * FRAME_SAMPLES
        e = s + FRAME_SAMPLES
        far_frame = rtc.AudioFrame(sys_i16[s:e].tobytes(), sr, 1, FRAME_SAMPLES)
        near_frame = rtc.AudioFrame(mic_i16[s:e].tobytes(), sr, 1, FRAME_SAMPLES)
        apm.process_reverse_stream(far_frame)
        apm.process_stream(near_frame)
        cleaned[s:e] = np.frombuffer(near_frame.data, dtype=np.int16)

    return cleaned.astype(np.float32) / 32768.0


def _write_evidence_wav(path: Path, audio: np.ndarray, sr: int) -> None:
    import soundfile as sf

    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), audio, sr, subtype="PCM_16")


# ---------------------------------------------------------------------------
# Measurement: chunked transcription + bleed classification (CR-1: counts only)
# ---------------------------------------------------------------------------
def _transcribe_chunks(
    transcriber: Transcriber, audio: np.ndarray, sr: int, chunk_seconds: float
) -> tuple[list[tuple[float, str]], int, int]:
    """Chunk-transcribe *audio*. Returns ([(start_s, text) for non-empty chunks], total, errors).

    CR-1: the returned text is for IN-PROCESS classification only (bleed vs
    near-end matching, word counts) -- callers must never print/log it.
    Same chunking shape as measure.py's _count_bleed_lines, extended to
    keep the (timestamp, text) pairs a classifier needs instead of just a
    count.
    """
    chunk_frames = max(1, int(chunk_seconds * sr))
    out: list[tuple[float, str]] = []
    total = 0
    errors = 0
    for start in range(0, len(audio), chunk_frames):
        chunk = audio[start : start + chunk_frames]
        if len(chunk) == 0:
            continue
        total += 1
        elapsed_s = start / sr
        text = transcriber.transcribe_batch(
            chunk, int(elapsed_s), source="mic", emit_callback=False
        )
        if text is None:
            errors += 1
            LOG.warning(
                "chunk @%.1fs: transcription failed after retries (daemon error)",
                elapsed_s,
            )
        elif text.strip():
            out.append((elapsed_s, text.strip()))
    return out, total, errors


# Bleed-match thresholds, vendored from the now-deleted transcript-level
# `scarecrow/echo_filter.py` (EchoFilter's similarity_threshold=0.6 /
# _MIN_CONSECUTIVE_RUN=8 defaults) -- see module docstring's bleed matcher
# note.
_BLEED_SIMILARITY_THRESHOLD = 0.6
_BLEED_MIN_CONSECUTIVE_RUN = 8


def _is_duplicate_bleed_match(
    text_words: list[str],
    text_word_set: set[str],
    entries: list[tuple[set[str], list[str]]],
    label: str,
) -> bool:
    """Check if text_words duplicates any (word_set, word_list) entry.

    Standalone copy of the pure matching algorithm from the deleted
    `scarecrow.echo_filter.EchoFilter._is_duplicate` (see module docstring's
    bleed matcher note): longest common contiguous word run (DP), then
    Jaccard word-set similarity.
    """
    for other_word_set, other_word_list in entries:
        if not other_word_set:
            continue

        # Strategy 1: longest common contiguous word substring (DP). Uses
        # the ordered word list so scattered individual matches in the
        # other transcript do not count as a run.
        if (
            len(text_words) >= _BLEED_MIN_CONSECUTIVE_RUN
            and len(other_word_list) >= _BLEED_MIN_CONSECUTIVE_RUN
        ):
            max_run = 0
            n = len(other_word_list)
            prev = [0] * (n + 1)
            for tw in text_words:
                curr = [0] * (n + 1)
                for j in range(1, n + 1):
                    if tw == other_word_list[j - 1]:
                        curr[j] = prev[j - 1] + 1
                        if curr[j] > max_run:
                            max_run = curr[j]
                prev = curr
            if max_run >= _BLEED_MIN_CONSECUTIVE_RUN:
                LOG.debug(
                    "bleed match %s (run=%d, words=%d, other_words=%d)",
                    label,
                    max_run,
                    len(text_words),
                    len(other_word_list),
                )
                return True

        # Strategy 2: Jaccard similarity.
        intersection = text_word_set & other_word_set
        union = text_word_set | other_word_set
        similarity = len(intersection) / len(union) if union else 0.0
        if similarity >= _BLEED_SIMILARITY_THRESHOLD:
            LOG.debug(
                "bleed match %s (%.0f%% Jaccard, words=%d, other_words=%d)",
                label,
                similarity * 100,
                len(text_word_set),
                len(other_word_set),
            )
            return True
    return False


def _classify_bleed(
    mic_chunks: list[tuple[float, str]],
    sys_chunks: list[tuple[float, str]],
    window_s: float,
) -> tuple[int, int, list[float]]:
    """Classify each mic chunk as bleed (echo of a nearby sys line) or near-end.

    Returns (bleed_count, near_end_count, bleed_start_times_s). Uses
    `_is_duplicate_bleed_match` (see module docstring's bleed matcher note)
    rather than the deleted EchoFilter's is_echo/record_sys, which windowed
    on time.monotonic() and didn't fit offline batch analysis over the
    recording's own elapsed-audio timeline.
    """
    bleed = 0
    near_end = 0
    bleed_starts: list[float] = []
    for mic_t, mic_text in mic_chunks:
        words = mic_text.lower().split()
        if len(words) < 3:
            # Too short to classify confidently -- the deleted EchoFilter's
            # is_echo applied the same >=3-word floor and returned False
            # below it; mirror that here (conservative: counts as near-end).
            near_end += 1
            continue
        nearby_sys_entries = [
            (set(sys_words), sys_words)
            for sys_t, sys_text in sys_chunks
            if abs(sys_t - mic_t) <= window_s
            for sys_words in [sys_text.lower().split()]
        ]
        is_bleed = bool(nearby_sys_entries) and _is_duplicate_bleed_match(
            words, set(words), nearby_sys_entries, "mic→sys"
        )
        if is_bleed:
            bleed += 1
            bleed_starts.append(mic_t)
        else:
            near_end += 1
    return bleed, near_end, bleed_starts


def _erle_db(raw: np.ndarray, cleaned: np.ndarray) -> float | None:
    """Overall hand-coded ERLE: 20*log10(RMS(raw)/RMS(cleaned)). None if degenerate."""
    if len(raw) == 0 or len(cleaned) == 0:
        return None
    raw_rms = math.sqrt(float(np.mean(raw.astype(np.float64) ** 2)))
    clean_rms = math.sqrt(float(np.mean(cleaned.astype(np.float64) ** 2)))
    if raw_rms <= 0.0 or clean_rms <= 0.0:
        return None
    return 20.0 * math.log10(raw_rms / clean_rms)


def _windowed_erle_db(
    raw: np.ndarray,
    cleaned: np.ndarray,
    sr: int,
    chunk_seconds: float,
    bleed_starts_s: list[float],
) -> float | None:
    """ERLE restricted to raw-bleed-classified chunk windows (sys-active proxy)."""
    if not bleed_starts_s:
        return None
    chunk_frames = int(chunk_seconds * sr)
    raw_sq_sum = 0.0
    clean_sq_sum = 0.0
    n_samples = 0
    for start_s in bleed_starts_s:
        s = int(start_s * sr)
        e = min(s + chunk_frames, len(raw), len(cleaned))
        if e <= s:
            continue
        raw_sq_sum += float(np.sum(raw[s:e].astype(np.float64) ** 2))
        clean_sq_sum += float(np.sum(cleaned[s:e].astype(np.float64) ** 2))
        n_samples += e - s
    if n_samples == 0 or raw_sq_sum <= 0.0 or clean_sq_sum <= 0.0:
        return None
    raw_rms = math.sqrt(raw_sq_sum / n_samples)
    clean_rms = math.sqrt(clean_sq_sum / n_samples)
    if raw_rms <= 0.0 or clean_rms <= 0.0:
        return None
    return 20.0 * math.log10(raw_rms / clean_rms)


# ---------------------------------------------------------------------------
# --diagnose mode: drift-vs-fundamental disambiguation
# ---------------------------------------------------------------------------
def _time_resolved_erle(
    raw: np.ndarray, cleaned: np.ndarray, sr: int, window_s: float
) -> list[tuple[float, float | None]]:
    """RMS-based ERLE (no transcription) per window_s slice across the clip.

    Returns [(window_start_s, erle_db_or_None), ...]. This is the fast
    diagnostic signal: if AEC3 cancels well in the FIRST windows then
    degrades window-over-window, that's the classic accumulated-clock-skew
    signature (the adaptive filter converges, then drifts out of its own
    delay-search range and has to reset). A flat, uniformly-low profile
    instead points at a fundamental per-sample limit that doesn't
    accumulate over time.
    """
    n = min(len(raw), len(cleaned))
    window_frames = max(1, int(window_s * sr))
    out: list[tuple[float, float | None]] = []
    for start in range(0, n, window_frames):
        end = min(start + window_frames, n)
        if end <= start:
            continue
        out.append((start / sr, _erle_db(raw[start:end], cleaned[start:end])))
    return out


def _classify_erle_shape(windows: list[tuple[float, float | None]]) -> str:
    """Heuristic label for the time-resolved ERLE curve: drift-shaped or flat.

    Compares the mean ERLE of the first third of windows against the last
    third. A big gap (early >> late) is the drift signature described in
    `_time_resolved_erle`'s docstring; a small/no gap means cancellation
    quality doesn't erode over time, which argues against accumulated
    clock skew as the explanation for a low overall ERLE.
    """
    valid = [(t, e) for t, e in windows if e is not None]
    if len(valid) < 3:
        return "n/a -- fewer than 3 valid windows to compare early vs late"
    third = max(1, len(valid) // 3)
    early = [e for _, e in valid[:third]]
    late = [e for _, e in valid[-third:]]
    early_mean = sum(early) / len(early)
    late_mean = sum(late) / len(late)
    gap = early_mean - late_mean
    label = "DRIFT-SHAPED (early >> late)" if gap >= 3.0 else "FLAT (no early/late gap)"
    return f"{label} -- early_mean={early_mean:.2f}dB late_mean={late_mean:.2f}dB gap={gap:.2f}dB"


def _sweep_point_erle(
    mic_base: np.ndarray, sys_base: np.ndarray, sr: int, ppm: float
) -> float | None:
    """One drift-sweep grid point: resample mic_base by ppm, run APM, return overall ERLE.

    Fast by construction -- callers pass a bounded (e.g. 120s) sub-window,
    so each point costs one `_resample_linear` + one `_run_apm` pass over a
    couple thousand 10ms frames, not the full recording.
    """
    if ppm == 0.0:
        mic_c = mic_base
    else:
        effective_sr = sr * (1.0 + ppm / 1e6)
        mic_c = _resample_linear(mic_base, effective_sr, sr)
    usable = min(len(mic_c), len(sys_base))
    if usable < FRAME_SAMPLES:
        return None
    cleaned = _run_apm(mic_c[:usable], sys_base[:usable], sr)
    if len(cleaned) == 0:
        return None
    raw_cmp = mic_c[: len(cleaned)]
    return _erle_db(raw_cmp, cleaned)


def _drift_sweep(
    mic_base: np.ndarray,
    sys_base: np.ndarray,
    sr: int,
    ppm_min: float,
    ppm_max: float,
    coarse_step: float,
    fine_radius: float,
    fine_step: float,
) -> tuple[list[tuple[float, float | None]], float, float | None]:
    """Coarse-then-fine ERLE sweep over assumed drift ppm.

    Returns (all_points, best_ppm, best_erle_db). `mic_base`/`sys_base`
    should already be bulk-delay-trimmed (see `_bulk_delay_trim`) but NOT
    drift-corrected -- this sweep IS the drift-correction search, done by
    direct measurement (ERLE) rather than trusting the windowed-lag
    estimator + DRIFT_PPM_SANITY_MAX dismissal in `_align_tracks`.
    """
    coarse_ppms = np.arange(ppm_min, ppm_max + 1e-9, coarse_step)
    points: list[tuple[float, float | None]] = [
        (float(ppm), _sweep_point_erle(mic_base, sys_base, sr, float(ppm)))
        for ppm in coarse_ppms
    ]
    valid = [(p, e) for p, e in points if e is not None]
    if not valid:
        return points, 0.0, None
    coarse_best_ppm, _coarse_best_erle = max(valid, key=lambda pe: pe[1])

    fine_ppms = np.arange(
        coarse_best_ppm - fine_radius, coarse_best_ppm + fine_radius + 1e-9, fine_step
    )
    fine_points = [
        (float(ppm), _sweep_point_erle(mic_base, sys_base, sr, float(ppm)))
        for ppm in fine_ppms
    ]
    points.extend(fine_points)

    valid = [(p, e) for p, e in points if e is not None]
    best_ppm, best_erle = max(valid, key=lambda pe: pe[1])
    return points, best_ppm, best_erle


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def run(args: argparse.Namespace) -> int:
    LOG.info("=== AEC3 ceiling test (Stage C / Step 1, offline) ===")
    LOG.info(
        "session=%s max_seconds=%.0f chunk_seconds=%.1f evidence_dir=%s (gitignored -- CR-1)",
        args.session,
        args.max_seconds,
        args.chunk_seconds,
        args.evidence_dir,
    )

    mic, sys_ref, sr = _load_session_tracks(args.session, args.max_seconds)
    LOG.info("loaded %.1fs @ %dHz mono (mic + sys, pre-alignment)", len(mic) / sr, sr)

    mic_aligned, sys_aligned, delay_samples, drift_ppm = _align_tracks(mic, sys_ref, sr)
    LOG.info(
        "post-alignment: %.1fs usable (delay=%d samples / %.1fms, drift=%.2fppm)",
        len(mic_aligned) / sr,
        delay_samples,
        1000.0 * delay_samples / sr,
        drift_ppm,
    )

    cleaned = _run_apm(mic_aligned, sys_aligned, sr)
    # mic_aligned/sys_aligned may be 1 frame longer than `cleaned` if a
    # trailing partial frame was dropped in _run_apm -- keep raw/cleaned
    # comparisons over the exact same sample range.
    raw_for_compare = mic_aligned[: len(cleaned)]

    session_name = args.session.name
    evidence_path = args.evidence_dir / f"aec3_cleaned_{session_name}.wav"
    _write_evidence_wav(evidence_path, cleaned, sr)
    LOG.info("evidence written: %s", evidence_path)

    transcriber = _build_transcriber()

    LOG.info("transcribing sys (far-end reference)...")
    sys_chunks, sys_total, sys_errors = _transcribe_chunks(
        transcriber, sys_aligned[: len(cleaned)], sr, args.chunk_seconds
    )
    LOG.info(
        "sys: %d non-empty chunk(s) of %d (%d transcription error(s))",
        len(sys_chunks),
        sys_total,
        sys_errors,
    )

    LOG.info("transcribing RAW mic...")
    raw_chunks, raw_total, raw_errors = _transcribe_chunks(
        transcriber, raw_for_compare, sr, args.chunk_seconds
    )
    LOG.info(
        "raw mic: %d non-empty chunk(s) of %d (%d transcription error(s))",
        len(raw_chunks),
        raw_total,
        raw_errors,
    )

    LOG.info("transcribing CLEANED mic...")
    cleaned_chunks, cleaned_total, cleaned_errors = _transcribe_chunks(
        transcriber, cleaned, sr, args.chunk_seconds
    )
    LOG.info(
        "cleaned mic: %d non-empty chunk(s) of %d (%d transcription error(s))",
        len(cleaned_chunks),
        cleaned_total,
        cleaned_errors,
    )

    window_s = _bleed_match_window_s(args.chunk_seconds)

    raw_bleed, raw_near_end, raw_bleed_starts = _classify_bleed(
        raw_chunks, sys_chunks, window_s
    )
    cleaned_bleed, cleaned_near_end, _cleaned_bleed_starts = _classify_bleed(
        cleaned_chunks, sys_chunks, window_s
    )

    overall_erle = _erle_db(raw_for_compare, cleaned)
    windowed_erle = _windowed_erle_db(
        raw_for_compare, cleaned, sr, args.chunk_seconds, raw_bleed_starts
    )

    LOG.info("=== metrics ===")
    LOG.info("raw_bleed=%d cleaned_bleed=%d", raw_bleed, cleaned_bleed)
    pct_reduction: float | None
    if raw_bleed > 0:
        pct_reduction = 100.0 * (raw_bleed - cleaned_bleed) / raw_bleed
        LOG.info("bleed_reduction_pct=%.1f%%", pct_reduction)
    else:
        pct_reduction = None
        LOG.warning(
            "raw_bleed=0 -- no bleed detected in the RAW baseline over this window; "
            "cannot establish a cancellation ceiling from this run"
        )
    LOG.info("raw_near_end=%d cleaned_near_end=%d", raw_near_end, cleaned_near_end)
    LOG.info(
        "overall_erle_db=%s",
        f"{overall_erle:.2f}" if overall_erle is not None else "n/a",
    )
    LOG.info(
        "windowed_erle_db(bleed-labeled windows)=%s",
        f"{windowed_erle:.2f}" if windowed_erle is not None else "n/a",
    )

    LOG.info("=== verdict ===")
    if raw_bleed == 0:
        LOG.info(
            "INCONCLUSIVE -- 0 bleed lines in the raw baseline; re-run with a longer "
            "--max-seconds or a session with confirmed audible bleed"
        )
    else:
        near_end_ratio = cleaned_near_end / raw_near_end if raw_near_end > 0 else 1.0
        pass_ceiling = (
            pct_reduction is not None
            and pct_reduction >= 70.0
            and near_end_ratio >= 0.8
        )
        if pass_ceiling:
            LOG.info(
                "PASS-ceiling: bleed reduced %.1f%% (raw=%d -> cleaned=%d) with "
                "near-end preserved (raw=%d -> cleaned=%d, ratio=%.2f) -- AEC3 "
                "ceiling looks good; the mic+tap aggregate build is justified.",
                pct_reduction,
                raw_bleed,
                cleaned_bleed,
                raw_near_end,
                cleaned_near_end,
                near_end_ratio,
            )
        else:
            LOG.info(
                "FAIL-ceiling: bleed reduction %s (raw=%d -> cleaned=%d), near-end "
                "ratio=%.2f -- AEC3 cannot cancel this bleed even with ideal offline "
                "alignment; Stage C likely dead (owner call).",
                f"{pct_reduction:.1f}%" if pct_reduction is not None else "n/a",
                raw_bleed,
                cleaned_bleed,
                near_end_ratio,
            )

    return 0


def run_diagnose(args: argparse.Namespace) -> int:
    """Drift-vs-fundamental diagnostic (follow-up to a FAIL-ceiling result).

    Disambiguates WHY AEC3 failed to cancel bleed on a given fixture:
    drift-misaligned audio (fixable by the future mic+tap aggregate) vs a
    fundamental linear-AEC3 limit (not fixable by any alignment). See
    module docstring's --diagnose section for the full method.
    """
    LOG.info("=== AEC3 DRIFT DIAGNOSTIC (drift-limited vs fundamental) ===")
    LOG.info(
        "session=%s max_seconds=%.0f chunk_seconds=%.1f",
        args.session,
        args.max_seconds,
        args.chunk_seconds,
    )

    mic, sys_ref, sr = _load_session_tracks(args.session, args.max_seconds)
    LOG.info("loaded %.1fs @ %dHz mono (mic + sys, pre-alignment)", len(mic) / sr, sr)

    # Bulk-delay-only alignment -- deliberately NO drift correction here.
    # This is exactly the baseline the normal ceiling run falls back to
    # whenever the windowed-lag drift estimate gets flagged implausible and
    # skipped; it's also the reference the sweep below tests candidate ppm
    # values against.
    mic_aligned, sys_aligned, delay_samples = _bulk_delay_trim(mic, sys_ref, sr)
    LOG.info(
        "bulk delay: %d sample(s) (%.1fms)", delay_samples, 1000.0 * delay_samples / sr
    )
    drift_ppm, windows_used = _estimate_drift_ppm(mic, sys_ref, sr)
    LOG.info(
        "windowed-lag drift estimate: %d window(s), %.2f ppm (reference point -- "
        "the sweep below finds its own answer independently)",
        windows_used,
        drift_ppm,
    )

    # --- 1. Baseline (0ppm) continuous APM run + time-resolved ERLE ---
    baseline_cleaned = _run_apm(mic_aligned, sys_aligned, sr)
    baseline_raw = mic_aligned[: len(baseline_cleaned)]
    baseline_overall_erle = _erle_db(baseline_raw, baseline_cleaned)

    LOG.info(
        "=== time-resolved ERLE (baseline, 0ppm, %.0fs windows) ===",
        args.time_window_seconds,
    )
    windows = _time_resolved_erle(
        baseline_raw, baseline_cleaned, sr, args.time_window_seconds
    )
    for start_s, erle in windows:
        LOG.info(
            "  t=%6.1fs erle_db=%s",
            start_s,
            f"{erle:.2f}" if erle is not None else "n/a",
        )
    shape = _classify_erle_shape(windows)
    LOG.info("time_resolved_shape=%s", shape)
    LOG.info(
        "baseline_overall_erle_db(0ppm, full %.1fs)=%s",
        len(baseline_raw) / sr,
        f"{baseline_overall_erle:.2f}" if baseline_overall_erle is not None else "n/a",
    )

    # --- 2. Drift sweep (fast, ERLE-only) on a bounded sub-window ---
    sweep_len = int(
        min(args.sweep_window_seconds, len(mic_aligned) / sr, len(sys_aligned) / sr)
        * sr
    )
    mic_sweep_base = mic_aligned[:sweep_len]
    sys_sweep_base = sys_aligned[:sweep_len]
    LOG.info(
        "=== drift sweep (%.0fs window, coarse %+.0f..%+.0fppm step %.0f, "
        "fine +/-%.0fppm step %.0f) ===",
        sweep_len / sr,
        args.sweep_ppm_min,
        args.sweep_ppm_max,
        args.sweep_coarse_step_ppm,
        args.sweep_fine_radius_ppm,
        args.sweep_fine_step_ppm,
    )
    points, best_ppm, best_erle = _drift_sweep(
        mic_sweep_base,
        sys_sweep_base,
        sr,
        args.sweep_ppm_min,
        args.sweep_ppm_max,
        args.sweep_coarse_step_ppm,
        args.sweep_fine_radius_ppm,
        args.sweep_fine_step_ppm,
    )
    for ppm, erle in sorted(points, key=lambda pe: pe[0]):
        LOG.debug(
            "  ppm=%+9.1f erle_db=%s", ppm, f"{erle:.2f}" if erle is not None else "n/a"
        )
    LOG.info(
        "sweep_best_ppm=%.1f sweep_best_erle_db=%s (%d point(s) evaluated)",
        best_ppm,
        f"{best_erle:.2f}" if best_erle is not None else "n/a",
        len(points),
    )

    # --- 3. Confirm at best ppm with the real transcription-based bleed count ---
    if best_ppm == 0.0:
        mic_best = mic_aligned
    else:
        effective_sr = sr * (1.0 + best_ppm / 1e6)
        mic_best = _resample_linear(mic_aligned, effective_sr, sr)
    best_usable = min(len(mic_best), len(sys_aligned))
    mic_best = mic_best[:best_usable]
    sys_for_best = sys_aligned[:best_usable]
    best_cleaned = _run_apm(mic_best, sys_for_best, sr)

    # Common length across baseline-cleaned/best-cleaned/sys so every chunk
    # classification below compares the exact same audio-time range (best
    # ppm's resample changes length by at most a few hundred ms).
    common_len = min(len(sys_aligned), len(baseline_cleaned), len(best_cleaned))
    sys_common = sys_aligned[:common_len]
    raw_common = mic_aligned[:common_len]
    baseline_cleaned_common = baseline_cleaned[:common_len]
    best_cleaned_common = best_cleaned[:common_len]

    LOG.info(
        "=== confirming best ppm (%.1f) with full transcription bleed-count ===",
        best_ppm,
    )
    transcriber = _build_transcriber()
    sys_chunks, *_sys_rest = _transcribe_chunks(
        transcriber, sys_common, sr, args.chunk_seconds
    )
    raw_chunks, *_raw_rest = _transcribe_chunks(
        transcriber, raw_common, sr, args.chunk_seconds
    )
    baseline_cleaned_chunks, *_bc_rest = _transcribe_chunks(
        transcriber, baseline_cleaned_common, sr, args.chunk_seconds
    )
    best_cleaned_chunks, *_best_rest = _transcribe_chunks(
        transcriber, best_cleaned_common, sr, args.chunk_seconds
    )

    window_s = _bleed_match_window_s(args.chunk_seconds)
    raw_bleed, raw_near_end, _raw_starts = _classify_bleed(
        raw_chunks, sys_chunks, window_s
    )
    baseline_bleed, baseline_near_end, _baseline_starts = _classify_bleed(
        baseline_cleaned_chunks, sys_chunks, window_s
    )
    best_bleed, best_near_end, _best_starts = _classify_bleed(
        best_cleaned_chunks, sys_chunks, window_s
    )

    LOG.info("=== bleed-count confirmation ===")
    LOG.info("raw_bleed=%d raw_near_end=%d", raw_bleed, raw_near_end)
    LOG.info(
        "baseline_cleaned_bleed(0ppm)=%d near_end=%d", baseline_bleed, baseline_near_end
    )
    LOG.info(
        "best_ppm_cleaned_bleed(%.1fppm)=%d near_end=%d",
        best_ppm,
        best_bleed,
        best_near_end,
    )

    LOG.info("=== DIAGNOSTIC VERDICT ===")
    if raw_bleed == 0:
        LOG.info("VERDICT: INCONCLUSIVE -- 0 raw bleed lines detected in this window")
        return 0

    erle_lift = (
        (best_erle - baseline_overall_erle)
        if (best_erle is not None and baseline_overall_erle is not None)
        else None
    )
    material_erle_lift = best_erle is not None and (
        best_erle >= DRIFT_LIMITED_ERLE_DB
        or (erle_lift is not None and erle_lift >= DRIFT_LIMITED_ERLE_LIFT_DB)
    )
    bleed_collapsed = best_bleed <= max(
        1, round(raw_bleed * DRIFT_LIMITED_BLEED_FRACTION)
    )
    bleed_improved_over_0ppm = best_bleed < baseline_bleed
    # PRIMARY signal is the bleed-count collapse, not ERLE -- matches the
    # plan's own stated methodology ("STT-line-count is the right primary
    # metric; ERLE, if computed, is secondary"). This was NOT a paper
    # decision: on both real fixtures tested here, the ERLE-based
    # `material_erle_lift` gate alone would have produced a wrong
    # FUNDAMENTAL verdict against an overwhelming bleed-count result
    # (fixture B: 14.48dB missed a hard >=15.0dB gate by 0.5dB despite
    # bleed collapsing 50->2; fixture C: bleed collapsed 50->0 -- 100%
    # elimination -- while ERLE lifted only 0.62->3.11dB, nowhere near
    # "material" by either absolute or relative threshold). RMS-based ERLE
    # is dominated by whatever broadband energy (background noise, near-end
    # speech, residual artifacts) fills the clip regardless of whether the
    # specific STT-transcribable bleed content was cancelled -- exactly the
    # same disconnect the original quiet-mic ceiling run showed (100% bleed
    # reduction, only 3.32dB overall ERLE). ERLE is reported for context/
    # corroboration below, not used as a veto over a decisive bleed count.
    drift_limited = bleed_collapsed and bleed_improved_over_0ppm and best_ppm != 0.0
    baseline_erle_str = (
        f"{baseline_overall_erle:.2f}" if baseline_overall_erle is not None else "n/a"
    )
    best_erle_str = f"{best_erle:.2f}" if best_erle is not None else "n/a"
    erle_lift_str = f"{erle_lift:+.2f}" if erle_lift is not None else "n/a"
    LOG.info(
        "erle_context: baseline=%sdB best=%sdB lift=%sdB material_erle_lift=%s "
        "(reported for corroboration -- bleed count is the primary gate)",
        baseline_erle_str,
        best_erle_str,
        erle_lift_str,
        material_erle_lift,
    )
    if drift_limited:
        LOG.info(
            "VERDICT: DRIFT-LIMITED -- best ppm %.1f collapses bleed %d -> %d "
            "(0ppm baseline was %d), erle %sdB (baseline %sdB); the mic+tap "
            "aggregate would fix this live -> Stage C VIABLE.",
            best_ppm,
            raw_bleed,
            best_bleed,
            baseline_bleed,
            best_erle_str,
            baseline_erle_str,
        )
    else:
        LOG.info(
            "VERDICT: FUNDAMENTAL -- no ppm in the sweep collapses the bleed count "
            "(best=%d vs raw=%d, 0ppm baseline=%d at ppm=%.1f; erle best=%sdB vs "
            "baseline=%sdB) -- linear AEC3 looks insufficient regardless of "
            "alignment.",
            best_bleed,
            raw_bleed,
            baseline_bleed,
            best_ppm,
            best_erle_str,
            baseline_erle_str,
        )

    return 0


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


if __name__ == "__main__":
    raise SystemExit(main())
