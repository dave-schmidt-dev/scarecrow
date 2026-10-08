"""Manual diagnostic (#25) — the raw mic dies on an AEC tier-2 aggregate rebuild.

Opt-in, human-run, hardware-touching diagnostic. NOT part of the pytest gate
(opens a real input device + system-audio tap). Run with:

    uv run python scripts/repro_25_raw_mic_dies_on_aec_tier2_reinit.py

Why this exists (#25)
---------------------
The historical #25 legacy-TUI incident recorded this mystery: after AEC
recovery gives up, STT correctly routes to the raw
``AudioRecorder`` -- yet the mic produced ZERO frames for the REST of the
session. Suspect: the raw recorder's own stream was already dead once "the
shared VPIO aggregate failed."

``scripts/repro_portaudio_reinit_kills_streams.py`` already proves the
low-level PRIMITIVE on bare ``sd.InputStream``s: a PortAudio
``sd._terminate()/_initialize()`` re-init silently kills every other open
stream in the process (callback just stops; no exception, no status). This
script builds on that with the #25-SPECIFIC picture: it stands up the REAL
shared capture primitives in explicit coexistence order -- a
real raw ``AudioRecorder`` bare-mic stream AND a real ``EchoCancelledCapture``
mic+tap aggregate stream, coexisting -- then drives each AEC-recovery
operation in turn and measures whether the RAW mic keeps delivering:

  A  coexistence     both open, warm 3s          -> both alive?
  B  tier-1 flap     aec.restart_stream() x3      -> raw survives in-place restart?
  C  give-up/teardown aec.stop()                  -> raw survives AEC teardown?
  D  tier-2 reinit   create_mic_tap_aggregate()   -> raw survives a fresh-UID reinit?
  E  raw watchdog    rec.restart_stream()         -> can raw's own watchdog recover?

Observed (2026-07-25, this hardware, reproduced 2/2):
  A LIVE  B LIVE  C LIVE  D DEAD (stale 0.0s -> 3.1s)  E RECOVERED (stale -> 0.0s)

  => a TIER-2 full rebuild (``create_mic_tap_aggregate`` ->
     ``_find_sounddevice_index`` cache-miss -> ``sd._terminate()/_initialize()``)
     silently kills the raw stream, and it is RECOVERABLE by a single
     ``AudioRecorder.restart_stream()``. This is a genuine LATENT HAZARD.

CORRECTION (field evidence, 2026-07-25 — do NOT over-read this as #25's cause):
the actual #25 session ``~/recordings/2026-07-24_17-19-32`` REFUTES the above as
its cause. Its ``transcript.jsonl`` shows give-up via the TIER-1 FLAP at 20s (no
tier-2 rebuild -- a pure tier-1 flap does not escalate; see
``test_recover_aec_if_dead_gives_up_when_tier1_flaps``), and its ``audio.flac`` is
a COMPLETE 45.86s recording -> the raw stream stayed ALIVE all session, it did
NOT die. That session ran on pre-``a027f82`` code; its silence is better
explained by the flap-window mis-routing ``a027f82`` already fixed. So this
script proves a real latent hazard, but #25's real open question is whether it
still occurs on current code AT ALL -- needs a FRESH ``--debug`` capture.

Also still open: this forces the tier-2 reinit DIRECTLY and does NOT prove which
native production path would fire it in a field sequence. Native AEC recovery
transfers the existing handle instead of creating an aggregate while raw capture
is open. Topology refresh owns its admitted close/rebuild transaction; this
diagnostic deliberately forces a fresh aggregate outside that transaction. The
reinit is PortAudio-cache-state dependent (fires only on a cache-miss UID).

Diagnostic, not a test: never asserts or raises on the outcome. A non-repro on
some machine/OS/PortAudio version is a fact to report, not a script failure.
"""

from __future__ import annotations

import contextlib
import time
from pathlib import Path

