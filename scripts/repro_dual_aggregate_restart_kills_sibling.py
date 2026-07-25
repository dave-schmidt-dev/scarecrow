"""Manual diagnostic — does restarting one aggregate's stream kill a sibling?

Opt-in, human-run, hardware-touching diagnostic. NOT part of the pytest gate
(opens real system-audio-tap + mic+tap streams). Run with:

    uv run python scripts/repro_dual_aggregate_restart_kills_sibling.py

Why this exists
----------------
Production runs a bare system-audio Process Tap aggregate
(``SystemAudioCapture``, ``scarecrow/sys_audio.py``) and a mic+Process-Tap
aggregate (``EchoCancelledCapture``, ``scarecrow/aec_capture.py``)
*simultaneously* whenever AEC is enabled (default-on, ``scarecrow/config.py``)
— and both wrap the same global system-audio mix (``scarecrow/audio_tap.py``).

``scripts/repro_portaudio_reinit_kills_streams.py`` already proved that a
*full* PortAudio re-init (``sd._terminate()``/``sd._initialize()``) silently
kills every other open ``sounddevice`` stream in the process. That hazard is
exactly why both ``SystemAudioCapture.restart_stream()`` and
``EchoCancelledCapture.restart_stream()`` deliberately avoid a full re-init on
recovery: they reopen only their OWN ``sd.InputStream`` against the
already-existing aggregate device (no ``destroy_*``/``create_*`` call, no
``sd._terminate()``/``sd._initialize()``) — see
``EchoCancelledCapture.restart_stream()``'s own docstring for the 2026-07-22
postmortem this was built to avoid.

The open question this script answers: does even that NARROWER, production
``restart_stream()`` sequence (``.stream.stop()`` -> ``.stream.close()`` ->
new ``sd.InputStream(...)`` -> ``.start()``) still silently kill a SIBLING
aggregate's already-open stream in the same process? This is the suspected
mechanism behind the intermittent BT-output-switch AEC-recovery flap — see
``TASKS.md`` and the
``~/Documents/Projects/.plans/scarecrow/bt-switch-recovery-flap-diagnostics-2026-07-23.md``
plan, §3 Phase A. Both restart directions (sys -> AEC and AEC -> sys) are
exercised and reported separately in one run, to answer the plan's symmetry
question.

This is a diagnostic, not a test: it never asserts or raises on the outcome
and is designed to exit 0 whether or not the hazard reproduces. A non-repro
on some machine/OS/CoreAudio version is a fact to report, not a script
failure. (An unexpected failure of the restart mechanism itself, or a
Ctrl-C, is allowed to propagate after cleanup runs — same boundary the
template script draws around ``sd._terminate()``/``sd._initialize()``.)
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sounddevice as sd

    from scarecrow.audio_tap import MicTapHandle

# Settle/observe window per phase. These Process-Tap aggregates deliver callbacks
# only when audio buffers are available (bursty, not a fixed cadence), so a window
# too short can misread a live-but-sparse aggregate as dead (before==0 ->
# INCONCLUSIVE). Overridable for a spike via REPRO_INTERVAL_SECONDS.
_INTERVAL_SECONDS = float(os.environ.get("REPRO_INTERVAL_SECONDS", "1.5"))


class _CallbackCounter:
    """Thread-safe callback counter.

    ``sounddevice`` invokes the stream callback on PortAudio's own audio
    thread, so the increment and the main-thread reads are guarded by a lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0

    def increment(self) -> None:
        with self._lock:
            self._count += 1

    def value(self) -> int:
        with self._lock:
            return self._count


def _open_sys_stream(device_index: int, counter: _CallbackCounter) -> sd.InputStream:
    """Open a real InputStream on the sys tap.

    Mirrors ``SystemAudioCapture.start()``.
    """
    import sounddevice as sd

    dev_info = sd.query_devices(device_index)
    sample_rate = int(dev_info["default_samplerate"])
    channels = dev_info["max_input_channels"]

    def _callback(indata, frames, time_info, status) -> None:
        counter.increment()

    stream = sd.InputStream(
        samplerate=sample_rate,
        channels=channels,
        dtype="int16",
        device=device_index,
        callback=_callback,
    )
    try:
        stream.start()
    except Exception:
        # start() failed after construction succeeded -- close the
        # half-open stream here rather than letting it leak as an
        # unreachable local (INV-4).
        with contextlib.suppress(Exception):
            stream.close()
        raise
    return stream


def _restart_sys_stream(
    stream: sd.InputStream, device_index: int, counter: _CallbackCounter
) -> sd.InputStream:
    """Mirror ``SystemAudioCapture.restart_stream()``: stop/close/reopen/start."""
    import sounddevice as sd

    with contextlib.suppress(Exception):
        stream.stop()
        stream.close()

    dev_info = sd.query_devices(device_index)
    sample_rate = int(dev_info["default_samplerate"])
    channels = dev_info["max_input_channels"]

    def _callback(indata, frames, time_info, status) -> None:
        counter.increment()

    new_stream = sd.InputStream(
        samplerate=sample_rate,
        channels=channels,
        dtype="int16",
        device=device_index,
        callback=_callback,
    )
    try:
        new_stream.start()
    except Exception:
        with contextlib.suppress(Exception):
            new_stream.close()
        raise
    return new_stream


