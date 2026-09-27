"""
The `aec` subcommand: capture through the aggregate and run it through aec3_ceiling's
AEC3 ceiling pipeline (lazy cross-import).
"""

from __future__ import annotations

import argparse

from .capture import _capture
from .constants import LOG, TARGET_SAMPLE_RATE
from .handle import MicTapHandle, build_mic_tap_aggregate, destroy_mic_tap_aggregate

# ---------------------------------------------------------------------------
# Phase B: aec (OWNER-GATED -- needs far-end audio playing over speakers)
# ---------------------------------------------------------------------------


def run_aec(args: argparse.Namespace) -> int:
    # NOTE: run only with speaker playback (owner-gated) -- see run_drift's
    # note above; the same assumption applies here.
    """Phase B: AEC3 residual-bleed check on the live-captured, frame-locked aggregate.

    Captures the aggregate live, resamples mic (near-end) and a mono mix of
    the tap channels (far-end reference) down to `aec3_ceiling.APM_SAMPLE_RATE`
    (16kHz, matches scarecrow's own STT rate and the offline ceiling test),
    runs livekit AEC3 frame-by-frame on exactly-10ms int16 frames (reusing
    `aec3_ceiling._run_apm` verbatim -- NOT `aec3_ceiling`'s two-file offline
    alignment, since a single aggregate stream is already frame-locked, no
    bulk-delay/drift correction needed), then transcribes raw vs cleaned mic
    and counts residual transcribable bleed lines against the tap reference
    (reusing `measure._build_transcriber`/`DEFAULT_BLEED_CHUNK_S` and
    `aec3_ceiling._transcribe_chunks`/`_classify_bleed`/`_erle_db`, all
    imported -- not reimplemented, per the task brief's reuse preference).

    CR-1: only bleed-line COUNTS and dB metrics are ever printed/logged --
    never transcript text.
    """
    LOG.info(
        "=== mic+tap aggregate AEC residual-bleed check (Stage C / Step 2, Phase B) ==="
    )
    handle: MicTapHandle | None = None
    try:
        handle = build_mic_tap_aggregate(mic_uid=args.mic_uid)
        LOG.info(
            "capturing %.1fs (far-end audio should already be playing)...",
            args.duration,
        )
        audio, elapsed, _max_channels = _capture(handle, args.duration)
        if audio.shape[0] == 0:
            print("VERDICT: AEC CHECK FAIL -- no audio blocks captured")
            return 1

        sr = int(TARGET_SAMPLE_RATE)
        mic = audio[:, 0]
        tap_mono = audio[:, 1:].mean(axis=1) if audio.shape[1] > 1 else audio[:, 0]
        LOG.info(
            "captured %.1fs (%d frames) @ %dHz, %d channel(s)",
            elapsed,
            audio.shape[0],
            sr,
            audio.shape[1],
        )

        # Same-directory sibling-module reuse (see aec3_ceiling.py's own
        # docstring note on why this import style works whether invoked via
        # `uv run .../mic_tap_aggregate.py` or `python -m` from within
        # aec_spike/): sys.path[0] is this script's own directory.
        from aec3_ceiling import (
            APM_SAMPLE_RATE,
            _classify_bleed,
            _erle_db,
            _run_apm,
            _transcribe_chunks,
        )
        from measure import DEFAULT_BLEED_CHUNK_S, _build_transcriber, _resample_linear

        mic_16k = _resample_linear(mic, sr, APM_SAMPLE_RATE)
        tap_16k = _resample_linear(tap_mono, sr, APM_SAMPLE_RATE)

        cleaned = _run_apm(mic_16k, tap_16k, APM_SAMPLE_RATE)
        raw_for_compare = mic_16k[: len(cleaned)]
        tap_for_compare = tap_16k[: len(cleaned)]

        transcriber = _build_transcriber()
        tap_chunks, *_tap_rest = _transcribe_chunks(
            transcriber, tap_for_compare, APM_SAMPLE_RATE, DEFAULT_BLEED_CHUNK_S
        )
        raw_chunks, *_raw_rest = _transcribe_chunks(
            transcriber, raw_for_compare, APM_SAMPLE_RATE, DEFAULT_BLEED_CHUNK_S
        )
        cleaned_chunks, *_cleaned_rest = _transcribe_chunks(
            transcriber, cleaned, APM_SAMPLE_RATE, DEFAULT_BLEED_CHUNK_S
        )

        raw_bleed, raw_near_end, _raw_starts = _classify_bleed(
            raw_chunks, tap_chunks, DEFAULT_BLEED_CHUNK_S
        )
        cleaned_bleed, cleaned_near_end, _cleaned_starts = _classify_bleed(
            cleaned_chunks, tap_chunks, DEFAULT_BLEED_CHUNK_S
        )
        erle = _erle_db(raw_for_compare, cleaned)

        LOG.info("=== AEC RESULTS ===")
        LOG.info("raw_bleed=%d cleaned_bleed=%d", raw_bleed, cleaned_bleed)
        LOG.info("raw_near_end=%d cleaned_near_end=%d", raw_near_end, cleaned_near_end)
        LOG.info("erle_db=%s", f"{erle:.2f}" if erle is not None else "n/a")

        if raw_bleed == 0:
            print(
                "VERDICT: AEC CHECK INCONCLUSIVE -- 0 bleed lines detected in the raw "
                "baseline over this capture window"
            )
            return 0

        pct_reduction = 100.0 * (raw_bleed - cleaned_bleed) / raw_bleed
        print(
            f"VERDICT: bleed {raw_bleed} -> {cleaned_bleed} ({pct_reduction:.1f}% reduction), "
            f"near_end {raw_near_end} -> {cleaned_near_end}, "
            f"erle={f'{erle:.2f}dB' if erle is not None else 'n/a'}"
        )
        return 0
    finally:
        if handle is not None:
            destroy_mic_tap_aggregate(handle)