from scarecrow import config
from scarecrow.aec_capture import EchoCancelledCapture
from scarecrow.audio_tap import create_mic_tap_aggregate, destroy_mic_tap_aggregate
from scarecrow.recorder import AudioRecorder

_SCRATCH = Path(__file__).resolve().parent.parent / ".logs"
_WARM = 3.0
_STALE = 1.0  # seconds_since_last_callback above this == the stream went silent


def _raw_state(rec: AudioRecorder) -> str:
    warm = rec.has_received_callback
    stale = rec.seconds_since_last_callback
    verdict = "LIVE" if (warm and stale < _STALE) else "DEAD/SILENT"
    return f"raw: has_callback={warm} stale={stale:.2f}s -> {verdict}"


def _aec_state(aec: EchoCancelledCapture) -> str:
    return (
        f"aec: is_alive={aec.is_alive} has_callback={aec.has_received_callback} "
        f"stale={aec.seconds_since_last_callback:.2f}s"
    )


def main() -> None:
    cfg = config.config
    _SCRATCH.mkdir(exist_ok=True)
    rec: AudioRecorder | None = None
    aec: EchoCancelledCapture | None = None
    extra_handle = None
    try:
        # --- build the aggregate handle first, exactly like __main__ (before
        # any stream opens) so the AEC start path is the faithful preset path.
        print("building mic+tap aggregate handle (as __main__ does)...")
        handle = create_mic_tap_aggregate()
        if handle is None:
            print(
                "FATAL: create_mic_tap_aggregate() -> None (aggregate/TCC unavailable)"
            )
            return
        print(
            f"  handle: device_index={handle.device_index} "
            f"mic_channels={handle.mic_channels} tap_channels={handle.tap_channels}"
        )

        # --- Explicit shared-primitive coexistence: raw InputStream first.
        print("\nstarting raw AudioRecorder (bare mic InputStream)...")
        rec = AudioRecorder(_SCRATCH / "repro_25_raw_mic.wav")
        rec.start()

        # --- Then the AEC aggregate stream, using its actual preset-handle path.
        print("starting EchoCancelledCapture (mic+tap aggregate stream)...")
        aec = EchoCancelledCapture(cfg=cfg, mic_tap_handle=handle)
        aec.start()

        # ================= Phase A: coexistence =================
        print(f"\n[A] coexistence — warming {_WARM}s with BOTH streams open...")
        time.sleep(_WARM)
        print(f"    {_raw_state(rec)}")
        print(f"    {_aec_state(aec)}")
        a_raw_live = (
            rec.has_received_callback and rec.seconds_since_last_callback < _STALE
        )
        a_aec_live = aec.is_alive and aec.has_received_callback
        print(
            f"    VERDICT A: raw={'LIVE' if a_raw_live else 'DEAD'} "
            f"aec={'LIVE' if a_aec_live else 'DEAD'}"
        )
        if not a_raw_live:
            print(
                "    NOTE: raw never went live even at coexistence — probe topology "
                "may differ from production (sys tap absent, order, TCC). Continuing."
            )

        # ================= Phase B: tier-1 flap =================
        print(
            "\n[B] tier-1 flap — aec.restart_stream() x3 (in-place, same aggregate)..."
        )
        for i in range(3):
            try:
                aec.restart_stream()
            except Exception as exc:
                print(f"    restart #{i + 1} raised: {exc!r}")
            time.sleep(1.0)
            print(f"    after restart #{i + 1}: {_raw_state(rec)}")
        b_raw_live = (
            rec.has_received_callback and rec.seconds_since_last_callback < _STALE
        )
        print(f"    VERDICT B: raw {'SURVIVED' if b_raw_live else 'DIED during'} flap")

        # ================= Phase C: AEC give-up / teardown =================
        print(
            "\n[C] AEC give-up — aec.stop() (full teardown: stream+thread+aggregate)..."
        )
        aec.stop()
        aec = None
        print(f"    tearing down, warming {_WARM}s (raw is now the sole mic source)...")
        time.sleep(_WARM)
        print(f"    {_raw_state(rec)}")
        c_raw_live = (
            rec.has_received_callback and rec.seconds_since_last_callback < _STALE
        )
        print(
            f"    VERDICT C: raw {'SURVIVED' if c_raw_live else 'DIED after'} teardown"
        )

        # ================= Phase D: tier-2 reinit killer =================
        print(
            "\n[D] tier-2 reinit — create_mic_tap_aggregate() (fresh UID -> may force "
            "sd._terminate()/_initialize())..."
        )
        extra_handle = create_mic_tap_aggregate()
        print(f"    fresh aggregate built: {extra_handle is not None}")
        time.sleep(_WARM)
        print(f"    {_raw_state(rec)}")
        d_raw_live = (
            rec.has_received_callback and rec.seconds_since_last_callback < _STALE
        )
        print(
            f"    VERDICT D: raw {'SURVIVED' if d_raw_live else 'DIED after'} "
            f"a fresh-UID aggregate build (doc'd reinit stream killer)"
        )

        # ================= Phase E: raw watchdog recovery =================
        e_tested = not d_raw_live
        e_raw_live = None
        if e_tested:
            print("\n[E] raw watchdog recovery — rec.restart_stream()...")
            try:
                rec.restart_stream()
            except Exception as exc:
                print(f"    rec.restart_stream() raised: {exc!r}")
            time.sleep(_WARM)
            print(f"    {_raw_state(rec)}")
            e_raw_live = (
                rec.has_received_callback and rec.seconds_since_last_callback < _STALE
            )
            print(
                f"    VERDICT E: raw {'RECOVERED' if e_raw_live else 'STAYED DEAD'} "
                f"after an in-place restart_stream()"
            )
        else:
            print("\n[E] skipped — raw did not die at D, nothing to recover.")

        # ================= Summary =================
        print("\n" + "=" * 60)
        print("SUMMARY (raw-mic survival across AEC operations):")
        print(f"  A coexistence          raw={'LIVE' if a_raw_live else 'DEAD'}")
        print(f"  B tier-1 flap          raw={'LIVE' if b_raw_live else 'DEAD'}")
        print(f"  C AEC give-up/teardown raw={'LIVE' if c_raw_live else 'DEAD'}")
        print(f"  D tier-2 reinit build  raw={'LIVE' if d_raw_live else 'DEAD'}")
        if e_tested:
            print(
                f"  E raw restart  raw={'RECOVERED' if e_raw_live else 'STAYED DEAD'}"
            )
        if a_raw_live and b_raw_live and c_raw_live and not d_raw_live:
            print(
                "  => #25 killer is the TIER-2 REINIT (create_mic_tap_aggregate), "
                "NOT the tier-1 flap/give-up path."
            )
            if e_raw_live:
                print(
                    "     Recoverable in-place: fix target is the raw "
                    "_check_device_loss watchdog after an AEC-rebuild reinit."
                )
        elif a_raw_live and not (b_raw_live and c_raw_live):
            print("  => the flap/teardown itself kills raw (deeper than doc'd reinit).")
        elif a_raw_live and b_raw_live and c_raw_live and d_raw_live:
            print(
                "  => raw survived ALL phases — starvation NOT reproduced here; "
                "#25 lives elsewhere / is field-specific (needs --debug capture)."
            )
        else:
            print(
                "  => inconclusive (raw not live at coexistence) — see per-phase notes."
            )
    finally:
        if aec is not None:
            with contextlib.suppress(Exception):
                aec.stop()
        if rec is not None:
            with contextlib.suppress(Exception):
                rec.stop()
        if extra_handle is not None:
            with contextlib.suppress(Exception):
                destroy_mic_tap_aggregate(extra_handle)


if __name__ == "__main__":
    main()
