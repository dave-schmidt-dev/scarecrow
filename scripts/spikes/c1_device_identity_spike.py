# THROWAWAY C.1 spike — do NOT ship as product code
"""C.1 spike — does a FIXED mic+tap aggregate UID let PortAudio skip reinit
*and* still resolve the sounddevice index to the NEW aggregate object?

Plan item 1 hypothesizes that reusing a stable/fixed CoreAudio aggregate UID
(instead of the ``uuid.uuid4().hex[:8]``-suffixed UID/name that
``create_mic_tap_aggregate`` mints on every call — see
``scarecrow/audio_tap.py:532-534``) across a destroy+recreate cycle would let
PortAudio skip its expensive ``sd._terminate()``/``sd._initialize()``
re-scan (``scarecrow/audio_tap.py:64-95``, the ``_find_sounddevice_index``
fallback path item 1 wants to avoid).

That's only half the story. ``_find_sounddevice_index`` resolves a
sounddevice index by **name match only** — it takes ``aggregate_id`` as a
parameter but never uses it to disambiguate (``scarecrow/audio_tap.py:64-77``,
docstring: "Matches by name since PortAudio doesn't expose AudioObjectIDs.").
CR-7 is the real risk this spike exists to test: if the name is now stable
across rebuilds, PortAudio's cached device list may already contain an entry
with that name *from the previous (destroyed) aggregate*, and a plain re-scan
would happily return that stale index without ever forcing a reinit — i.e.
"reinit skipped" could just as easily mean "identity never verified" as it
could mean "correctly bound to the new device". A skipped reinit alone is NOT
proof of correct binding.

Distinguishing the two (the crux of this spike)
-------------------------------------------------
1. **Reinit skipped?** Monkeypatch ``sounddevice._terminate`` /
   ``sounddevice._initialize`` around each call to the REAL (unmodified)
   ``audio_tap._find_sounddevice_index`` and count invocations. Zero calls
   during the *second* (post-rebuild) resolution = reinit skipped.
2. **Identity bound to the NEW aggregate?** A skipped reinit only proves the
   cached PortAudio slot answered the name query — it says nothing about
   whether that slot's underlying CoreAudio object is the live, just-created
   aggregate or a zombie pointing at the just-destroyed one. The only
   oracle that actually distinguishes "live" from "zombie" is to *open a real
   sd.InputStream on the resolved index and read actual audio callbacks*: a
   destroyed CoreAudio aggregate is (per CoreAudio's stated contract for
   destroyed AudioObjectIDs) no longer a valid device — PortAudio should
   fail to open a stream against it (or the stream opens but never delivers
   frames). A stream that opens and delivers real frames after the rebuild
   is the closest thing to proof the index is bound to the NEW, live object.

SUCCESS requires BOTH: reinit skipped on rebuild AND the resolved index
proven live (real audio callbacks) post-rebuild.

API-surface caveat (flagged for the plan, not a spike blocker)
-----------------------------------------------------------------
``create_mic_tap_aggregate()`` has NO parameter for a caller-supplied
aggregate UID/name — it always mints a fresh ``uuid.uuid4().hex[:8]`` suffix
internally (``scarecrow/audio_tap.py:532-534``). It cannot be called twice
with a "fixed UID" as-is. This spike does NOT call it; it reimplements the
same aggregate-build sequence inline (same ``scarecrow._coreaudio``
primitives, same CATapDescription/tap dance ``create_mic_tap_aggregate``
uses) parameterized on an externally supplied UID/name, so the *aggregate
build* is a faithful mirror. The *index resolution* step calls the REAL,
unmodified ``scarecrow.audio_tap._find_sounddevice_index`` — no
reimplementation there, so the reinit-skip measurement reflects actual
product code. If item 1 is adopted, ``create_mic_tap_aggregate`` would need a
new parameter (or a fixed-UID variant) to actually use this pattern in
production — that's a follow-up code change, not something this spike
blocks on.

Constraints (per the spike's own rules)
------------------------------------------
- Read-only against ``scarecrow/`` — no product code is modified. The
  monkeypatching of ``sounddevice._terminate``/``_initialize`` is done at
  runtime, in this process only, and restored immediately after each measured
  call.
- Touches real hardware (mic + system-audio Process Tap + two aggregate
  device create/destroy cycles). Not run as part of this authoring pass; run
  manually later via ``uv run python scripts/spikes/c1_device_identity_spike.py``.
- Report-only style, matching the existing ``scripts/repro_*.py`` diagnostics:
  never asserts on the outcome, always attempts full cleanup in ``finally``,
  prints live progress (no silent multi-second waits), and exits 0 whether or
  not the hypothesis holds — a FAIL/AMBIGUOUS verdict is a fact to report,
  not a script crash.
"""