def _open_aec_stream(
    mic_handle: MicTapHandle, sample_rate: int, counter: _CallbackCounter
) -> sd.InputStream:
    """Open a real InputStream on the mic+tap aggregate.

    Mirrors ``EchoCancelledCapture.start()``.
    """
    import sounddevice as sd

    def _callback(indata, frames, time_info, status) -> None:
        counter.increment()

    stream = sd.InputStream(
        device=mic_handle.device_index,
        samplerate=sample_rate,
        channels=mic_handle.mic_channels + mic_handle.tap_channels,
        dtype="float32",
        callback=_callback,
    )
    try:
        stream.start()
    except Exception:
        with contextlib.suppress(Exception):
            stream.close()
        raise
    return stream


def _restart_aec_stream(
    stream: sd.InputStream,
    mic_handle: MicTapHandle,
    sample_rate: int,
    counter: _CallbackCounter,
) -> sd.InputStream:
    """Mirror ``EchoCancelledCapture.restart_stream()``: stop/close/reopen/start."""
    import sounddevice as sd

    with contextlib.suppress(Exception):
        stream.stop()
        stream.close()

    def _callback(indata, frames, time_info, status) -> None:
        counter.increment()

    new_stream = sd.InputStream(
        device=mic_handle.device_index,
        samplerate=sample_rate,
        channels=mic_handle.mic_channels + mic_handle.tap_channels,
        dtype="float32",
        callback=_callback,
    )
    try:
        new_stream.start()
    except Exception:
        with contextlib.suppress(Exception):
            new_stream.close()
        raise
    return new_stream


def _report_direction(direction_label: str, before: int, during: int) -> str:
    """Report CONFIRMED / NOT REPRODUCED / INCONCLUSIVE for one direction.

    Mirrors ``repro_portaudio_reinit_kills_streams.py``'s before/during
    comparison: ``before == 0`` means the untouched aggregate was never
    confirmed alive (inconclusive); ``during == 0`` after the restart means
    its callbacks stopped completely (confirmed cross-kill); anything else
    means it kept firing (not reproduced). Report only, never assert.
    """
    if before == 0:
        verdict = "INCONCLUSIVE"
        print(
            f"[{direction_label}] INCONCLUSIVE: the untouched aggregate produced "
            "0 callbacks even BEFORE the restart, so it was never confirmed "
            "alive (no audio, or the device delivered nothing). Cannot judge "
            "the hazard for this direction."
        )
    elif during == 0:
        verdict = "CONFIRMED"
        print(
            f"[{direction_label}] CONFIRMED: restarting the other aggregate's "
            "stream silently killed this one's callbacks -- fired before, "
            "stopped completely after, no exception, no status flag. This is "
            "the cross-kill hazard the BT-switch recovery-flap plan suspects."
        )
    else:
        verdict = "NOT REPRODUCED"
        print(
            f"[{direction_label}] NOT REPRODUCED: the untouched aggregate kept "
            "firing after the sibling's restart on this machine/OS/CoreAudio "
            "version. Report this as a fact; it is not a script failure."
        )
    return verdict


def _check_self_recovery(
    direction_label: str, counter: _CallbackCounter, verdict: str
) -> None:
    """Report whether a CONFIRMED cross-kill self-recovers without a restart.

    No-op (no extra wait) when ``verdict`` isn't ``"CONFIRMED"`` -- there is
    nothing to recover from. Plan §3 Phase A step 5 asks whether the killed
    aggregate "self-recovers (and after how long) or stays dead until it too
    is restarted"; this answers that with one more settle interval.
    """
    if verdict != "CONFIRMED":
        return
    before = counter.value()
    time.sleep(_INTERVAL_SECONDS)
    during = counter.value() - before
    if during > 0:
        print(
            f"[{direction_label}] Self-recovery: the killed aggregate resumed "
            f"on its own ({during} callbacks in the next "
            f"{_INTERVAL_SECONDS:.1f}s) without being restarted itself."
        )
    else:
        print(
            f"[{direction_label}] Self-recovery: the killed aggregate stayed "
            f"dead ({_INTERVAL_SECONDS:.1f}s further wait, 0 callbacks) -- did "
            "not recover on its own."
        )


