"""Real-hardware reliability harness (#25 / #34) — storms the raw-mic
PortAudio reinit-kill mechanism and measures whether the REAL
``ScarecrowApp._check_device_loss`` watchdog reliably recovers it.

Opt-in, human/agent-run hardware diagnostic. NOT part of the pytest gate
(opens a real input device, builds/tears down real CoreAudio aggregates).
Run with:

    uv run python scripts/hw_mic_recovery_reliability.py

Why this exists
----------------
``scripts/repro_25_raw_mic_dies_on_aec_tier2_reinit.py`` already proved,
ONCE, that:

  (a) ``create_mic_tap_aggregate()`` mints a fresh random UID every call,
      forcing a PortAudio cache-miss -> ``sd._terminate()/_initialize()`` ->
      silently killing every other open ``sounddevice`` stream in the
      process, including a bare raw ``AudioRecorder`` mic stream that has
      nothing to do with AEC; and
  (b) a single ``rec.restart_stream()`` called BY HAND recovers it.

That script drives the recorder directly — it never asks whether the REAL
production watchdog (``ScarecrowApp._check_device_loss``, app.py:1202,
driven by the 1s ``_tick`` timer, app.py:653/956) notices and recovers on
its own, or how reliably it does so under REPEATED kills (the field trigger
— BT/topology switches, sys-focus rotations, AEC tier-2 rebuilds — is
plausibly recurring, not a single one-off). This harness closes that gap:
it constructs the REAL app (AEC off, so the raw ``AudioRecorder`` is the
only capture in play and starts clean — see the AEC-off rationale at the
construction site below), lets its own tick watchdog run in real time under
``run_test()``, and storms the reinit N times, measuring recovery success
and latency each time. A permanent silence after ANY kill is the #25/#34
regression this harness exists to catch before a human ever sees it live.

Deviations from a literal read of the milestone spec (rationale inline at
point of use too):
  - "Kill confirmed" is NOT "stale climbs > 3s", nor even "any observed
    sample with stale >= 1.0s" (an earlier version of this script used that
    and it under-reports: see below). Every tick, ``_check_device_loss``
    calls ``_sync_audio_devices_if_stale()`` FIRST; if creating a private
    CoreAudio aggregate changes the live device count, the tick takes a
    heavier device-refresh/rebuild path that swaps ``app._audio_recorder``
    for a brand-new object, instead of the plain ``restart_stream()`` path
    that mutates the existing one in place — and the rebuild path is not
    gated on the 3s staleness threshold at all.
    A scratch fine-grained trace (0.1s resolution, kept out of this file)
    caught the rebuild path completing in well under 1 SECOND on this
    hardware: stale climbed 0.25 -> 0.75s, then ``app._audio_recorder``'s
    ``id()`` changed to a fresh object already live. A poll gated on
    "observed stale >= 1.0s" can miss that window entirely and wrongly
    report "kill not confirmed" for a cycle that genuinely killed and
    recovered the stream — so "kill confirmed" here is: the polled
    recorder's identity differs from the one captured just before firing
    (proof a rebuild/kill occurred), OR any observed stale >=
    ``STALE_LIVE_THRESHOLD_S`` (catches the plain in-place restart path,
    which really does take multiple seconds). See ``_run_cycle``.
  - Poll interval is 0.25s (spec suggested ~0.5s) for finer-grained kill
    confirmation and latency measurement — still comfortably inside the
    ~15s per-cycle bound.
  - Each cycle also records which recovery path fired (plain restart vs.
    topology-refresh rebuild), inferred from the app's own log lines. This
    is reported evidence, not part of pass/fail.
  - TWO SCENARIOS, not one (added after the first hardware run — a real
    finding, not a spec nit). Scenario A ("natural") ran the storm
    unmodified and reported PASS on 5/5 cycles — but the per-cycle
    ``path=`` diagnosis showed ``topology-rebuild`` on EVERY cycle,
    ``plain-restart`` on NONE. Reason: ``create_mic_tap_aggregate()``
    always changes the live CoreAudio device count (it adds a private
    aggregate), so ``_check_device_loss`` (app.py:1202) always takes the
    ``_sync_audio_devices_if_stale()`` branch FIRST and returns before
    ever reaching ``self._audio_recorder.restart_stream()`` at app.py:1330
    — the exact call this harness is nominally named for and that
    ``repro_25_raw_mic_dies_on_aec_tier2_reinit.py`` Phase E proved once by
    hand. A harness that always exercises the topology-rebuild path and
    never the plain-restart path would report "the watchdog recovers
    reliably" while leaving the OTHER recovery path — the one that saves a
    kill with no net device-count delta (e.g. an AEC tier-2 rebuild that
    creates and destroys its own aggregate within one tick) — completely
    untested. So: Scenario A is the natural/unmodified storm (whichever
    path the app picks). Scenario B stubs
    ``app._sync_audio_devices_if_stale = lambda *a, **k: False`` right
    before its storm loop, forcing every tick to fall through to the plain
    ``stale >= _DEVICE_LOSS_THRESHOLD -> restart_stream()`` branch — the
    kill itself is still the real ``create_mic_tap_aggregate()`` reinit,
    only the RECOVERY path is constrained. Both scenarios run in the same
    ``run_test()`` session, back to back, each with its own SUMMARY block
    and its own pass/fail; the script's overall exit code is nonzero if
    EITHER scenario fails.

Diagnostic, not a test: uses ``sys.exit`` for the verdict, never asserts.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import statistics
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow.app import ScarecrowApp
from scarecrow.audio_tap import create_mic_tap_aggregate, destroy_mic_tap_aggregate
from scarecrow.transcriber import Transcriber

if TYPE_CHECKING:
    from scarecrow.audio_tap import MicTapHandle
    from scarecrow.recorder import AudioRecorder

_SCRATCH = Path(__file__).resolve().parent.parent / ".logs"

# --- timing constants (top-of-file, per spec) -------------------------------
N_CYCLES = 5
CYCLE_RECOVERY_TIMEOUT_S = 15.0  # bound on kill-confirm + recovery per cycle
POLL_INTERVAL_S = 0.25  # see module docstring's "deviations" for rationale
STABILIZE_TIMEOUT_S = 15.0  # bound on initial AEC-off startup stabilization
COLD_START_GRACE_ELAPSED_S = 11  # _check_device_loss widens threshold below _elapsed=10
STALE_LIVE_THRESHOLD_S = 1.0  # matches _raw_live's definition of "live"
SETTLE_CONSECUTIVE_SAMPLES = 2  # consecutive live samples required to call it settled
INTER_CYCLE_SETTLE_TIMEOUT_S = 15.0  # bound on settling back to live between cycles
INTER_CYCLE_PAUSE_S = 2.0  # extra breathing room after settling, before the next fire


def _raw_live(rec: AudioRecorder | None) -> bool:
    return rec is not None and rec.seconds_since_last_callback < STALE_LIVE_THRESHOLD_S


def _raw_stale(rec: AudioRecorder | None) -> float:
    return rec.seconds_since_last_callback if rec is not None else float("inf")


def _live_ca_device_count() -> int | None:
    """Best-effort live CoreAudio device count, for path-diagnosis only."""
    try:
        from scarecrow import _coreaudio

        return len(_coreaudio.list_device_ids())
    except Exception:
        return None


class _AggregateUnavailableError(RuntimeError):
    """create_mic_tap_aggregate() returned None — TCC/aggregate unavailable."""


class _LogCapture(logging.Handler):
    """Captures scarecrow.* log records so cycles can report which recovery
    path the app's own watchdog actually took (plain restart vs. the
    heavier device-topology rebuild) — see module docstring."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.records: list[tuple[float, str, str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(
            (time.monotonic(), record.levelname, record.name, record.getMessage())
        )

    def since(self, t0: float) -> list[tuple[float, str, str, str]]:
        return [r for r in self.records if r[0] >= t0]