from __future__ import annotations

import argparse
import contextlib
import sys
import time

# Fixed identifiers reused across BOTH builds in this spike -- this is the
# thing under test. Prefixed distinctly from production's
# "com.scarecrow.mictap-<random>" / "Scarecrow MicTap <random>" so a stray
# leftover aggregate from a crashed run is easy to spot in Audio MIDI Setup.
DEFAULT_FIXED_UID = "com.scarecrow.mictap-SPIKE-C1-FIXED"
DEFAULT_FIXED_NAME = "Scarecrow MicTap SPIKE C1 FIXED"

# Buffer size to configure on the aggregate before handing it to sounddevice
# -- mirrors create_mic_tap_aggregate's own set_device_buffer_size(..., 1024)
# call (scarecrow/audio_tap.py:570).
_BUFFER_FRAMES = 1024


def _log(msg: str) -> None:
    """Print a timestamped progress line, flushed immediately.

    No step in this script should run silently for more than a couple of
    seconds without one of these -- long CoreAudio calls, PortAudio reinit,
    and the liveness-wait loop all bracket themselves with _log calls.
    """
    print(f"[{time.monotonic():8.2f}s] {msg}", flush=True)


class ReinitStats:
    """Call counts + total time spent inside a monkeypatched reinit window."""

    def __init__(self) -> None:
        self.terminate_calls = 0
        self.initialize_calls = 0
        self.elapsed_s = 0.0

    @property
    def reinit_happened(self) -> bool:
        return self.terminate_calls > 0 or self.initialize_calls > 0

    def __str__(self) -> str:
        return (
            f"_terminate() x{self.terminate_calls}, "
            f"_initialize() x{self.initialize_calls}, "
            f"{self.elapsed_s * 1000:.1f}ms total"
        )


@contextlib.contextmanager
def _instrument_portaudio_reinit():
    """Monkeypatch ``sounddevice._terminate``/``_initialize`` to count calls.

    ``audio_tap._find_sounddevice_index`` does ``import sounddevice as sd``
    locally and calls ``sd._terminate()``/``sd._initialize()`` by attribute
    lookup at call time -- patching the module object here (same object
    Python's import machinery hands back everywhere, via ``sys.modules``) is
    visible to that call without touching ``scarecrow/audio_tap.py`` at all.
    Restored unconditionally on exit so the rest of the process (and any
    later phase of this script) sees the real functions again.
    """
    import sounddevice as sd

    stats = ReinitStats()
    orig_terminate = sd._terminate
    orig_initialize = sd._initialize

    def _wrapped_terminate(*a, **kw):
        stats.terminate_calls += 1
        t0 = time.monotonic()
        try:
            return orig_terminate(*a, **kw)
        finally:
            stats.elapsed_s += time.monotonic() - t0

    def _wrapped_initialize(*a, **kw):
        stats.initialize_calls += 1
        t0 = time.monotonic()
        try:
            return orig_initialize(*a, **kw)
        finally:
            stats.elapsed_s += time.monotonic() - t0

    sd._terminate = _wrapped_terminate
    sd._initialize = _wrapped_initialize
    try:
        yield stats
    finally:
        sd._terminate = orig_terminate
        sd._initialize = orig_initialize


def _resolve_index_instrumented(aggregate_id: int, name: str):
    """Call the REAL ``audio_tap._find_sounddevice_index`` under instrumentation.

    Returns ``(index | None, ReinitStats, wall_seconds)``. Deliberately does
    NOT reimplement the scan/reinit logic -- the whole point is to measure
    the actual product code path, not a copy of it.
    """
    from scarecrow import audio_tap

    with _instrument_portaudio_reinit() as stats:
        t0 = time.monotonic()
        idx = audio_tap._find_sounddevice_index(aggregate_id, name)
        wall = time.monotonic() - t0
    return idx, stats, wall


