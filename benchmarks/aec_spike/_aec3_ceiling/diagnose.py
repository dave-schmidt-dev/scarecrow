"""
The `--diagnose` orchestration (`run_diagnose`): drift-vs-fundamental disambiguation via
the ERLE sweep, independent of the sanity-dismissed windowed-lag estimate.
"""

from __future__ import annotations

import argparse

from measure import (
    _build_transcriber,
    _resample_linear,
)

from .alignment import (
    _bleed_match_window_s,
    _bulk_delay_trim,
    _estimate_drift_ppm,
    _load_session_tracks,
)
from .apm import _run_apm, _transcribe_chunks
from .bleed import _classify_bleed
from .constants import (
    DRIFT_LIMITED_BLEED_FRACTION,
    DRIFT_LIMITED_ERLE_DB,
    DRIFT_LIMITED_ERLE_LIFT_DB,
    LOG,
)
from .erle import _classify_erle_shape, _drift_sweep, _erle_db, _time_resolved_erle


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
