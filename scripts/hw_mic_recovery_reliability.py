"""Opt-in real-hardware raw-mic recovery diagnostic (#25 / #34).

Drives the actual native owner poll thread and runtime lifecycle through two
five-cycle storms: natural topology recovery, then forced raw stream restart.
Each cycle probes the pre-fire recorder before yielding, retains identity and
staleness fallbacks, and requires a valid pointer plus genuine fresh callbacks.
Latency and native runtime-event path evidence are measured, never simulated.
Not a synthetic gate; running this opens a microphone and CoreAudio aggregates.
"""

from __future__ import annotations

import asyncio
import dataclasses
import statistics
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow.audio_tap import create_mic_tap_aggregate, destroy_mic_tap_aggregate
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_factories import CaptureFactories
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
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
COLD_START_GRACE_ELAPSED_S = 11  # retain original stabilization measurement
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


@dataclasses.dataclass
class CycleResult:
    index: int
    killed_confirmed: bool
    recovered: bool
    recovery_latency_s: float | None
    path: str
    ca_count_before: int | None
    ca_count_after: int | None
    # #34 fast-detect verification: did AudioRecorder.is_stream_dead actually
    # trip? A fix whose trigger never fires is a silent no-op -- see
    # _print_summary's hard gate on is_stream_dead_at_kill.
    is_stream_dead_at_kill: bool
    is_stream_dead_post_recovery: bool | None  # None if this cycle never recovered


async def _wait_for_stabilization(
    owner: HeadlessCaptureExecutor, runtime: RuntimeCoordinator
) -> bool:
    """Milestone 1: wait until raw is live AND owner.elapsed >= 11, for a
    couple consecutive samples after native warm-up."""
    print(
        f"waiting for AEC-off raw mic to stabilize (elapsed>="
        f"{COLD_START_GRACE_ELAPSED_S}s, raw live for "
        f"{SETTLE_CONSECUTIVE_SAMPLES} consecutive samples, bound "
        f"{STABILIZE_TIMEOUT_S:.0f}s)..."
    )
    t_start = time.monotonic()
    consecutive = 0
    while time.monotonic() - t_start < STABILIZE_TIMEOUT_S:
        await asyncio.sleep(POLL_INTERVAL_S)
        rec = owner.audio_recorder
        elapsed = owner.elapsed
        live = _raw_live(rec)
        if elapsed >= COLD_START_GRACE_ELAPSED_S and live:
            consecutive += 1
            if consecutive >= SETTLE_CONSECUTIVE_SAMPLES:
                return True
        else:
            consecutive = 0
    return False


async def _settle_between_cycles(
    owner: HeadlessCaptureExecutor, runtime: RuntimeCoordinator
) -> None:
    """Between storm iterations: let raw settle back to live (and any
    off-loop rebuild finish) before firing the next kill."""
    t_start = time.monotonic()
    consecutive = 0
    settled = False
    while time.monotonic() - t_start < INTER_CYCLE_SETTLE_TIMEOUT_S:
        await asyncio.sleep(POLL_INTERVAL_S)
        rec = owner.audio_recorder
        if _raw_live(rec) and runtime.lifecycle.active is None:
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
    owner: HeadlessCaptureExecutor,
    runtime: RuntimeCoordinator,
    index: int,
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
    pre_fire_rec = owner.audio_recorder
    pre_fire_id = id(pre_fire_rec)
    runtime.drain_events()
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
    is_stream_dead_post_recovery: bool | None = None

    if is_stream_dead_at_kill:
        killed_confirmed = True
        print("    killed confirmed at t+0.00s via is_stream_dead probe (pre-fire)")

    while True:
        elapsed = time.monotonic() - t_fire
        if elapsed > CYCLE_RECOVERY_TIMEOUT_S:
            break
        await asyncio.sleep(POLL_INTERVAL_S)
        # Re-read fresh every poll: a topology-rebuild recovery REPLACES
        # owner.audio_recorder with a new object, so a cached reference would
        # silently keep polling the dead one forever.
        rec = owner.audio_recorder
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
            is_stream_dead_post_recovery = (
                rec.is_stream_dead if rec is not None else None
            )
            break

    ca_after = _live_ca_device_count()

    # Path diagnosis from actual native runtime events during this cycle.
    window = [event.payload.get("message", "") for event in runtime.drain_events()]
    saw_topology_log = any("Audio topology changed" in m for m in window)
    saw_fast_detect_log = any(
        "Mic reconnecting: invalid stream pointer" in m for m in window
    )
    saw_restart_log = any("Mic reconnecting:" in m for m in window)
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
        is_stream_dead_at_kill=is_stream_dead_at_kill,
        is_stream_dead_post_recovery=is_stream_dead_post_recovery,
    )


