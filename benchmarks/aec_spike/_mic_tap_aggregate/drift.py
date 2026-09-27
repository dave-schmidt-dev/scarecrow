"""
Sliding cross-correlation lag series, linear ppm fit, and the `drift` subcommand that
reports mic/tap clock drift.
"""

from __future__ import annotations

import argparse

import numpy as np

from .capture import _capture
from .constants import LOG, TARGET_SAMPLE_RATE
from .handle import MicTapHandle, build_mic_tap_aggregate, destroy_mic_tap_aggregate

# ---------------------------------------------------------------------------
# Phase B: drift (OWNER-GATED -- needs far-end audio playing over speakers)
# ---------------------------------------------------------------------------


def _sliding_lag_series(
    mic: np.ndarray,
    tap_mono: np.ndarray,
    sr: int,
    window_s: float,
    hop_s: float,
    max_lag_s: float,
) -> list[tuple[float, int]]:
    """Sliding-window cross-correlation lag estimate across a single live capture.

    Unlike `aec3_ceiling._xcorr_lag` (which aligns two SEPARATELY loaded,
    independently clocked files), mic and tap here are already the same
    frame-locked array -- this only needs to measure whether a residual lag
    trend still exists, not perform a bulk alignment. FFT-based (scipy),
    same technique as `aec3_ceiling._xcorr_lag`.

    Args:
        mic: near-end channel, float32.
        tap_mono: far-end reference (tap channels mixed to mono), float32.
        sr: sample rate of both arrays.
        window_s: width of each correlation window, in seconds.
        hop_s: hop between successive window starts, in seconds.
        max_lag_s: search radius for the correlation peak, in seconds.

    Returns:
        `[(window_center_time_s, lag_samples), ...]`. Positive lag means the
        mic trails the tap by that many samples within the window.
    """
    from scipy.signal import correlate, correlation_lags

    window_samples = int(window_s * sr)
    hop_samples = max(1, int(hop_s * sr))
    max_lag = int(max_lag_s * sr)
    n = min(len(mic), len(tap_mono))

    out: list[tuple[float, int]] = []
    start = 0
    while start + window_samples <= n:
        a = mic[start : start + window_samples].astype(np.float64)
        b = tap_mono[start : start + window_samples].astype(np.float64)
        a = a - a.mean()
        b = b - b.mean()
        corr = correlate(a, b, mode="full", method="fft")
        lags = correlation_lags(len(a), len(b), mode="full")
        mask = np.abs(lags) <= max_lag
        corr_masked = corr[mask]
        lags_masked = lags[mask]
        best_lag = int(lags_masked[int(np.argmax(corr_masked))])
        center_s = (start + window_samples / 2) / sr
        out.append((center_s, best_lag))
        start += hop_samples
    return out


def _fit_drift_ppm(lag_series: list[tuple[float, int]], sr: int) -> tuple[float, int]:
    """Linear-fit lag(seconds) vs window-center-time(seconds) -> residual drift in ppm.

    Args:
        lag_series: output of `_sliding_lag_series`.
        sr: sample rate the lags are expressed in samples of.

    Returns:
        `(ppm, windows_used)`. `ppm` is 0.0 if fewer than 2 windows are
        available to fit.
    """
    if len(lag_series) < 2:
        return 0.0, len(lag_series)
    times_s = [t for t, _ in lag_series]
    lags_s = [lag / sr for _, lag in lag_series]
    slope, _intercept = np.polyfit(times_s, lags_s, 1)
    return float(slope) * 1e6, len(lag_series)


def run_drift(args: argparse.Namespace) -> int:
    # NOTE: run only with speaker playback (owner-gated) -- this handler
    # expects far-end audio to already be playing over the speakers when
    # invoked. It does not start playback itself; that stays a separate,
    # human-driven step (mirrors measure.py's `ducking`/`bleed` subcommands,
    # which also assume playback is happening alongside the capture).
    """Phase B: measure residual clock drift on the live aggregate.

    Captures `args.duration` seconds of the mic+tap aggregate while far-end
    audio plays over the speakers, extracts mic (ch0) and a mono mix of the
    tap channels (ch1..N), slides a ~1s cross-correlation window across the
    capture, and linear-fits lag-vs-time to a residual ppm. Expectation per
    the plan: |ppm| should be near 0 (certainly << the ~1020ppm measured
    between the two independently-clocked paths in Stage C / Step 1) if the
    aggregate's clock unification actually works.
    """
    LOG.info("=== mic+tap aggregate DRIFT check (Stage C / Step 2, Phase B) ===")
    handle: MicTapHandle | None = None
    try:
        handle = build_mic_tap_aggregate(mic_uid=args.mic_uid)
        LOG.info(
            "capturing %.1fs (far-end audio should already be playing)...",
            args.duration,
        )
        audio, elapsed, _max_channels = _capture(handle, args.duration)
        if audio.shape[0] == 0:
            print("VERDICT: DRIFT CHECK FAIL -- no audio blocks captured")
            return 1

        sr = int(TARGET_SAMPLE_RATE)
        mic = audio[:, 0]
        tap_mono = audio[:, 1:].mean(axis=1) if audio.shape[1] > 1 else audio[:, 0]

        lag_series = _sliding_lag_series(
            mic, tap_mono, sr, window_s=1.0, hop_s=0.5, max_lag_s=0.05
        )
        ppm, windows_used = _fit_drift_ppm(lag_series, sr)

        LOG.info(
            "captured %.1fs (%d frames, %d window(s) correlated)",
            elapsed,
            audio.shape[0],
            windows_used,
        )
        LOG.info("residual drift: %.2f ppm", ppm)
        print(
            f"VERDICT: residual drift = {ppm:.2f} ppm across {windows_used} window(s) "
            "(expect |ppm| << 1020 -- the independently-clocked-paths baseline from "
            "Stage C / Step 1 -- if clock unification worked)"
        )
        return 0
    finally:
        if handle is not None:
            destroy_mic_tap_aggregate(handle)
