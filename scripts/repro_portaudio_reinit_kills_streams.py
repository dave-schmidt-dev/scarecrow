"""Manual diagnostic — proves PortAudio re-init silently kills open streams.

Opt-in, human-run, hardware-touching diagnostic. NOT part of the pytest
gate (opens a real input device). Run with:

    uv run python scripts/repro_portaudio_reinit_kills_streams.py

Why this exists
---------------
``sd._terminate()`` / ``sd._initialize()`` (PortAudio's full re-init) silently
kills ANY other already-open ``sounddevice.InputStream`` in the SAME process —
no exception, no status flag, the callback just stops firing forever. The
production code cares because two call sites run exactly that sequence while
other streams may be open:

  - ``scarecrow/audio_tap.py`` :: ``_find_sounddevice_index`` cache-miss fallback
  - ``scarecrow/devices.py`` :: ``refresh_devices``

Several shipped fixes (startup ordering in ``__main__.py``,
``revalidate_tap_index``, the two-tier AEC recovery) exist ONLY because this
hazard is real. This script re-verifies the premise on demand so it stays
evidence, not folklore. Full history: ``TASKS.md`` (2026-07-22
sys-audio-silence entry, "141 in 1.5s before → 0 after").

This is a diagnostic, not a test: it never asserts or raises on the outcome
and exits 0 whether or not the hazard reproduces. A non-repro on some
machine/OS/PortAudio version is a fact to report, not a script failure.
"""

import threading
import time

_INTERVAL_SECONDS = 1.5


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


def main() -> None:
    import sounddevice as sd

    counter = _CallbackCounter()

    def _callback(indata, frames, time_info, status) -> None:
        counter.increment()

    # 1. Open a real InputStream on the default input device.
    stream = None
    try:
        stream = sd.InputStream(callback=_callback)
        stream.start()
    except Exception as exc:
        print(f"Could not open a default input device: {exc!r}")
        print(
            "No real audio input device is available in this environment — "
            "cannot run the diagnostic. This is not a script failure."
        )
        if stream is not None:
            # InputStream() constructed but .start() raised -- close it so a
            # failed open doesn't leak the PortAudio handle.
            import contextlib

            with contextlib.suppress(Exception):
                stream.close()
        return

    try:
        # 2. Let it run — callbacks should accumulate, proving the stream is alive.
        time.sleep(_INTERVAL_SECONDS)
        interval1_count = counter.value()
        print(
            f"Interval 1 (stream alive): {interval1_count} callbacks in "
            f"{_INTERVAL_SECONDS:.1f}s"
        )

        # 3. Run the EXACT re-init sequence used in production
        #    (audio_tap._find_sounddevice_index / devices.refresh_devices),
        #    WITHOUT closing the stream above first. `before` is captured here,
        #    immediately ahead of the kill, rather than reusing interval1_count
        #    above -- callbacks landing in the gap between that earlier read and
        #    the actual sd._terminate() call would otherwise leak into the
        #    "during" count below and could mask a genuine 0-after-kill result.
        before = counter.value()
        print("Calling sd._terminate() / sd._initialize() (production re-init)...")
        sd._terminate()
        sd._initialize()

        # 4. Let it run again and see whether the ORIGINAL stream still fires.
        time.sleep(_INTERVAL_SECONDS)
        after_total = counter.value()
        during = after_total - before
        print(
            f"Interval 2 (after re-init): {during} callbacks in "
            f"{_INTERVAL_SECONDS:.1f}s"
        )
    finally:
        # The re-init may have invalidated the stream; cleanup is best-effort.
        import contextlib

        with contextlib.suppress(Exception):
            stream.stop()
        with contextlib.suppress(Exception):
            stream.close()

    # 5. Verdict — report only, never assert.
    print()
    if before == 0:
        print(
            "INCONCLUSIVE: the stream produced 0 callbacks even BEFORE the "
            "re-init, so it was never confirmed alive (no audio input, or the "
            "device delivered nothing). Cannot judge the hazard."
        )
    elif during == 0:
        print(
            "CONFIRMED: the re-init silently killed the open stream. Its "
            "callback fired during interval 1 but stopped completely after "
            "sd._terminate()/sd._initialize() — no exception, no status flag. "
            "This is the hazard the production fixes defend against."
        )
    else:
        print(
            "NOT REPRODUCED: the stream kept firing after the re-init on this "
            "machine/OS/PortAudio version. The hazard did NOT manifest here — "
            "report this as a fact; it is not a script failure."
        )


if __name__ == "__main__":
    main()