def main() -> None:
    from scarecrow.aec_capture import AGGREGATE_SAMPLE_RATE
    from scarecrow.audio_tap import (
        create_mic_tap_aggregate,
        create_system_tap,
        destroy_mic_tap_aggregate,
        destroy_system_tap,
    )

    tap_handle = None
    mic_handle = None
    sys_stream = None
    aec_stream = None
    verdict_sys_to_aec = None
    verdict_aec_to_sys = None

    try:
        # 1. Build a sys tap aggregate.
        tap_handle = create_system_tap()
        if tap_handle is None:
            print(
                "create_system_tap() returned None -- system audio unavailable "
                "(wrong macOS version, missing System Audio Recording "
                "permission, or missing pyobjc-framework-CoreAudio). Cannot "
                "run the diagnostic. This is not a script failure."
            )
            return

        # 2. Build a mic+tap aggregate.
        mic_handle = create_mic_tap_aggregate()
        if mic_handle is None:
            print(
                "create_mic_tap_aggregate() returned None -- mic+tap "
                "aggregate unavailable. Cannot run the diagnostic. This is "
                "not a script failure."
            )
            return

        sys_counter = _CallbackCounter()
        aec_counter = _CallbackCounter()

        # 3. Open real InputStreams on both, mirroring production's exact
        #    stream-open parameters (see module docstring).
        try:
            sys_stream = _open_sys_stream(tap_handle.device_index, sys_counter)
        except Exception as exc:
            print(f"Could not open the sys tap InputStream: {exc!r}")
            print(
                "No real system-audio input is available in this "
                "environment -- cannot run the diagnostic. This is not a "
                "script failure."
            )
            return

        try:
            aec_stream = _open_aec_stream(
                mic_handle, AGGREGATE_SAMPLE_RATE, aec_counter
            )
        except Exception as exc:
            print(f"Could not open the mic+tap InputStream: {exc!r}")
            print(
                "No real mic+tap input is available in this environment -- "
                "cannot run the diagnostic. This is not a script failure."
            )
            return

        # 4. Let both settle -- callbacks should accumulate on each, proving
        #    both streams are alive before either is touched.
        time.sleep(_INTERVAL_SECONDS)
        print(
            f"Settle ({_INTERVAL_SECONDS:.1f}s): sys={sys_counter.value()} "
            f"callbacks, aec={aec_counter.value()} callbacks"
        )

        # 5. Direction 1: restart the sys stream, leave the AEC stream
        #    untouched. `before` is captured immediately ahead of the
        #    restart (not the settle read above) so callbacks landing in
        #    the gap can't leak into the "during" count and mask a genuine
        #    0-after-restart result -- same rationale as the template
        #    script.
        before_aec = aec_counter.value()
        print(
            "Restarting the sys tap stream (production restart_stream() "
            "sequence) -- AEC aggregate left untouched..."
        )
        sys_stream = _restart_sys_stream(
            sys_stream, tap_handle.device_index, sys_counter
        )
        time.sleep(_INTERVAL_SECONDS)
        during_aec = aec_counter.value() - before_aec
        print(
            f"[sys -> AEC] Untouched AEC aggregate: {during_aec} callbacks in "
            f"{_INTERVAL_SECONDS:.1f}s after the sys restart"
        )
        verdict_sys_to_aec = _report_direction("sys -> AEC", before_aec, during_aec)
        _check_self_recovery("sys -> AEC", aec_counter, verdict_sys_to_aec)

        # 6. Direction 2 (symmetry check): restart the AEC stream, leave
        #    the sys stream untouched.
        before_sys = sys_counter.value()
        print(
            "Restarting the AEC (mic+tap) stream (production "
            "restart_stream() sequence) -- sys aggregate left untouched..."
        )
        aec_stream = _restart_aec_stream(
            aec_stream, mic_handle, AGGREGATE_SAMPLE_RATE, aec_counter
        )
        time.sleep(_INTERVAL_SECONDS)
        during_sys = sys_counter.value() - before_sys
        print(
            f"[AEC -> sys] Untouched sys aggregate: {during_sys} callbacks in "
            f"{_INTERVAL_SECONDS:.1f}s after the AEC restart"
        )
        verdict_aec_to_sys = _report_direction("AEC -> sys", before_sys, during_sys)
        _check_self_recovery("AEC -> sys", sys_counter, verdict_aec_to_sys)
    finally:
        # INV-4: every exit path (normal completion, exception, Ctrl-C)
        # releases both streams and both aggregates. Streams first (they
        # reference the aggregate devices), then the aggregates -- each
        # guarded individually and by a None-check so a failure or absence
        # at one resource never skips the rest. Extends the template's
        # single-resource cleanup (lines ~113-120) to these four resources.
        if sys_stream is not None:
            with contextlib.suppress(Exception):
                sys_stream.stop()
            with contextlib.suppress(Exception):
                sys_stream.close()
        if aec_stream is not None:
            with contextlib.suppress(Exception):
                aec_stream.stop()
            with contextlib.suppress(Exception):
                aec_stream.close()
        if tap_handle is not None:
            with contextlib.suppress(Exception):
                destroy_system_tap(tap_handle)
        if mic_handle is not None:
            with contextlib.suppress(Exception):
                destroy_mic_tap_aggregate(mic_handle)

    # 7. Final summary -- report only, never assert.
    print()
    print("=== Summary ===")
    print(f"sys -> AEC: {verdict_sys_to_aec}")
    print(f"AEC -> sys: {verdict_aec_to_sys}")


if __name__ == "__main__":
    main()
