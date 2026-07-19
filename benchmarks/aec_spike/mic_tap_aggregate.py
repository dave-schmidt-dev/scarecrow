#!/usr/bin/env python3
"""Mic + Process-Tap-in-one-aggregate spike -- Stage C / Step 2, Signal-Level AEC plan.

THROWAWAY SPIKE. Not part of the scarecrow production package: does not
modify `scarecrow/`, `pyproject.toml`, `uv.lock`, or `scripts/run_test_suite.sh`.
Full context: TASKS.md's active-plan pointer ->
~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-tasks.md
(Stage C - Step 2) and the companion plan doc (signal-level-aec-2026-07-19.md,
Sec.7 "Stage C fallback").

Topology under test: put the built-in microphone (near-end) AND a global
system-audio Process Tap (far-end reference) into ONE private CoreAudio
aggregate device, with the mic as the clock master
(`kAudioAggregateDeviceMainSubDeviceKey`) and the tap drift-compensated
(`kAudioSubTapDriftCompensationKey=1`), so a single `sounddevice.InputStream`
opened on the aggregate delivers mic + tap frame-locked -- no separate
PortAudio-clocked mic stream and CoreAudio-clocked tap stream to drift apart.
`aec3_ceiling.py` (Stage C / Step 1) measured a stable ~-1020ppm clock-rate
mismatch between those two independently-clocked paths on this machine; that
mismatch is exactly what this aggregate is meant to eliminate structurally,
by construction, rather than by post-hoc drift correction.

No published example of a mic-plus-process-tap-in-one-aggregate exists (the
only public examples tap-only or pair a tap with an *output* device). So the
first and only question Phase A (the `probe` subcommand) exists to answer:
does it instantiate, and does it deliver audio at the labeled rate with the
expected channel layout? Phase A is headless and safe to run immediately --
no speaker playback required, System Audio Recording permission is already
granted to this app.

Phase B (`drift`, `aec`) needs far-end audio actually playing over the
speakers, which is owner-gated -- both subcommands are implemented below
(not stubs) but are not run as part of this spike; the owner runs them
separately once Phase A's result is in.

Reuse: CoreAudio/CoreFoundation primitives come from `scarecrow._coreaudio`
(read-only import, mirrors `scarecrow/audio_tap.py`'s own pattern exactly
for the Process Tap half). Phase B's transcription/AEC3 plumbing reuses
helpers from the sibling `measure.py` and `aec3_ceiling.py` spike scripts
(same directory -- see each subcommand's docstring for exactly what's
imported and why).

Run contract:
    uv run --with sounddevice --with numpy python \\
        benchmarks/aec_spike/mic_tap_aggregate.py probe [--duration SECONDS]
    uv run --with sounddevice --with numpy --with livekit python \\
        benchmarks/aec_spike/mic_tap_aggregate.py drift --duration 30
    uv run --with sounddevice --with numpy --with livekit python \\
        benchmarks/aec_spike/mic_tap_aggregate.py aec --duration 30

`--help` completes before any CoreAudio/sounddevice/scarecrow import -- see
the deferred imports throughout this module (mirrors measure.py's and
aec3_ceiling.py's own discipline).

CR-1 (hard safety rule): this script's stdout/log output is METRICS ONLY --
sample rates, channel counts, RMS values, bleed-line COUNTS. It never
prints, logs, or returns transcribed text. `probe` never writes a file at
all (kept in memory); if `drift`/`aec` ever need evidence output, it must go
under the gitignored `benchmarks/aec_spike/evidence/` directory only.

Known hazard (see `scarecrow/audio_tap.py:186-188`): an aggregate built with
an *output* device as a sub-device has previously reported 48kHz but
DELIVERED at ~16kHz (a 3x rate mismatch) once opened via sounddevice. This
spike adds an *input* mic sub-device instead, which is a different code path
in CoreAudio's aggregate implementation, but the same failure mode could
recur. `probe` guards against this explicitly: it measures the actual
delivered frame rate (frames captured / wall-clock elapsed) rather than
trusting the device's reported nominal rate.
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass

import numpy as np

LOG = logging.getLogger("mic_tap_aggregate")

# Verified fact (see teammate brief / recon): the built-in mic's CoreAudio
# UID, transport `bltn`, MONO (1 input channel), native 48000 Hz.
MIC_UID_DEFAULT = "BuiltInMicrophoneDevice"
# Verified fact: built-in mic is mono. Combined with the tap's OWN reported
# channel count (read empirically via get_tap_format, NOT hard-assumed) this
# gives the probe's expected total channel count -- channel ORDER
# (subdevices-then-taps -> ch0=mic, ch1..N=tap) is still an assumption the
# probe reports on rather than treats as ground truth.
MIC_CHANNELS_EXPECTED = 1

TARGET_SAMPLE_RATE = 48000.0
TARGET_BUFFER_FRAMES = 1024
PROBE_DURATION_S = 4.0
DEFAULT_PHASE_B_DURATION_S = 30.0
# How far the measured effective rate may deviate from TARGET_SAMPLE_RATE
# before probe calls it a rate-mismatch failure (guards the known hazard
# above -- a 3x mismatch blows this out by ~200%, a 5% band is generous
# slack for ordinary callback/scheduling jitter, not an invitation to a real
# mismatch).
RATE_TOLERANCE_FRACTION = 0.05

# Module-level safety net: tracks the active handle so atexit can clean up
# even if a subcommand crashes before reaching its own try/finally.
_active_handle: MicTapHandle | None = None


@dataclass
class MicTapHandle:
    """Opaque handle for an active mic+tap aggregate and its underlying Process Tap."""

    tap_id: int
    tap_uuid: str
    aggregate_id: int
    aggregate_uid: str
    aggregate_name: str
    device_index: int
    mic_uid: str


# ---------------------------------------------------------------------------
# Aggregate construction / teardown
# ---------------------------------------------------------------------------


def _find_device_by_uid(uid: str) -> int | None:
    """Return the CoreAudio AudioObjectID whose device UID matches, or None.

    Used to fail fast with a clear message if `mic_uid` doesn't resolve to a
    real device, rather than letting AudioHardwareCreateAggregateDevice fail
    opaquely with the UID buried in a sub-dictionary.
    """
    from scarecrow._coreaudio import (
        PROP_DEVICE_UID,
        get_string_property,
        list_device_ids,
    )

    for device_id in list_device_ids():
        if get_string_property(device_id, PROP_DEVICE_UID) == uid:
            return device_id
    return None


def _find_sounddevice_index(name: str) -> int | None:
    """Find the sounddevice device index for our aggregate device, by exact name.

    Mirrors `scarecrow/audio_tap.py`'s `_find_sounddevice_index` pattern:
    scan sounddevice's cached device list first; if the aggregate isn't
    there (created after PortAudio's list was cached), force a full
    PortAudio re-init and scan again.
    """
    import sounddevice as sd

    def _scan() -> int | None:
        for i, dev in enumerate(sd.query_devices()):
            if dev.get("max_input_channels", 0) > 0 and dev.get("name", "") == name:
                return i
        return None

    idx = _scan()
    if idx is not None:
        return idx

    LOG.debug("Device %r not in PortAudio cache, forcing re-init", name)
    try:
        sd._terminate()
        sd._initialize()
    except Exception:
        LOG.debug("PortAudio re-init failed", exc_info=True)
        return None

    return _scan()


def build_mic_tap_aggregate(mic_uid: str = MIC_UID_DEFAULT) -> MicTapHandle:
    """Create a private CoreAudio aggregate combining the mic and a system-audio Process Tap.

    The mic sub-device is the clock master (`kAudioAggregateDeviceMainSubDeviceKey`);
    the tap is drift-compensated (`kAudioSubTapDriftCompensationKey=1`), so
    the aggregate follows the mic's clock and CoreAudio itself keeps the tap
    locked to it -- eliminating the independent-clock-domain drift that
    Stage C / Step 1 measured between the mic's PortAudio path and the tap's
    separate CoreAudio path (~-1020ppm, `aec3_ceiling.py` / RESULTS.md).

    Mirrors the Process Tap creation in `scarecrow/audio_tap.py`'s
    `create_system_tap` exactly (same PyObjC calls, same global-stereo-mix
    tap description) -- only the aggregate description differs (adds the
    mic as a sub-device + clock master; `audio_tap.py`'s own aggregate is
    deliberately tap-only, see its comment at lines ~186-188 on why an
    *output* sub-device broke the delivered rate).

    Args:
        mic_uid: CoreAudio device UID of the microphone to use as both a
            sub-device and the clock master. Defaults to the built-in mic's
            verified UID.

    Returns:
        A `MicTapHandle` describing the created tap, aggregate, and the
        sounddevice index it's visible under.

    Raises:
        RuntimeError: if `mic_uid` doesn't resolve to a real device, the
            Process Tap can't be created (e.g. missing System Audio
            Recording permission), the aggregate device can't be created,
            or the aggregate never becomes visible to sounddevice. The
            message includes the CoreAudio status code where one is
            available.
    """
    global _active_handle

    import CoreAudio

    from scarecrow._coreaudio import (
        cfarray,
        cfarray_append,
        cfdict,
        cfdict_set,
        cfnum,
        cfstr,
        create_aggregate_device,
        destroy_aggregate_device,
        set_device_buffer_size,
        set_device_sample_rate,
    )

    mic_device_id = _find_device_by_uid(mic_uid)
    if mic_device_id is None:
        raise RuntimeError(f"mic device with uid {mic_uid!r} not found on this system")
    LOG.info("mic sub-device found: id=%d uid=%s", mic_device_id, mic_uid)

    # 1. Process Tap (global stereo mix) -- mirrors audio_tap.py exactly.
    tap_desc = (
        CoreAudio.CATapDescription.alloc().initStereoGlobalTapButExcludeProcesses_([])
    )
    tap_uuid = str(tap_desc.UUID())
    status, tap_id = CoreAudio.AudioHardwareCreateProcessTap(tap_desc, None)
    if status != 0:
        raise RuntimeError(
            f"AudioHardwareCreateProcessTap failed (status {status}) -- check "
            "System Audio Recording permission in Privacy & Security"
        )
    LOG.info("Process Tap created (id=%d, uuid=%s)", tap_id, tap_uuid)

    # 2. Aggregate description: mic sub-device (clock master) + drift-
    #    compensated tap. Unique uid/name per run so sounddevice can
    #    disambiguate (matches audio_tap.py's own uid_suffix rationale).
    suffix = uuid.uuid4().hex[:8]
    agg_uid = f"com.scarecrow.mictap-{suffix}"
    agg_name = f"Scarecrow MicTap {suffix}"

    mic_subdevice_entry = cfdict()
    cfdict_set(mic_subdevice_entry, "uid", cfstr(mic_uid))  # kAudioSubDeviceUIDKey
    subdevice_list = cfarray()
    cfarray_append(subdevice_list, mic_subdevice_entry)

    tap_entry = cfdict()
    cfdict_set(tap_entry, "uid", cfstr(tap_uuid))  # kAudioSubTapUIDKey
    cfdict_set(tap_entry, "drift", cfnum(1))  # kAudioSubTapDriftCompensationKey
    tap_list = cfarray()
    cfarray_append(tap_list, tap_entry)

    desc = cfdict()
    cfdict_set(desc, "uid", cfstr(agg_uid))
    cfdict_set(desc, "name", cfstr(agg_name))
    cfdict_set(desc, "private", cfnum(1))
    cfdict_set(desc, "subdevices", subdevice_list)
    cfdict_set(desc, "master", cfstr(mic_uid))  # kAudioAggregateDeviceMainSubDeviceKey
    cfdict_set(desc, "taps", tap_list)
    cfdict_set(desc, "tapautostart", cfnum(1))  # kAudioAggregateDeviceTapAutoStartKey

    aggregate_id = create_aggregate_device(desc)
    if aggregate_id is None:
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        raise RuntimeError(
            "AudioHardwareCreateAggregateDevice failed -- see the WARNING log line "
            "above (from scarecrow._coreaudio.create_aggregate_device) for the "
            "CoreAudio OSStatus code"
        )
    LOG.info("Aggregate device created (id=%d, name=%s)", aggregate_id, agg_name)

    # Configure sample rate + buffer size BEFORE sounddevice/PortAudio opens
    # it -- audio_tap.py notes this matters to avoid a wrong delivered rate.
    set_device_sample_rate(aggregate_id, TARGET_SAMPLE_RATE)
    set_device_buffer_size(aggregate_id, TARGET_BUFFER_FRAMES)

    # 3. Find the aggregate in sounddevice.
    device_index = _find_sounddevice_index(agg_name)
    if device_index is None:
        destroy_aggregate_device(aggregate_id)
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        raise RuntimeError(
            f"aggregate device {agg_name!r} (id={aggregate_id}) was created but "
            "never became visible to sounddevice, even after a PortAudio re-init"
        )
    LOG.info("Aggregate visible as sounddevice index %d", device_index)

    handle = MicTapHandle(
        tap_id=tap_id,
        tap_uuid=tap_uuid,
        aggregate_id=aggregate_id,
        aggregate_uid=agg_uid,
        aggregate_name=agg_name,
        device_index=device_index,
        mic_uid=mic_uid,
    )
    _active_handle = handle
    atexit.register(_atexit_cleanup)
    return handle


def destroy_mic_tap_aggregate(handle: MicTapHandle) -> None:
    """Tear down the aggregate device and its Process Tap.

    Always call from a `try`/`finally` -- aggregates and taps persist in
    CoreAudio until explicitly destroyed; a leak requires a reboot to clear.
    Destroys the aggregate before the tap (same order as `audio_tap.py`'s
    `destroy_system_tap`).

    Args:
        handle: the handle returned by `build_mic_tap_aggregate`.
    """
    global _active_handle

    import CoreAudio

    from scarecrow._coreaudio import destroy_aggregate_device

    destroy_aggregate_device(handle.aggregate_id)
    CoreAudio.AudioHardwareDestroyProcessTap(handle.tap_id)
    LOG.info(
        "Destroyed aggregate (id=%d) and Process Tap (id=%d)",
        handle.aggregate_id,
        handle.tap_id,
    )

    if _active_handle is handle:
        _active_handle = None


def _atexit_cleanup() -> None:
    """Safety net: destroy the active aggregate/tap on process exit."""
    if _active_handle is not None:
        with contextlib.suppress(Exception):
            destroy_mic_tap_aggregate(_active_handle)


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def _capture(handle: MicTapHandle, duration_s: float) -> tuple[np.ndarray, float, int]:
    """Open the aggregate as a sounddevice InputStream and capture `duration_s` seconds.

    Args:
        handle: an active mic+tap aggregate handle.
        duration_s: how long to capture, in wall-clock seconds.

    Returns:
        `(audio, elapsed_s, max_input_channels)` where `audio` is
        `[frames, channels]` float32 and `elapsed_s` is the actual
        wall-clock time the stream was open -- used, together with
        `audio.shape[0]`, to compute the ACTUAL delivered sample rate
        (frames / elapsed_s), independent of whatever rate the device
        claims to be running at (see module docstring's known hazard).
    """
    import sounddevice as sd

    info = sd.query_devices(handle.device_index)
    max_channels = int(info["max_input_channels"])
    blocks: list[np.ndarray] = []

    def _callback(
        indata: np.ndarray, frames: int, time_info: object, status: object
    ) -> None:
        if status:
            LOG.warning("stream status: %s", status)
        blocks.append(indata.copy())

    with sd.InputStream(
        device=handle.device_index,
        samplerate=TARGET_SAMPLE_RATE,
        channels=max_channels,
        dtype="float32",
        blocksize=0,
        callback=_callback,
    ):
        start = time.monotonic()
        time.sleep(duration_s)
        elapsed = time.monotonic() - start

    if not blocks:
        return np.zeros((0, max_channels), dtype=np.float32), elapsed, max_channels
    audio = np.concatenate(blocks, axis=0)
    return audio, elapsed, max_channels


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

        from scarecrow.echo_filter import EchoFilter

        echo_filter = EchoFilter()
        raw_bleed, raw_near_end, _raw_starts = _classify_bleed(
            echo_filter, raw_chunks, tap_chunks, DEFAULT_BLEED_CHUNK_S
        )
        cleaned_bleed, cleaned_near_end, _cleaned_starts = _classify_bleed(
            echo_filter, cleaned_chunks, tap_chunks, DEFAULT_BLEED_CHUNK_S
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


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Mic + Process-Tap-in-one-aggregate spike (Stage C / Step 2, "
            "Signal-Level AEC plan). Phase A ('probe') is headless and safe "
            "to run now. Phase B ('drift', 'aec') needs far-end audio "
            "playing over the speakers -- owner-gated."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="DEBUG-level logging"
    )
    parser.add_argument(
        "--mic-uid",
        default=MIC_UID_DEFAULT,
        help=f"CoreAudio UID of the mic sub-device / clock master (default: {MIC_UID_DEFAULT!r})",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    probe = sub.add_parser(
        "probe",
        help="Phase A: does the mic+tap aggregate instantiate? (headless, safe to run now)",
    )
    probe.add_argument(
        "--duration",
        type=float,
        default=PROBE_DURATION_S,
        help=f"capture duration in seconds (default: {PROBE_DURATION_S:g})",
    )
    probe.set_defaults(func=run_probe)

    drift = sub.add_parser(
        "drift",
        help=(
            "Phase B: measure residual clock drift while far-end audio plays "
            "over speakers (OWNER-GATED)"
        ),
    )
    drift.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_PHASE_B_DURATION_S,
        help=f"capture duration in seconds (default: {DEFAULT_PHASE_B_DURATION_S:g})",
    )
    drift.set_defaults(func=run_drift)

    aec = sub.add_parser(
        "aec",
        help=(
            "Phase B: AEC3 residual-bleed check on the live-captured aggregate "
            "(OWNER-GATED)"
        ),
    )
    aec.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_PHASE_B_DURATION_S,
        help=f"capture duration in seconds (default: {DEFAULT_PHASE_B_DURATION_S:g})",
    )
    aec.set_defaults(func=run_aec)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    # --help exits inside parse_args(), before any CoreAudio/sounddevice/
    # scarecrow import.
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
