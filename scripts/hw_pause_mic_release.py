#!/usr/bin/env python3
"""Opt-in hardware check that Pause releases the mic and Resume brings audio back.

Driven through the real capture owner (HeadlessCaptureExecutor) and RuntimeCoordinator
with system audio on. Cycles pause and resume to verify that:
1. Microphone input is released by this process (or device) within 2 s of pausing.
2. Resume delivers callbacks with non-zero microphone samples within 2 s.
3. System audio peak during tone playback is non-zero in the first 1 s post-resume.
4. STT source routing is back on the echo-cancelled mic within 1 s of Resume.
5. A Resume with nothing playing runs on the raw microphone with no
   echo-cancellation alarm, and returns to the echo-cancelled mic when audio starts.
6. The mic and system archives stay correctly placed on the shared timeline.
7. CoreAudio device topology does not leak devices across the run.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import logging.handlers
import os
import shutil
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scarecrow import _coreaudio, devices  # noqa: E402
from scarecrow.capture_executor import HeadlessCaptureExecutor  # noqa: E402
from scarecrow.capture_executor.capture_health import (  # noqa: E402
    default_health_path,
)
from scarecrow.config import Config  # noqa: E402
from scarecrow.native_runtime import RuntimeCoordinator  # noqa: E402
from scarecrow.runtime_protocol import (  # noqa: E402
    CommandName,
    EventName,
    RuntimeCommand,
)
from scarecrow.session.active_marker import session_is_live  # noqa: E402
from scarecrow.transcriber import Transcriber  # noqa: E402
from scripts._hw_pause_mic_checks import (  # noqa: E402
    AEC_ALARMS,
    PROP_DEVICE_IS_RUNNING_SOMEWHERE,
    QUIET_SETTLE_S,
    QUIET_TAP_ERROR,
    SYSTEM_PEAK_WINDOW_S,
    CallbackMonitor,
    TonePlayer,
    check_archive_alignment,
    check_mic_running,
    generate_tone_file,
    run_quiet_resume_phase,
    snapshot_devices,
)

LOGS_DIR = PROJECT_ROOT / ".logs"

STALE_HEALTH_SECONDS: float = 15.0
RELEASE_TIMEOUT_S: float = 2.0
RESUME_TIMEOUT_S: float = 2.0
STT_KIND_SAMPLE_INTERVAL_S: float = 0.02


def configure_logging(log_dir: Path, debug: bool = False) -> None:
    """Configure rotating file logging under ``log_dir``."""
    log_dir.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if debug else logging.WARNING
    handler = logging.handlers.RotatingFileHandler(
        log_dir / "hw_pause_mic_release.log", maxBytes=2_000_000, backupCount=3
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    )
    handler.setLevel(level)
    root = logging.getLogger()
    root.setLevel(level)
    for old in [
        h for h in root.handlers if isinstance(h, logging.handlers.RotatingFileHandler)
    ]:
        root.removeHandler(old)
        old.close()
    root.addHandler(handler)


def check_live_recording() -> bool:
    """Return True if capture_status logic detects an active recording."""
    path = default_health_path()
    try:
        with path.open("r", encoding="utf-8") as h:
            health = json.load(h)
        stamp = datetime.fromisoformat(str(health["updated_at"]))
        age = (datetime.now(UTC) - stamp).total_seconds()
        sdir = health.get("session_dir")
        return bool(
            health.get("state") != "idle"
            and age <= STALE_HEALTH_SECONDS
            and sdir
            and session_is_live(Path(sdir))
        )
    except Exception:
        return False


def check_mic_running_before_start(mic_uid: str) -> bool:
    """Check if the selected microphone device is already running somewhere."""
    try:
        dev_id = next(
            _coreaudio.devices_with_string_property(
                _coreaudio.PROP_DEVICE_UID, mic_uid
            ),
            None,
        )
        return bool(
            dev_id is not None
            and _coreaudio.get_uint32_property(dev_id, PROP_DEVICE_IS_RUNNING_SOMEWHERE)
        )
    except Exception:
        return False


async def run_single_cycle(
    owner: HeadlessCaptureExecutor,
    runtime: RuntimeCoordinator,
    monitor: CallbackMonitor,
    tone_player: TonePlayer,
    cycle_index: int,
    pause_duration_s: float,
    tone_playing: bool,
    mic_uid: str,
    quiet_hold_s: float = 0.0,
) -> tuple[dict[str, Any], bool]:
    """Execute one pause-and-resume cycle and record metrics."""
    failure_reasons: list[str] = []
    if tone_playing:
        tone_player.start()
    else:
        tone_player.stop()
        await asyncio.sleep(QUIET_SETTLE_S)

    current_aec = owner.aec_capture
    aec_changed = False
    if current_aec is not monitor.aec and current_aec is not None:
        aec_changed = True
        monitor.update_capture(current_aec)

    pid = os.getpid()
    proc_obj = _coreaudio.translate_pid_to_audio_object(pid)
    mic_dev_id = next(
        _coreaudio.devices_with_string_property(_coreaudio.PROP_DEVICE_UID, mic_uid),
        None,
    )
    pre_pause_stt_kind = getattr(owner, "_stt_source_kind", None)
    aec_before = owner.aec_capture
    stream_before = getattr(aec_before, "_stream", None)
    aggregate_before = getattr(aec_before, "aggregate_uid", None)
    running_before, _own, _dev, _attr = check_mic_running(proc_obj, mic_dev_id)
    if running_before is not True:
        failure_reasons.append(
            "Mic input was not readable as running before Pause "
            f"(read: {running_before})"
        )

    # 1. Pause command
    t_pause = time.monotonic()
    pause_resp = await asyncio.to_thread(
        runtime.dispatch,
        RuntimeCommand(CommandName.PAUSE, f"pause-{cycle_index}", {}),
    )
    if not pause_resp.ok:
        failure_reasons.append(f"Pause dispatch failed: {pause_resp.error}")

    mic_release_s: float | None = None
    used_device_attr = False
    while time.monotonic() - t_pause < RELEASE_TIMEOUT_S:
        is_running, _own, _dev, attr = check_mic_running(proc_obj, mic_dev_id)
        if attr == "device":
            used_device_attr = True
        if is_running is False:
            mic_release_s = time.monotonic() - t_pause
            break
        await asyncio.sleep(0.01)

    if mic_release_s is None:
        failure_reasons.append(f"Mic not released within {RELEASE_TIMEOUT_S:.1f}s")

    # Input must stay released for the whole pause, measured from the first
    # confirmed release, and must still read released right before Resume.
    hold_start = t_pause if mic_release_s is None else t_pause + mic_release_s
    held_samples = 0
    reacquired_samples = 0
    while True:
        still_running, _own, _dev, attr = check_mic_running(proc_obj, mic_dev_id)
        if attr == "device":
            used_device_attr = True
        held_samples += 1
        if still_running is not False:
            reacquired_samples += 1
        if time.monotonic() - hold_start >= pause_duration_s:
            break
        await asyncio.sleep(0.1)
    final_running, own_in, dev_run, final_attr = check_mic_running(proc_obj, mic_dev_id)
    if final_attr == "device":
        used_device_attr = True
    if final_running is not False:
        reacquired_samples += 1
    if mic_release_s is not None and reacquired_samples:
        failure_reasons.append(
            f"Mic input ran again or was unreadable during Pause "
            f"({reacquired_samples} of {held_samples + 1} samples)"
        )

    # 2. Resume command
    t_resume = time.monotonic()
    monitor.arm(t_resume)
    resume_resp = await asyncio.to_thread(
        runtime.dispatch,
        RuntimeCommand(CommandName.RESUME, f"resume-{cycle_index}", {}),
    )
    if not resume_resp.ok:
        failure_reasons.append(f"Resume dispatch failed: {resume_resp.error}")

    stt_kinds: list[str | None] = []
    quiet: dict[str, Any] = {}
    if tone_playing:
        t_sample_start = time.monotonic()
        while time.monotonic() - t_sample_start < SYSTEM_PEAK_WINDOW_S:
            stt_kinds.append(getattr(owner, "_stt_source_kind", None))
            await asyncio.sleep(STT_KIND_SAMPLE_INTERVAL_S)

        while time.monotonic() - t_resume < RESUME_TIMEOUT_S:
            with monitor.lock:
                if monitor.first_nonzero_mic_time is not None:
                    break
            await asyncio.sleep(0.01)

        with monitor.lock:
            resume_s = (
                monitor.first_nonzero_mic_time - t_resume
                if monitor.first_nonzero_mic_time
                else None
            )
            system_peak = monitor.system_peak
            mic_peak = monitor.mic_peak
            callbacks_after_resume = monitor.callbacks_after_resume
        if resume_s is None or resume_s > RESUME_TIMEOUT_S:
            failure_reasons.append(
                "Resume did not deliver nonzero mic frames within "
                f"{RESUME_TIMEOUT_S:.1f}s"
            )
        if system_peak == 0.0:
            failure_reasons.append("System peak audio after resume is exactly 0.0")
        if pre_pause_stt_kind == "aec" and stt_kinds[-1:] != ["aec"]:
            failure_reasons.append(
                "STT routing was not back on 'aec' within "
                f"{SYSTEM_PEAK_WINDOW_S:.0f}s of Resume"
            )
    else:
        quiet, quiet_failures = await run_quiet_resume_phase(
            owner,
            runtime,
            monitor,
            tone_player,
            t_resume,
            hold_s=quiet_hold_s,
            timeout_s=RESUME_TIMEOUT_S,
        )
        failure_reasons.extend(quiet_failures)
        resume_s = quiet["aec_return_seconds"]
        system_peak = quiet["system_peak_after_tone"]
        mic_peak = quiet["mic_peak_after_tone"]
        callbacks_after_resume = quiet["quiet_callbacks"]
    monitor.disarm()

    aec_after = owner.aec_capture
    same_stream = (
        aec_after is aec_before
        and stream_before is not None
        and getattr(aec_after, "_stream", None) is stream_before
        and getattr(aec_after, "aggregate_uid", None) == aggregate_before
    )
    if not same_stream:
        failure_reasons.append(
            "Capture, stream or aggregate changed across the cycle "
            "(close-and-reopen or replacement)"
        )

    events = runtime.drain_events()
    kw_filter = (
        "audio topology changed",
        "mic reconnecting",
        "recovery",
        "reconnect",
    )
    recovery_events = [
        str(ev.payload.get("message", "") or ev.name)
        for ev in events
        if any(kw in str(ev.payload.get("message", "")).lower() for kw in kw_filter)
    ]
    warning_events = [
        str(ev.payload.get("message", "") or ev.name)
        for ev in events
        if ev.name == EventName.WARNING or "warning" in str(ev.name)
    ]
    error_events = [
        str(ev.payload.get("message", "") or ev.name)
        for ev in events
        if ev.name == EventName.ERROR
    ]
    # A quiet Resume may report the same idle-tap error a quiet Start does.
    unexpected_errors = [
        message
        for message in error_events
        if tone_playing or QUIET_TAP_ERROR not in message
    ]
    alarms = [
        message
        for message in warning_events + error_events
        if any(alarm in message.lower() for alarm in AEC_ALARMS)
    ]
    if unexpected_errors:
        failure_reasons.append(f"Error events: {unexpected_errors}")
    if alarms:
        failure_reasons.append(f"Echo-cancellation alarms: {alarms}")

    return {
        "index": cycle_index,
        "tone_playing": tone_playing,
        "pause_duration_s": pause_duration_s,
        "mic_release_seconds": mic_release_s,
        "own_process_input_running": own_in,
        "device_running_somewhere": dev_run,
        "pause_samples": held_samples,
        "pause_samples_running": reacquired_samples,
        "same_stream_and_aggregate": same_stream,
        "resume_seconds": resume_s,
        "system_peak_after_resume": system_peak,
        "mic_peak_after_resume": mic_peak,
        "callbacks_after_resume": callbacks_after_resume,
        "pre_pause_stt_kind": pre_pause_stt_kind,
        "stt_kinds_after_resume": stt_kinds,
        "recovery_events": recovery_events,
        "warning_events": warning_events,
        "error_events": error_events,
        "quiet": quiet,
        "aec_changed": aec_changed,
        "passed": len(failure_reasons) == 0,
        "failure_reasons": failure_reasons,
    }, used_device_attr


def print_summary(data: dict[str, Any], json_path: Path) -> None:
    """Print readable summary of the test run to stdout."""
    print("\n" + "=" * 70)
    print("HW PAUSE MIC RELEASE SUMMARY")
    print("=" * 70)
    print(f"Attribution mode: {data['attribution']}")
    print(f"Total cycles: {len(data['cycles'])}")
    for c in data["cycles"]:
        idx = c["index"]
        tone = "ON" if c["tone_playing"] else "OFF"
        rel = (
            f"{c['mic_release_seconds']:.2f}s" if c["mic_release_seconds"] else "FAILED"
        )
        res = f"{c['resume_seconds']:.2f}s" if c["resume_seconds"] else "FAILED"
        if c["quiet"]:
            raw = c["quiet"]["raw_first_frame_seconds"]
            res += f" after tone (quiet {c['quiet']['quiet_hold_s']:.0f}s, raw mic "
            res += f"{raw:.2f}s)" if raw is not None else "FAILED)"
        peak = f"{c['system_peak_after_resume']:.3f}"
        verdict = "PASS" if c["passed"] else "FAIL"
        reasons = (
            f" ({', '.join(c['failure_reasons'])})" if c["failure_reasons"] else ""
        )
        print(
            f"  cycle {idx}: tone={tone:<3} release={rel:<7} resume={res:<7} "
            f"sys_peak={peak:<6} verdict={verdict}{reasons}"
        )
    print(f"\nRecovery event count: {data['recovery_event_count']}")
    print(f"Tone cycles not back on aec: {data['raw_routing_cycle_count']}")
    print(f"Archive timeline: {data['archive_alignment']}")
    print(f"Tone cycles with 0.0 sys peak: {data['tone_cycles_with_zero_system_peak']}")
    print(f"Leaked devices: {len(data['leaked_devices'])}")
    print(f"Clean stop: {'YES' if data['clean_stop'] else 'NO'}")
    print(f"\nOVERALL VERDICT: {'PASS' if data['passed'] else 'FAIL'}")
    print(f"Results written to: {json_path}")


def build_parser() -> argparse.ArgumentParser:
    """Construct command-line argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Opt-in hardware check that Pause releases the mic and Resume brings "
            "audio back."
        )
    )
    parser.add_argument(
        "--cycles",
        type=int,
        default=5,
        help="Number of 2s pause cycles with tone playing (default: 5)",
    )
    parser.add_argument(
        "--long-pause",
        type=float,
        default=30.0,
        help="Duration of the long pause in seconds (default: 30)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    return parser


async def main() -> int:
    """Primary asynchronous entry point."""
    args = build_parser().parse_args()
    configure_logging(LOGS_DIR, debug=args.debug)

    # 1. Refusal check
    if check_live_recording():
        print(
            "Refusing to run: a live recording is currently running.",
            file=sys.stderr,
        )
        return 1

    mic_uid = devices.input_device_uid(None) or "BuiltInMicrophoneDevice"
    if check_mic_running_before_start(mic_uid):
        print(
            f"Refusing to run: selected mic ({mic_uid}) is already running somewhere.",
            file=sys.stderr,
        )
        return 1

    devices_before = snapshot_devices()
    scratch_dir = Path(tempfile.mkdtemp(prefix="hw_pause_mic_release_")).resolve()
    tone_path = scratch_dir / "tone.wav"
    generate_tone_file(tone_path)
    tone_player = TonePlayer(tone_path)

    owner: HeadlessCaptureExecutor | None = None
    runtime: RuntimeCoordinator | None = None
    transcriber: Transcriber | None = None
    monitor: CallbackMonitor | None = None
    clean_stop = False
    cycle_results: list[dict[str, Any]] = []
    alignment: dict[str, Any] = {"failures": ["alignment check did not run"]}
    used_device_attr = False

    try:
        # 2. Start recording
        transcriber = Transcriber()
        transcriber.prepare()
        cfg = Config(DEFAULT_RECORDINGS_DIR=scratch_dir / "recordings")
        owner = HeadlessCaptureExecutor(
            cfg=cfg, transcriber=transcriber, sys_audio=True
        )
        runtime = RuntimeCoordinator(
            capture=owner, recordings_root=cfg.DEFAULT_RECORDINGS_DIR
        )

        start_resp = await asyncio.to_thread(
            runtime.dispatch, RuntimeCommand(CommandName.START, "hw-start", {})
        )
        if not start_resp.ok:
            print(f"Native start failed: {start_resp.error}", file=sys.stderr)
            return 1

        aec = None
        t_wait_aec = time.monotonic()
        while time.monotonic() - t_wait_aec < 5.0:
            cand = getattr(owner, "aec_capture", None)
            if (
                cand
                and getattr(cand, "_handle", None)
                and getattr(cand, "_stream", None)
            ):
                aec = cand
                break
            await asyncio.sleep(0.1)

        if aec is None:
            print(
                "Echo-cancelled capture with valid handle and stream not found "
                "before cycle 1.",
                file=sys.stderr,
            )
            return 1

        monitor = CallbackMonitor(aec)

        # 4. Schedule cycles
        specs = [{"pause_s": 2.0, "tone": True} for _ in range(max(1, args.cycles))]
        specs.append({"pause_s": max(0.1, args.long_pause), "tone": True})
        # Two quiet Resumes: one held past every watchdog grace, one short.
        specs.append({"pause_s": 2.0, "tone": False, "quiet_hold_s": 15.0})
        specs.append({"pause_s": 2.0, "tone": False, "quiet_hold_s": 3.0})

        for idx, spec in enumerate(specs, start=1):
            res, dev_attr = await run_single_cycle(
                owner=owner,
                runtime=runtime,
                monitor=monitor,
                tone_player=tone_player,
                cycle_index=idx,
                pause_duration_s=spec["pause_s"],
                tone_playing=spec["tone"],
                mic_uid=mic_uid,
                quiet_hold_s=spec.get("quiet_hold_s", 0.0),
            )
            cycle_results.append(res)
            if dev_attr:
                used_device_attr = True

        # 6. Post-cycles: final pause and stop while paused
        print("\n[post-cycles] Final pause...")
        pause_resp = await asyncio.to_thread(
            runtime.dispatch, RuntimeCommand(CommandName.PAUSE, "post-pause", {})
        )
        print("[post-cycles] Stopping while paused...")
        stop_resp = await asyncio.to_thread(
            runtime.dispatch, RuntimeCommand(CommandName.STOP, "post-stop", {})
        )
        if (
            pause_resp.ok
            and stop_resp.ok
            and getattr(owner.resource_snapshot.state, "value", None) == "closed"
        ):
            clean_stop = True
        alignment = check_archive_alignment(
            cfg.DEFAULT_RECORDINGS_DIR,
            [
                (c["quiet"]["resume_ns"], c["quiet"]["tone_ns"])
                for c in cycle_results
                if c["quiet"]
                and c["quiet"]["quiet_hold_s"] >= 2.0
                and not c["quiet"]["quiet_callbacks"]
            ],
        )

    except Exception as exc:
        print(f"FATAL: Execution failed: {exc}", file=sys.stderr)
        return 1
    finally:
        tone_player.stop()
        if monitor is not None:
            monitor.uninstall()
        if runtime is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(runtime.shutdown)
        if transcriber is not None:
            with contextlib.suppress(Exception):
                transcriber.shutdown()
        if scratch_dir.exists():
            shutil.rmtree(scratch_dir, ignore_errors=True)

    devices_after = snapshot_devices()
    leaked_devices = [
        {"device_id": d, "uid": u}
        for d, u in devices_after.items()
        if d not in devices_before or u != devices_before.get(d)
    ]

    recovery_event_count = sum(len(c["recovery_events"]) for c in cycle_results)
    raw_routing_cycle_count = sum(
        1
        for c in cycle_results
        if c["tone_playing"]
        and c["pre_pause_stt_kind"] == "aec"
        and c["stt_kinds_after_resume"][-1:] != ["aec"]
    )
    tone_cycles_with_zero_system_peak = sum(
        1
        for c in cycle_results
        if c["tone_playing"] and c["system_peak_after_resume"] == 0.0
    )

    passed = (
        len(cycle_results) > 0
        and all(c["passed"] for c in cycle_results)
        and clean_stop
        and len(leaked_devices) == 0
        and tone_cycles_with_zero_system_peak == 0
        and raw_routing_cycle_count == 0
        and not alignment["failures"]
    )

    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    json_path = LOGS_DIR / f"hw-pause-mic-release-{timestamp}.json"
    result_data = {
        "timestamp": datetime.now(UTC).isoformat(),
        "attribution": "device" if used_device_attr else "process",
        "cycles": cycle_results,
        "recovery_event_count": recovery_event_count,
        "raw_routing_cycle_count": raw_routing_cycle_count,
        "tone_cycles_with_zero_system_peak": tone_cycles_with_zero_system_peak,
        "leaked_devices": leaked_devices,
        "archive_alignment": alignment,
        "clean_stop": clean_stop,
        "passed": passed,
    }

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(result_data, f, indent=2)

    print_summary(result_data, json_path)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
