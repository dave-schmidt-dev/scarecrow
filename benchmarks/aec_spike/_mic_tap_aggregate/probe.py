"""
The `probe` subcommand: build the aggregate, capture, and report rate/channel-order
sanity.
"""

from __future__ import annotations

import argparse

import numpy as np

from .capture import _capture
from .constants import (
    LOG,
    MIC_CHANNELS_EXPECTED,
    RATE_TOLERANCE_FRACTION,
    TARGET_SAMPLE_RATE,
)
from .handle import MicTapHandle, build_mic_tap_aggregate, destroy_mic_tap_aggregate

# ---------------------------------------------------------------------------
# Phase A: probe (headless, safe to run now)
# ---------------------------------------------------------------------------


def run_probe(args: argparse.Namespace) -> int:
    """Phase A: does the mic+tap aggregate instantiate and deliver real audio?

    Headless -- no speaker playback needed. Creates the aggregate, opens it
    as a sounddevice InputStream, captures `args.duration` seconds, and
    reports channel layout, ACTUAL delivered sample rate (not just the
    nominal rate the device reports), and per-channel RMS. Always tears
    down via `try`/`finally`.
    """
    LOG.info("=== mic+tap aggregate PROBE (Stage C / Step 2, Phase A) ===")
    handle: MicTapHandle | None = None
    try:
        try:
            handle = build_mic_tap_aggregate(mic_uid=args.mic_uid)
        except RuntimeError as exc:
            LOG.error("aggregate/tap did not instantiate: %s", exc)
            print(f"VERDICT: PROBE FAIL -- {exc}")
            return 1

        LOG.info(
            "aggregate instantiated: aggregate_id=%d tap_id=%d device_index=%d name=%r",
            handle.aggregate_id,
            handle.tap_id,
            handle.device_index,
            handle.aggregate_name,
        )

        from scarecrow._coreaudio import get_tap_format

        tap_fmt = get_tap_format(handle.tap_id)
        tap_channels = tap_fmt[1] if tap_fmt else None
        expected_channels = (
            MIC_CHANNELS_EXPECTED + tap_channels if tap_channels is not None else None
        )
        LOG.info(
            "tap native format (read from CoreAudio, not assumed): %s",
            f"{tap_fmt[0]:.0f} Hz, {tap_fmt[1]} channel(s)"
            if tap_fmt
            else "unavailable",
        )

        import sounddevice as sd

        info = sd.query_devices(handle.device_index)
        reported_max_channels = info["max_input_channels"]
        reported_default_sr = info["default_samplerate"]
        LOG.info(
            "sounddevice reports: max_input_channels=%d default_samplerate=%.1f Hz",
            reported_max_channels,
            reported_default_sr,
        )

        LOG.info("capturing %.1fs...", args.duration)
        audio, elapsed, _max_channels = _capture(handle, args.duration)

        if audio.shape[0] == 0:
            LOG.error("no audio blocks captured in %.1fs window", args.duration)
            print("VERDICT: PROBE FAIL -- no audio blocks captured")
            return 1

        total_frames = audio.shape[0]
        channel_count = audio.shape[1]
        effective_rate = total_frames / elapsed if elapsed > 0 else 0.0
        rms_per_channel = np.sqrt(np.mean(audio.astype(np.float64) ** 2, axis=0))
        finite = bool(np.all(np.isfinite(rms_per_channel)))

        LOG.info("=== PROBE RESULTS ===")
        LOG.info(
            "captured: total_frames=%d elapsed=%.3fs effective_rate=%.1f Hz channel_count=%d",
            total_frames,
            elapsed,
            effective_rate,
            channel_count,
        )
        for i, rms in enumerate(rms_per_channel):
            # Channel ORDER (subdevices-then-taps -> ch0=mic, ch1..N=tap) is
            # an assumption per the module docstring -- labeled "(assumed)"
            # rather than asserted as verified fact.
            role = "mic (assumed, ch0)" if i == 0 else f"tap (assumed, ch{i})"
            LOG.info(
                "  channel %d: RMS=%.6f finite=%s  [%s]", i, rms, np.isfinite(rms), role
            )

        rate_deviation = (
            abs(effective_rate - TARGET_SAMPLE_RATE) / TARGET_SAMPLE_RATE
            if TARGET_SAMPLE_RATE
            else float("inf")
        )
        rate_ok = rate_deviation <= RATE_TOLERANCE_FRACTION
        channels_ok = expected_channels is None or channel_count == expected_channels

        reasons: list[str] = []
        if not rate_ok:
            reasons.append(
                f"effective rate {effective_rate:.1f}Hz is {rate_deviation * 100:.0f}% off "
                f"the {TARGET_SAMPLE_RATE:.0f}Hz target (>{RATE_TOLERANCE_FRACTION * 100:.0f}% "
                "tolerance) -- possible known-hazard rate mismatch, see module docstring"
            )
        if not channels_ok:
            reasons.append(
                f"channel count {channel_count} != expected {expected_channels} "
                f"(mic={MIC_CHANNELS_EXPECTED} + tap={tap_channels})"
            )
        if not finite:
            reasons.append("one or more channel RMS values are NaN/Inf")

        passed = rate_ok and channels_ok and finite
        rms_str = ", ".join(f"ch{i}={r:.6f}" for i, r in enumerate(rms_per_channel))
        if passed:
            print(
                "VERDICT: PROBE PASS -- "
                f"aggregate_id={handle.aggregate_id} channels={channel_count} "
                f"effective_rate={effective_rate:.1f}Hz rms=[{rms_str}]"
            )
        else:
            print(f"VERDICT: PROBE FAIL -- {'; '.join(reasons)}")
        return 0 if passed else 1
    finally:
        if handle is not None:
            destroy_mic_tap_aggregate(handle)