async def _run_storm(
    owner: HeadlessCaptureExecutor,
    runtime: RuntimeCoordinator,
    label: str,
    handles: list[MicTapHandle],
) -> list[CycleResult]:
    """Run N_CYCLES reinit-storm cycles under the given scenario label and
    return their results. Settles between cycles but not after the last one
    (the caller settles/transitions as needed)."""
    print(f"\n{'#' * 70}\nSCENARIO {label}: storming {N_CYCLES} cycles\n{'#' * 70}")
    results: list[CycleResult] = []
    for i in range(1, N_CYCLES + 1):
        result = await _run_cycle(owner, runtime, i, handles)
        results.append(result)
        if i < N_CYCLES:
            await _settle_between_cycles(owner, runtime)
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
    handles: list[MicTapHandle] = []
    owner = None
    runtime = None
    transcriber = None
    exit_code = 1
    try:
        print("preparing transcriber...")
        transcriber = Transcriber()
        transcriber.prepare()
        cfg = Config(DEFAULT_RECORDINGS_DIR=_SCRATCH / "hw_mic_recovery_recordings")
        factories = dataclasses.replace(
            CaptureFactories.defaults(),
            aggregate_factory=lambda: None,
            aec_factory=lambda **_kwargs: None,
        )
        print("constructing native capture owner (AEC off, sys audio off)...")
        owner = HeadlessCaptureExecutor(
            cfg=cfg, transcriber=transcriber, sys_audio=False, factories=factories
        )
        runtime = RuntimeCoordinator(
            capture=owner, recordings_root=cfg.DEFAULT_RECORDINGS_DIR
        )
        response = await asyncio.to_thread(
            runtime.dispatch, RuntimeCommand(CommandName.START, "hw-start", {})
        )
        if not response.ok:
            raise RuntimeError(f"Native start failed: {response.error}")
        if not await _wait_for_stabilization(owner, runtime):
            raise RuntimeError(
                f"Raw mic did not stabilize within {STABILIZE_TIMEOUT_S:.0f}s "
                f"(elapsed={owner.elapsed}, "
                f"stale={_raw_stale(owner.audio_recorder):.2f}s)"
            )
        exit_code = await _run_scenarios(owner, runtime, handles)
    except Exception as exc:
        print(f"FATAL: {exc}")
        exit_code = 1
    finally:
        if runtime is not None:
            try:
                await _close_native_capture(owner, runtime)
            except Exception as exc:
                print(f"FATAL: native cleanup failed; retained resources: {exc}")
                exit_code = 1
        for handle in list(handles):
            try:
                destroy_mic_tap_aggregate(handle)
            except Exception as exc:
                print(f"FATAL: aggregate cleanup failed; handle retained: {exc}")
                exit_code = 1
            else:
                handles.remove(handle)
        if transcriber is not None:
            transcriber.shutdown()
    return exit_code


async def _run_scenarios(owner, runtime, handles) -> int:
    results_a = await _run_storm(owner, runtime, "A-natural", handles)
    await _settle_between_cycles(owner, runtime)
    exit_code_a = _print_summary(results_a, "A-natural")
    original = owner.sync_audio_devices_if_stale
    print("Disabling topology refresh for Scenario B; physical kill unchanged...")
    owner.sync_audio_devices_if_stale = lambda: False
    try:
        results_b = await _run_storm(owner, runtime, "B-forced-restart_stream", handles)
    finally:
        owner.sync_audio_devices_if_stale = original
    exit_code_b = _print_summary(results_b, "B-forced-restart_stream")
    exit_code = 0 if exit_code_a == exit_code_b == 0 else 1
    print(f"OVERALL VERDICT: {'PASS' if exit_code == 0 else 'FAIL'}")
    return exit_code


async def _close_native_capture(owner, runtime) -> None:
    response = await asyncio.to_thread(
        runtime.dispatch, RuntimeCommand(CommandName.STOP, "hw-stop", {})
    )
    try:
        if not response.ok:
            raise RuntimeError(f"Native stop failed: {response.error}")
        if owner.resource_snapshot.state.value != "closed":
            raise RuntimeError("Native capture closure remains unproven")
    finally:
        await asyncio.to_thread(runtime.shutdown)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