def _build_mic_tap_aggregate(mic_uid: str, agg_uid: str, agg_name: str):
    """Mirror ``create_mic_tap_aggregate``'s body with an externally supplied UID/name.

    Faithful mirror of ``scarecrow/audio_tap.py:432-615`` (same PyObjC calls,
    same ``_coreaudio`` primitives, same aggregate description shape) --
    the ONLY difference is ``agg_uid``/``agg_name`` come from the caller
    instead of a fresh ``uuid.uuid4().hex[:8]`` suffix each time, since
    ``create_mic_tap_aggregate`` has no parameter for that (see module
    docstring's API-surface caveat). Returns a dict of the fields this spike
    needs, or ``None`` on any failure (mirrors the None-on-failure contract).
    """
    import CoreAudio

    from scarecrow import audio_tap
    from scarecrow._coreaudio import (
        cfarray,
        cfarray_append,
        cfdict,
        cfdict_set,
        cfnum,
        cfstr,
        create_aggregate_device,
        get_tap_format,
        set_device_buffer_size,
        set_device_sample_rate,
    )

    mic_device_id = audio_tap._find_device_by_uid(mic_uid)
    if mic_device_id is None:
        _log(f"FAIL: mic device with uid {mic_uid!r} not found on this system")
        return None
    _log(f"Mic sub-device found: id={mic_device_id} uid={mic_uid}")

    tap_desc = (
        CoreAudio.CATapDescription.alloc().initStereoGlobalTapButExcludeProcesses_([])
    )
    tap_uuid = str(tap_desc.UUID())
    status, tap_id = CoreAudio.AudioHardwareCreateProcessTap(tap_desc, None)
    if status != 0:
        _log(f"FAIL: AudioHardwareCreateProcessTap status={status}")
        return None
    _log(f"Process Tap created: tap_id={tap_id} uuid={tap_uuid}")

    tap_fmt = get_tap_format(tap_id)
    if tap_fmt is None:
        _log("FAIL: could not read tap format")
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        return None
    tap_rate, tap_channels = tap_fmt
    _log(f"Tap format: {tap_rate:.0f} Hz, {tap_channels} channel(s)")

    mic_subdevice_entry = cfdict()
    cfdict_set(mic_subdevice_entry, "uid", cfstr(mic_uid))
    subdevice_list = cfarray()
    cfarray_append(subdevice_list, mic_subdevice_entry)

    tap_entry = cfdict()
    cfdict_set(tap_entry, "uid", cfstr(tap_uuid))
    cfdict_set(tap_entry, "drift", cfnum(1))
    tap_list = cfarray()
    cfarray_append(tap_list, tap_entry)

    desc = cfdict()
    cfdict_set(desc, "uid", cfstr(agg_uid))
    cfdict_set(desc, "name", cfstr(agg_name))
    cfdict_set(desc, "private", cfnum(1))
    cfdict_set(desc, "subdevices", subdevice_list)
    cfdict_set(desc, "master", cfstr(mic_uid))
    cfdict_set(desc, "taps", tap_list)
    cfdict_set(desc, "tapautostart", cfnum(1))

    aggregate_id = create_aggregate_device(desc)
    if aggregate_id is None:
        _log(f"FAIL: create_aggregate_device failed for uid={agg_uid!r}")
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        return None
    _log(f"Aggregate device created: aggregate_id={aggregate_id} name={agg_name!r}")

    set_device_sample_rate(aggregate_id, tap_rate)
    set_device_buffer_size(aggregate_id, _BUFFER_FRAMES)

    return {
        "tap_id": tap_id,
        "aggregate_id": aggregate_id,
        "agg_uid": agg_uid,
        "agg_name": agg_name,
        "mic_uid": mic_uid,
        "tap_channels": tap_channels,
        # destroy_aggregate_device / CoreAudio handles are looked up lazily
        # by the caller at teardown time to avoid re-importing here.
    }


def _destroy_mic_tap(built: dict) -> None:
    """Mirror ``destroy_mic_tap_aggregate``: aggregate first, then the tap."""
    import CoreAudio

    from scarecrow._coreaudio import destroy_aggregate_device

    destroy_aggregate_device(built["aggregate_id"])
    CoreAudio.AudioHardwareDestroyProcessTap(built["tap_id"])
    _log(f"Destroyed aggregate_id={built['aggregate_id']} tap_id={built['tap_id']}")


