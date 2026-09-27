"""
The default-mode orchestration (`run`): load, align, AEC3-process, classify bleed, and
report the ceiling result.
"""

from __future__ import annotations

import argparse

from measure import (
    _build_transcriber,
)

from .alignment import _align_tracks, _bleed_match_window_s, _load_session_tracks
from .apm import _run_apm, _transcribe_chunks, _write_evidence_wav
from .bleed import _classify_bleed
from .constants import LOG
from .erle import _erle_db, _windowed_erle_db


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