@dataclasses.dataclass
class CycleResult:
    index: int
    killed_confirmed: bool
    recovered: bool
    recovery_latency_s: float | None
    path: str
    ca_count_before: int | None
    ca_count_after: int | None
    recovered_has_callback: bool | None  # see docstring caveat in _run_cycle
    # #34 fast-detect verification: did AudioRecorder.is_stream_dead actually
    # trip? A fix whose trigger never fires is a silent no-op -- see
    # _print_summary's hard gate on is_stream_dead_at_kill.
    is_stream_dead_at_kill: bool
    is_stream_dead_post_recovery: bool | None  # None if this cycle never recovered


async def _wait_for_stabilization(app: ScarecrowApp, pilot) -> bool:
    """Milestone 1: wait until raw is live AND app._elapsed >= 11, for a
    couple consecutive samples (cold-start grace, app.py:1300)."""
    print(
        f"waiting for AEC-off raw mic to stabilize (elapsed>="
        f"{COLD_START_GRACE_ELAPSED_S}s, raw live for "
        f"{SETTLE_CONSECUTIVE_SAMPLES} consecutive samples, bound "
        f"{STABILIZE_TIMEOUT_S:.0f}s)..."
    )
    t_start = time.monotonic()
    consecutive = 0
    while time.monotonic() - t_start < STABILIZE_TIMEOUT_S:
        await pilot.pause()
        await asyncio.sleep(POLL_INTERVAL_S)
        rec = app._audio_recorder
        elapsed = app._elapsed
        live = _raw_live(rec)
        if elapsed >= COLD_START_GRACE_ELAPSED_S and live:
            consecutive += 1
            if consecutive >= SETTLE_CONSECUTIVE_SAMPLES:
                return True
        else:
            consecutive = 0
    return False