def _total_channels_for(built: dict, device_index: int) -> int | None:
    """Return the aggregate's mic+tap channel count via sounddevice, or None."""
    import sounddevice as sd

    total = int(sd.query_devices(device_index).get("max_input_channels", 0))
    if total <= 0:
        return None
    return total


def _check_liveness(device_index: int, channels: int, timeout_s: float):
    """Open a real InputStream and wait for at least one real audio callback.

    This is the definitive oracle (see module docstring): a resolved index
    that's actually a stale/zombie reference to a destroyed CoreAudio
    aggregate should fail to open, or open but never deliver a callback.
    Returns ``(alive: bool, detail: str)``.
    """
    import sounddevice as sd

    from scarecrow.aec_capture import AGGREGATE_SAMPLE_RATE

    got = {"frames": 0}

    def _callback(indata, frames, time_info, status) -> None:
        got["frames"] += frames

    stream = None
    try:
        stream = sd.InputStream(
            device=device_index,
            samplerate=AGGREGATE_SAMPLE_RATE,
            channels=channels,
            dtype="float32",
            callback=_callback,
        )
        stream.start()
    except Exception as exc:
        detail = f"InputStream open/start raised {type(exc).__name__}: {exc}"
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.close()
        return False, detail

    try:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout_s and got["frames"] == 0:
            time.sleep(0.05)
    finally:
        with contextlib.suppress(Exception):
            stream.stop()
        with contextlib.suppress(Exception):
            stream.close()

    if got["frames"] > 0:
        return True, f"{got['frames']} frames delivered within {timeout_s:.1f}s"
    return False, f"stream opened but 0 frames delivered within {timeout_s:.1f}s"


