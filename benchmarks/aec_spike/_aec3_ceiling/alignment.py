"""
Session track loading and offline mic/sys alignment: bulk-delay trim by cross-
correlation plus a windowed-lag drift estimate.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from measure import (
    _load_mono_16k,
    _resample_linear,
)

from .constants import (
    APM_SAMPLE_RATE,
    BULK_ALIGN_WINDOW_S,
    DRIFT_PPM_CORRECTION_THRESHOLD,
    DRIFT_PPM_SANITY_MAX,
    DRIFT_WINDOW_COUNT,
    DRIFT_WINDOW_S,
    LOG,
    MAX_LAG_S,
)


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