async def _settle_between_cycles(app: ScarecrowApp, pilot) -> None:
    """Between storm iterations: let raw settle back to live (and any
    off-loop rebuild finish) before firing the next kill."""
    t_start = time.monotonic()
    consecutive = 0
    settled = False
    while time.monotonic() - t_start < INTER_CYCLE_SETTLE_TIMEOUT_S:
        await pilot.pause()
        await asyncio.sleep(POLL_INTERVAL_S)
        rec = app._audio_recorder
        if _raw_live(rec) and not app._rotation_pending:
            consecutive += 1
            if consecutive >= SETTLE_CONSECUTIVE_SAMPLES:
                settled = True
                break
        else:
            consecutive = 0
    if not settled:
        print(
            "    WARNING: raw did not settle live between cycles within "
            f"{INTER_CYCLE_SETTLE_TIMEOUT_S:.0f}s — proceeding to next cycle anyway"
        )
    await asyncio.sleep(INTER_CYCLE_PAUSE_S)


async def _run_cycle(
    app: ScarecrowApp,
    pilot,
    index: int,
    log_capture: _LogCapture,
    handles: list[MicTapHandle],
) -> CycleResult:
    """Milestones 2+3: fire one reinit-storm cycle and grade it.

    "Killed confirmed" is now graded PRIMARILY on (c) the #34 fast-detect
    probe itself: ``AudioRecorder.is_stream_dead``, read on the PRE-FIRE
    recorder reference synchronously, immediately after
    ``create_mic_tap_aggregate()`` returns and BEFORE the first ``await`` in
    this coroutine. That ordering matters post-fix: the reinit kill is
    synchronous, so the pointer is already invalid the instant
    ``create_mic_tap_aggregate()`` returns, but recovery can now complete
    within a single ~1s watchdog tick. Scenario B's plain ``restart_stream()``
    mutates the SAME recorder object in place, so probing this reference
    AFTER an ``await`` risks reading it post-recovery (pointer already
    fixed) and wrongly concluding the probe never tripped -- silently
    defeating the "did the fix's own trigger actually fire" check this
    harness exists to run. Fold it in up front as (c) so a fast, same-object
    recovery can't produce a false "kill not confirmed" verdict.

    (a) the polled recorder's identity differing from the one captured just
    before firing — proof a device-topology rebuild replaced it, which only
    happens because the old stream died — and (b) any observed non-live
    sample (stale >= ``STALE_LIVE_THRESHOLD_S``), which catches the plain
    in-place ``restart_stream()`` path when it's slow enough for the 0.25s
    poll to observe, remain as fallbacks in case (c) itself ever reads False
    despite a real kill (see the hard gate on ``is_stream_dead_at_kill`` in
    ``_print_summary`` for the case where (c) is False but (a)/(b) fire).
    """
    print(f"\n[cycle {index}/{N_CYCLES}] firing create_mic_tap_aggregate()...")
    ca_before = _live_ca_device_count()
    pre_fire_rec = app._audio_recorder
    pre_fire_id = id(pre_fire_rec)
    t_fire = time.monotonic()
    handle = create_mic_tap_aggregate()
    if handle is None:
        raise _AggregateUnavailableError(
            f"cycle {index}: create_mic_tap_aggregate() returned None "
            "(aggregate/TCC unavailable)"
        )
    handles.append(handle)

    # Authoritative #34 probe -- see docstring above for why this must run
    # synchronously here, before any await.
    is_stream_dead_at_kill = (
        pre_fire_rec.is_stream_dead if pre_fire_rec is not None else False
    )

    killed_confirmed = False
    recovered = False
    recovery_latency: float | None = None
    recovered_has_callback: bool | None = None
    is_stream_dead_post_recovery: bool | None = None

    if is_stream_dead_at_kill:
        killed_confirmed = True
        print("    killed confirmed at t+0.00s via is_stream_dead probe (pre-fire)")

    while True:
        elapsed = time.monotonic() - t_fire
        if elapsed > CYCLE_RECOVERY_TIMEOUT_S:
            break
        await pilot.pause()
        await asyncio.sleep(POLL_INTERVAL_S)
        # Re-read fresh every poll: a topology-rebuild recovery REPLACES
        # app._audio_recorder with a new object, so a cached reference would
        # silently keep polling the dead one forever.
        rec = app._audio_recorder
        live = _raw_live(rec)
        identity_changed = id(rec) != pre_fire_id
        if not killed_confirmed and (identity_changed or not live):
            killed_confirmed = True
            print(
                f"    killed confirmed at t+{elapsed:.2f}s "
                f"(stale={_raw_stale(rec):.2f}s, "
                f"identity_changed={identity_changed})"
            )
        # Recovery requires OBJECTIVE liveness, not the maskable staleness
        # `live`: restart_stream() stamps _last_callback_time fresh (so stale
        # reads ~0 before any real callback) and has_received_callback is a
        # latch that survives the kill -- so `live` alone false-fires on the
        # lingering pre-kill freshness while the stream pointer is still
        # invalid (this is why a naive `live` check reported 0.41s "recoveries"
        # with is_stream_dead still True). Require a valid pointer (not
        # is_stream_dead) AND a genuine post-restart callback
        # (has_received_callback -- restart_stream resets it to False, so True
        # here proves fresh audio actually resumed on this stream instance).
        genuinely_live = (
            rec is not None
            and not rec.is_stream_dead
            and rec.has_received_callback
            and rec.seconds_since_last_callback < STALE_LIVE_THRESHOLD_S
        )
        if killed_confirmed and genuinely_live:
            recovered = True
            recovery_latency = time.monotonic() - t_fire
            recovered_has_callback = (
                rec.has_received_callback if rec is not None else None
            )
            is_stream_dead_post_recovery = (
                rec.is_stream_dead if rec is not None else None
            )
            break

    ca_after = _live_ca_device_count()

    # Path diagnosis from the app's own log lines during this window.
    window = log_capture.since(t_fire)
    saw_topology_log = any("Audio topology changed" in m for *_, m in window)
    saw_fast_detect_log = any("Raw mic stream pointer invalid" in m for *_, m in window)
    saw_restart_log = any(
        "attempting stream restart" in m or "No audio callback for" in m
        for *_, m in window
    )
    if saw_topology_log and (saw_fast_detect_log or saw_restart_log):
        path = "both(topology+restart)"
    elif saw_topology_log:
        path = "topology-rebuild"
    elif saw_fast_detect_log:
        path = "fast-detect-restart"
    elif saw_restart_log:
        path = "plain-restart"
    else:
        path = "unknown/none-logged"

    print(f"    destroying aggregate handle for cycle {index}...")
    with contextlib.suppress(Exception):
        destroy_mic_tap_aggregate(handle)
    handles.remove(handle)

    latency_str = f"{recovery_latency:.2f}s" if recovery_latency is not None else "n/a"
    print(
        f"    [cycle {index}] verdict: killed={'YES' if killed_confirmed else 'NO'} "
        f"recovered={'YES' if recovered else 'NO'} latency={latency_str} "
        f"path={path} ca_devices={ca_before}->{ca_after} "
        f"is_stream_dead(at_kill={is_stream_dead_at_kill}, "
        f"post_recovery={is_stream_dead_post_recovery})"
    )
    if recovered and recovered_has_callback is False:
        print(
            "    CAVEAT: recovery was declared via a freshly-swapped recorder "
            "object whose has_received_callback is still False — "
            "seconds_since_last_callback may be reading the masked 0.0 "
            "sentinel rather than proven live audio flow. Treat this "
            "cycle's latency as a lower bound."
        )
    if killed_confirmed and not is_stream_dead_at_kill:
        print(
            "    NOTE: kill was confirmed via the stale/identity-changed "
            "fallback, NOT the is_stream_dead probe -- the #34 fast-detect "
            "trigger did not fire for this cycle. See _print_summary's "
            "hard gate."
        )

    return CycleResult(
        index=index,
        killed_confirmed=killed_confirmed,
        recovered=recovered,
        recovery_latency_s=recovery_latency,
        path=path,
        ca_count_before=ca_before,
        ca_count_after=ca_after,
        recovered_has_callback=recovered_has_callback,
        is_stream_dead_at_kill=is_stream_dead_at_kill,
        is_stream_dead_post_recovery=is_stream_dead_post_recovery,
    )