def _print_verdict(
    *,
    reinit_skipped: bool,
    reinit_stats,
    index_unchanged: bool,
    idx_a,
    idx_b,
    live_b: bool,
    live_detail: str,
) -> bool:
    print()
    print("=== C.1 device-identity spike: results ===")
    print(f"Rebuild resolution reinit stats: {reinit_stats}")
    print(f"Reinit skipped on rebuild: {reinit_skipped}")
    print(f"Resolved index before rebuild: {idx_a}")
    print(f"Resolved index after rebuild:  {idx_b}")
    print(f"Index unchanged across rebuild: {index_unchanged}")
    print(f"Post-rebuild index proven live: {live_b} ({live_detail})")
    print()

    success = reinit_skipped and live_b
    if success:
        print("SPIKE RESULT: SUCCESS")
        print(
            "Reinit was skipped on rebuild AND the resolved index was proven "
            "bound to the NEW, live aggregate (real audio callbacks). Fixed-UID "
            "reuse looks safe for item 1 -- but note CR-7 still requires "
            "verifying liveness explicitly if this pattern ships; the plain "
            "name-match in _find_sounddevice_index does not do this on its "
            "own (see module docstring)."
        )
    elif not reinit_skipped:
        print("SPIKE RESULT: FAIL/AMBIGUOUS: reinit was NOT skipped on rebuild")
        print(
            "PortAudio still forced a full _terminate/_initialize cycle even "
            "with a fixed UID/name -- the hypothesis's point (a) does not "
            "hold on this machine/OS/PortAudio version. Item 1's expected "
            "win (skipping the expensive re-scan) would not materialize."
        )
    else:
        print(
            "SPIKE RESULT: FAIL/AMBIGUOUS: reinit was skipped but the resolved "
            "index was NOT proven live"
        )
        print(
            "This is the CR-7 failure mode: PortAudio answered the by-name "
            "query from stale cache without reinit, and the returned index "
            "did not deliver real audio -- i.e. a stale-cache hit pointing at "
            "(or past) the destroyed old aggregate, not the new one. Fixed-UID "
            "reuse would be UNSAFE without an explicit liveness/identity check "
            "on top of _find_sounddevice_index."
        )
    return success


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "THROWAWAY C.1 spike: prove (or refute) that a fixed mic+tap "
            "aggregate UID lets PortAudio skip reinit on rebuild AND still "
            "resolves to the NEW aggregate, not a stale cache hit on the "
            "destroyed old one. Touches real audio hardware -- run manually."
        )
    )
    parser.add_argument(
        "--mic-uid",
        default="BuiltInMicrophoneDevice",
        help="CoreAudio device UID of the mic to use (default: built-in mic).",
    )
    parser.add_argument(
        "--fixed-uid",
        default=DEFAULT_FIXED_UID,
        help="Fixed aggregate UID reused across both builds (the thing under test).",
    )
    parser.add_argument(
        "--fixed-name",
        default=DEFAULT_FIXED_NAME,
        help="Fixed aggregate display name reused across both builds.",
    )
    parser.add_argument(
        "--live-timeout",
        type=float,
        default=3.0,
        help=(
            "Seconds to wait for real audio callbacks when proving "
            "liveness (default: 3.0)."
        ),
    )
    args = parser.parse_args()

    from scarecrow.audio_tap import _check_macos_version

    if not _check_macos_version():
        _log(
            "FAIL/AMBIGUOUS: this machine does not meet the macOS 14.2+ "
            "Process Tap API requirement -- cannot run the spike."
        )
        return 0

    try:
        import CoreAudio  # noqa: F401
    except ImportError:
        _log(
            "FAIL/AMBIGUOUS: pyobjc-framework-CoreAudio is not installed -- "
            "cannot run the spike."
        )
        return 0

    built_a = None
    built_b = None
    try:
        # --- Build A: first aggregate with the fixed UID/name ---
        _log(f"Building aggregate A (uid={args.fixed_uid!r}) ...")
        built_a = _build_mic_tap_aggregate(
            args.mic_uid, args.fixed_uid, args.fixed_name
        )
        if built_a is None:
            _log("FAIL/AMBIGUOUS: could not build aggregate A -- see FAIL line above.")
            return 0

        _log("Resolving sounddevice index for aggregate A (instrumented) ...")
        idx_a, stats_a, wall_a = _resolve_index_instrumented(
            built_a["aggregate_id"], args.fixed_name
        )
        _log(
            f"Aggregate A resolved: index={idx_a}, stats=[{stats_a}], "
            f"wall={wall_a:.3f}s"
        )
        if idx_a is None:
            _log(
                "FAIL/AMBIGUOUS: aggregate A never became visible to "
                "sounddevice -- cannot proceed."
            )
            return 0

        total_channels_a = _total_channels_for(built_a, idx_a)
        if total_channels_a is None:
            _log(
                "FAIL/AMBIGUOUS: could not read max_input_channels for "
                "aggregate A's resolved index."
            )
            return 0

        # --- CONTROL A: prove aggregate A is LIVE before we destroy it ---
        # Without this, B's live=False can't distinguish "zombie stale index"
        # from "this oracle/mirror can't open ANY of these aggregates". A must
        # open and deliver frames for B's failure to mean anything.
        _log(
            f"[CONTROL-A] Opening InputStream on LIVE aggregate A index={idx_a} "
            f"(channels={total_channels_a}) BEFORE destroy ..."
        )
        live_a, live_detail_a = _check_liveness(
            idx_a, total_channels_a, args.live_timeout
        )
        _log(f"[CONTROL-A] Aggregate A liveness: live={live_a} ({live_detail_a})")

        # --- Destroy A ---
        _log("Destroying aggregate A ...")
        _destroy_mic_tap(built_a)
        destroyed_a_aggregate_id = built_a["aggregate_id"]
        built_a = None  # already torn down; keep the finally block idempotent

        # --- Build B: recreate with the SAME fixed UID/name ---
        _log(f"Building aggregate B (SAME uid={args.fixed_uid!r}) ...")
        built_b = _build_mic_tap_aggregate(
            args.mic_uid, args.fixed_uid, args.fixed_name
        )
        if built_b is None:
            _log("FAIL/AMBIGUOUS: could not build aggregate B -- see FAIL line above.")
            return 0

        if built_b["aggregate_id"] == destroyed_a_aggregate_id:
            _log(
                "NOTE: CoreAudio reused the exact same AudioObjectID for "
                "aggregate B as aggregate A -- unusual but not itself a "
                "failure; liveness check below is still the real proof."
            )

        _log(
            "Resolving sounddevice index for aggregate B "
            "(instrumented, THE key measurement) ..."
        )
        idx_b, stats_b, wall_b = _resolve_index_instrumented(
            built_b["aggregate_id"], args.fixed_name
        )
        _log(
            f"Aggregate B resolved: index={idx_b}, stats=[{stats_b}], "
            f"wall={wall_b:.3f}s"
        )
        if idx_b is None:
            _log(
                "FAIL/AMBIGUOUS: aggregate B never became visible to "
                "sounddevice -- cannot proceed."
            )
            return 0

        reinit_skipped = not stats_b.reinit_happened
        index_unchanged = idx_a == idx_b

        # --- Liveness proof on the post-rebuild index ---
        total_channels_b = _total_channels_for(built_b, idx_b) or total_channels_a
        _log(
            f"Opening a real InputStream on index={idx_b} "
            f"(channels={total_channels_b}) to prove liveness "
            f"(timeout={args.live_timeout:.1f}s) ..."
        )
        live_b, live_detail = _check_liveness(
            idx_b, total_channels_b, args.live_timeout
        )
        _log(f"Liveness check: live={live_b} ({live_detail})")

        # --- CONTROL B: force a PortAudio reinit, re-resolve B, retest ---
        # If B-via-stale-index is dead but B-via-forced-reinit is LIVE, that
        # proves the ONLY route to a live index is the very reinit fixed-UID
        # reuse was trying to skip -- i.e. the C.2 optimization is self-defeating.
        import sounddevice as sd

        _log(
            "[CONTROL-B] Forcing sd._terminate()/_initialize(), then "
            "re-resolving aggregate B ..."
        )
        sd._terminate()
        sd._initialize()
        idx_b2, stats_b2, _wall_b2 = _resolve_index_instrumented(
            built_b["aggregate_id"], args.fixed_name
        )
        _log(
            f"[CONTROL-B] B re-resolved after forced reinit: index={idx_b2}, "
            f"stats=[{stats_b2}]"
        )
        live_b2 = None
        live_detail_b2 = "not attempted (re-resolve returned None)"
        if idx_b2 is not None:
            total_b2 = _total_channels_for(built_b, idx_b2) or total_channels_a
            live_b2, live_detail_b2 = _check_liveness(
                idx_b2, total_b2, args.live_timeout
            )
            _log(
                f"[CONTROL-B] B (post-reinit) liveness: live={live_b2} "
                f"({live_detail_b2})"
            )

        # --- Control summary + disambiguated verdict ---
        print()
        print("=== C.1 controls (disambiguation) ===")
        print(f"[CONTROL-A] LIVE aggregate A opened: {live_a} ({live_detail_a})")
        print(
            f"[CONTROL-B] main B resolve stayed reinit-free (0/0): "
            f"{not stats_b.reinit_happened} -- [{stats_b}]"
        )
        print(
            f"[CONTROL-B] B re-resolved index after forced reinit: {idx_b2} "
            f"(was {idx_b} via stale cache)"
        )
        print(f"[CONTROL-B] B (post-reinit) live: {live_b2} ({live_detail_b2})")
        if live_a and not live_b and live_b2:
            print(
                "CONTROL VERDICT: ZOMBIE CONFIRMED -- a live index is reachable "
                "ONLY via reinit. Fixed-UID-to-skip-reinit is self-defeating; "
                "the random-UID status quo is protective (forces the reinit). "
                "C.2's optimization goal is dead."
            )
        elif not live_a:
            print(
                "CONTROL VERDICT: ORACLE/MIRROR SUSPECT -- even the LIVE "
                "aggregate A failed to open, so B's live=False proves nothing "
                "about zombies. Do NOT trust the primary verdict; escalate."
            )
        elif live_a and not live_b and not live_b2:
            print(
                "CONTROL VERDICT: DEEPER PROBLEM -- B stayed dead even after a "
                "forced reinit. Not a simple stale-cache zombie; escalate."
            )
        else:
            print("CONTROL VERDICT: INCONCLUSIVE -- inspect the values above.")
        print()

        _print_verdict(
            reinit_skipped=reinit_skipped,
            reinit_stats=stats_b,
            index_unchanged=index_unchanged,
            idx_a=idx_a,
            idx_b=idx_b,
            live_b=live_b,
            live_detail=live_detail,
        )
        # Report-only, matching scripts/repro_*.py convention: exit 0 whether
        # the hypothesis held or not -- a FAIL/AMBIGUOUS verdict is a fact to
        # report, not a script failure.
        return 0
    finally:
        # Always attempt full cleanup, regardless of where we bailed out.
        if built_a is not None:
            with contextlib.suppress(Exception):
                _destroy_mic_tap(built_a)
        if built_b is not None:
            with contextlib.suppress(Exception):
                _destroy_mic_tap(built_b)


if __name__ == "__main__":
    sys.exit(main())
