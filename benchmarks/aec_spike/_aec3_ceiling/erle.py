"""
ERLE (echo return loss enhancement) measurement: windowed/time-resolved ERLE, drift-
shape classification, and the coarse-then-fine drift-ppm sweep used by --diagnose.
"""

from __future__ import annotations

import math

import numpy as np
from measure import (
    _resample_linear,
)

from .apm import _run_apm
from .constants import FRAME_SAMPLES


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