async def _run_storm(
    app: ScarecrowApp,
    pilot,
    label: str,
    log_capture: _LogCapture,
    handles: list[MicTapHandle],
) -> list[CycleResult]:
    """Run N_CYCLES reinit-storm cycles under the given scenario label and
    return their results. Settles between cycles but not after the last one
    (the caller settles/transitions as needed)."""
    print(f"\n{'#' * 70}\nSCENARIO {label}: storming {N_CYCLES} cycles\n{'#' * 70}")
    results: list[CycleResult] = []
    for i in range(1, N_CYCLES + 1):
        result = await _run_cycle(app, pilot, i, log_capture, handles)
        results.append(result)
        if i < N_CYCLES:
            await _settle_between_cycles(app, pilot)
    return results


def _print_summary(results: list[CycleResult], label: str) -> int:
    print("\n" + "=" * 70)
    print(f"SUMMARY — SCENARIO {label}")
    print("=" * 70)

    for r in results:
        latency_str = (
            f"{r.recovery_latency_s:.2f}s"
            if r.recovery_latency_s is not None
            else "n/a"
        )
        print(
            f"  cycle {r.index}: killed={'YES' if r.killed_confirmed else 'NO'} "
            f"recovered={'YES' if r.recovered else 'NO'} latency={latency_str} "
            f"path={r.path} is_stream_dead(at_kill={r.is_stream_dead_at_kill}, "
            f"post_recovery={r.is_stream_dead_post_recovery})"
        )

    n_cycles = len(results)
    n_killed = sum(r.killed_confirmed for r in results)
    n_recovered = sum(r.recovered for r in results)
    n_permanent_death = sum(
        1 for r in results if r.killed_confirmed and not r.recovered
    )
    n_kill_not_confirmed = sum(1 for r in results if not r.killed_confirmed)
    latencies = [
        r.recovery_latency_s for r in results if r.recovery_latency_s is not None
    ]

    # #34 fast-detect verification (critical): every CONFIRMED kill must have
    # tripped the is_stream_dead probe itself, not just the stale/identity
    # fallback -- a fix whose own trigger never fires is a silent no-op.
    n_probe_not_tripped = sum(
        1 for r in results if r.killed_confirmed and not r.is_stream_dead_at_kill
    )
    # Post-recovery is_stream_dead should be False (healthy recovered stream,
    # no restart-loop) -- reported, not gated (per spec).
    n_still_dead_after_recovery = sum(
        1 for r in results if r.recovered and r.is_stream_dead_post_recovery
    )

    print(
        f"\n  cycles: {n_cycles}   kills confirmed: {n_killed}/{n_cycles}   "
        f"recoveries: {n_recovered}/{n_cycles}   "
        f"permanent deaths: {n_permanent_death}   "
        f"kill-not-confirmed: {n_kill_not_confirmed}   "
        f"is_stream_dead probe tripped: {n_killed - n_probe_not_tripped}/{n_killed}"
    )
    if latencies:
        print(
            f"  recovery latency (s): min={min(latencies):.2f} "
            f"mean={statistics.mean(latencies):.2f} max={max(latencies):.2f}"
        )
    else:
        print("  recovery latency (s): n/a (no recoveries observed)")

    if n_probe_not_tripped:
        print(
            f"\n  {'!' * 66}\n"
            f"  FATAL: is_stream_dead did NOT read True at kill-time for "
            f"{n_probe_not_tripped} confirmed kill(s). The #34 fast-detect\n"
            f"  fix's own trigger never fired for those cycles -- a fix "
            f"whose trigger never fires is a silent no-op. See the\n"
            f"  per-cycle 'NOTE: kill was confirmed via the stale/identity-"
            f"changed fallback' lines above.\n"
            f"  {'!' * 66}"
        )
    if n_still_dead_after_recovery:
        print(
            f"  WARNING: is_stream_dead still read True post-recovery for "
            f"{n_still_dead_after_recovery} cycle(s) -- reported per spec, "
            "not gated."
        )

    ok = (
        n_permanent_death == 0
        and n_kill_not_confirmed == 0
        and n_probe_not_tripped == 0
    )
    if ok:
        verdict = (
            "PASS — every cycle killed the raw mic, the is_stream_dead probe "
            "tripped, and the watchdog recovered it"
        )
    else:
        reasons = []
        if n_permanent_death:
            reasons.append(f"{n_permanent_death} permanent death(s)")
        if n_kill_not_confirmed:
            reasons.append(f"{n_kill_not_confirmed} kill-not-confirmed cycle(s)")
        if n_probe_not_tripped:
            reasons.append(
                f"{n_probe_not_tripped} confirmed kill(s) where is_stream_dead "
                "never tripped"
            )
        verdict = "FAIL — " + ", ".join(reasons)
    print(f"\nVERDICT ({label}): {verdict}")
    return 0 if ok else 1


async def main() -> int:
    _SCRATCH.mkdir(exist_ok=True)

    log_capture = _LogCapture()
    scarecrow_logger = logging.getLogger("scarecrow")
    prev_level = scarecrow_logger.level
    scarecrow_logger.setLevel(logging.INFO)
    scarecrow_logger.addHandler(log_capture)

    handles: list[MicTapHandle] = []
    app: ScarecrowApp | None = None
    exit_code = 1
    try:
        print("preparing transcriber...")
        transcriber = Transcriber()
        transcriber.prepare()

        print("constructing ScarecrowApp (AEC off, sys audio off)...")
        app = ScarecrowApp(transcriber=transcriber, sys_audio=False)
        # CRITICAL: AEC OFF. With AEC on, the AEC-init create_mic_tap_aggregate
        # reinit kills the raw stream AT STARTUP (a construction artifact —
        # real __main__ pre-warms the cache; we don't). AEC-off gives a clean
        # raw recorder that starts live and stays live until WE fire the
        # reinit.
        app._aec_enabled = False
        app._preflight_check = lambda: True

        async with app.run_test() as pilot:
            await pilot.pause()

            stabilized = await _wait_for_stabilization(app, pilot)
            if not stabilized:
                print(
                    "\nFATAL: raw mic did not stabilize live within "
                    f"{STABILIZE_TIMEOUT_S:.0f}s of AEC-off startup "
                    f"(elapsed={app._elapsed}, "
                    f"stale={_raw_stale(app._audio_recorder):.2f}s) — "
                    "something is off with AEC-off startup, not the reinit "
                    "storm. Not proceeding."
                )
                return 1
            print(
                f"STABILIZED raw stale={_raw_stale(app._audio_recorder):.2f}s "
                f"elapsed={app._elapsed}"
            )

            # --- Scenario A: natural storm, whichever recovery path the app
            # picks on its own (see module docstring — this measured 100%
            # topology-rebuild on this hardware, never plain-restart).
            results_a = await _run_storm(app, pilot, "A-natural", log_capture, handles)
            await _settle_between_cycles(app, pilot)
            exit_code_a = _print_summary(results_a, "A-natural")

            # --- Scenario B: force the plain restart_stream() path named in
            # the module docstring by disabling the topology-rebuild guard
            # that Scenario A always won the race to. The kill mechanism is
            # unchanged (still a real create_mic_tap_aggregate() reinit);
            # only the app's choice of recovery branch is constrained.
            print(
                "\nstubbing app._sync_audio_devices_if_stale -> False for "
                "Scenario B (forces the plain restart_stream() path)..."
            )
            app._sync_audio_devices_if_stale = lambda *a, **k: False  # type: ignore[method-assign]
            results_b = await _run_storm(
                app, pilot, "B-forced-restart_stream", log_capture, handles
            )
            exit_code_b = _print_summary(results_b, "B-forced-restart_stream")

            exit_code = 0 if (exit_code_a == 0 and exit_code_b == 0) else 1
            overall = (
                "PASS — both scenarios recovered every cycle"
                if exit_code == 0
                else "FAIL — see per-scenario VERDICT lines above"
            )
            print(f"\nOVERALL VERDICT: {overall}")
    except _AggregateUnavailableError as exc:
        print(f"\nFATAL: {exc}")
        exit_code = 1
    finally:
        if app is not None and app._audio_recorder is not None:
            with contextlib.suppress(Exception):
                app._audio_recorder.stop()
        for h in handles:
            with contextlib.suppress(Exception):
                destroy_mic_tap_aggregate(h)
        scarecrow_logger.removeHandler(log_capture)
        scarecrow_logger.setLevel(prev_level)

    return exit_code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
