#!/usr/bin/env python3
"""Live-summary cadence benchmark: which Gemma size can run beside STT?

Replays one stored recording's system-audio track through the real speech
daemon (``Transcriber``), the real ``LiveSpeakerDetector`` (splits on) and the
real ``LiveSummaryScheduler`` with each candidate GGUF, plus a no-summary
baseline, then writes ``results.json`` and selects the largest model that
meets every bar.

Definitions (all wall-clock, time.monotonic / perf_counter):
- refresh latency: scheduler starts a refresh -> sidecar published; an
  abandoned refresh counts at its abandon time (seconds).
- STT lag: moment the audio chunk is complete (replay clock) -> transcript
  result returned by ``transcribe_batch``.
- suspend-to-quiet: SIGSTOP sent -> child process state is "stopped" (polled
  via psutil) PLUS the child's calibrated cost of one in-flight GPU unit for
  the phase it was in (one 64-token ubatch during prompt eval, one decode
  step during generation, 0 while loading). GPU drain cannot be observed from
  outside the process, so that term is a measured upper bound, not a probe.
  ``suspend_to_T_p95_ms`` is the raw SIGSTOP -> "T" part alone.
- arrivals_during: the child's logical phase (load / prompt / generate) at the
  moment each STT chunk is submitted.

Differences from production, forced by measurement: the child is a copy of
``live_summary_child._child_main`` that streams (to mark the prompt ->
generate boundary) and calibrates ubatch/decode cost at load; its ready
message also carries those calibrations.

Usage:
    uv run python benchmarks/live_summary_cadence.py --minutes 10
    uv run python benchmarks/live_summary_cadence.py --check PATH
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from benchmarks._pipeline_qualification.resources import (  # noqa: E402
    Tracker,
    create_bench_child,
    make_signal_fn,
)
from scarecrow.config import Config  # noqa: E402

MODELS_DIR = Path.home() / "models" / "gemma-4-repaired"
# Largest first; selection takes the first that meets every bar.
MODELS = (
    ("gemma-4-26B", "gemma-4-26B_q4_0-it-2026-07-15-repaired.gguf"),
    ("gemma-4-12b", "gemma-4-12b-it-qat-q4_0-2026-07-15-repaired.gguf"),
    ("gemma-4-E4B", "gemma-4-E4B_q4_0-it-2026-07-15-repaired.gguf"),
    ("gemma-4-E2B", "gemma-4-E2B_q4_0-it-2026-07-15-repaired.gguf"),
)
DEFAULT_OUT = PROJECT_ROOT / ".logs" / "live-summary-cadence" / "results.json"
SAMPLE_RATE = 16000
BARS = {"refresh_p95": 20.0, "abandon_rate": 0.10, "stt_lag": 1.10, "quiet_ms": 250.0}
MODEL_FIELDS = (
    "name", "path", "refresh_p50", "refresh_p95", "suspend_to_quiet_p95_ms",
    "abandons", "refreshes", "abandon_rate", "stt_lag_p95", "arrivals_during",
)  # fmt: skip


def pct(values, q) -> float | None:
    """q-th percentile, or None for an empty sample."""
    import numpy as np

    return float(np.percentile(values, q)) if len(values) else None


def meets_bars(model: dict, baseline_lag: float | None) -> dict[str, bool]:
    """Per-bar pass/fail for one model record (missing data fails)."""

    def ok(value, limit) -> bool:
        return value is not None and limit is not None and value <= limit

    base = None if baseline_lag is None else baseline_lag * BARS["stt_lag"]
    return {
        "refresh_p95": ok(model.get("refresh_p95"), BARS["refresh_p95"]),
        "abandon_rate": ok(model.get("abandon_rate"), BARS["abandon_rate"]),
        "stt_lag_p95": ok(model.get("stt_lag_p95"), base),
        "suspend_to_quiet_p95_ms": ok(
            model.get("suspend_to_quiet_p95_ms"), BARS["quiet_ms"]
        ),
    }


def select(models: list[dict], baseline_lag: float | None) -> str | None:
    """Largest model (``MODELS`` order) meeting every bar, else None."""
    by_name = {m["name"]: m for m in models}
    for name, _ in MODELS:
        if name in by_name and all(meets_bars(by_name[name], baseline_lag).values()):
            return name
    return None


def check(path: Path) -> int:
    """--check: exit 0 only for a complete file with a passing, default-matching pick."""
    try:
        data = json.loads(path.read_text())
        base = data["baseline"]["stt_lag_p95"]
        by_name = {m["name"]: m for m in data["models"]}
        problems = [f"missing model {n}" for n, _ in MODELS if n not in by_name]
        for name, record in by_name.items():
            problems += [
                f"{name}: missing {f}" for f in MODEL_FIELDS if record.get(f) is None
            ]
        chosen = by_name.get(data.get("selected"))
        if chosen is None:
            problems.append("no model selected")
        else:
            problems += [
                f"selected {chosen['name']} fails {bar}"
                for bar, passed in meets_bars(chosen, base).items()
                if not passed
            ]
            if Path(chosen["path"]) != Config().LIVE_SUMMARY_GGUF:
                problems.append(
                    f"config default {Config().LIVE_SUMMARY_GGUF} != {chosen['path']}"
                )
    except (OSError, KeyError, ValueError, TypeError) as exc:
        problems = [f"unreadable results: {type(exc).__name__}: {exc}"]
    for problem in problems:
        print(f"CHECK FAIL: {problem}", file=sys.stderr)
    print("CHECK OK" if not problems else f"CHECK FAILED ({len(problems)})")
    return 1 if problems else 0


def synthetic_workload(*, chunks: int = 10, chunk_seconds: float = 6.0) -> dict:
    """Freeze a generated signal workload without reading recordings or models."""
    from benchmarks._pipeline_qualification.manifest import digest, number, require

    require(type(chunks) is int and 1 <= chunks <= 10000, "synthetic chunks")
    require(number(chunk_seconds) and 0 < chunk_seconds <= 60, "chunk seconds")
    body = {
        "generator": "tone-v1",
        "transcript_input": "generated-meeting-v1",
        "chunks": chunks,
        "chunk_seconds": float(chunk_seconds),
        "sample_rate": SAMPLE_RATE,
    }
    return {
        **body,
        "workload_hash": digest(body),
        "completed_work": chunks,
        "summary_coverage_hash": hashlib.sha256(
            ",".join(f"line_{i}" for i in range(1, chunks + 1)).encode()
        ).hexdigest(),
    }


def generated_pcm(workload: dict):
    """Generate the frozen tone locally; this does not construct inference workers."""
    import numpy as np

    count = int(workload["chunks"] * workload["chunk_seconds"] * SAMPLE_RATE)
    return (0.05 * np.sin(2 * np.pi * 220 * np.arange(count) / SAMPLE_RATE)).astype(
        np.float32
    )


def cadence_receipt(
    *,
    workload: dict,
    completed_work: int,
    summary_coverage_hash: str,
    stt_lags: list[float],
    summary_ages: list[float],
    lost_work: int,
) -> dict:
    """Content-free completion and latency definition shared by resource adapters.

    STT lag is chunk-complete to result; summary age is latest completed audio
    boundary minus the audio boundary covered by the published summary.
    """
    from benchmarks._pipeline_qualification.manifest import number, require

    require(type(completed_work) is int and completed_work > 0, "completed work")
    require(type(lost_work) is int and lost_work >= 0, "loss")
    for values in (stt_lags, summary_ages):
        require(
            bool(values) and all(number(v) and v >= 0 for v in values),
            "latency samples",
        )
    return {
        "workload_hash": workload["workload_hash"],
        "completed_work": completed_work,
        "summary_coverage_hash": summary_coverage_hash,
        "lost_work": lost_work,
        "stt_lag_p95_seconds": pct(stt_lags, 95),
        "summary_age_p95_seconds": pct(summary_ages, 95),
    }


class ReplayEvidence:
    """Account actual STT returns and persisted summary coverage independently."""

    def __init__(self, workload: dict | None) -> None:
        self.workload = workload
        self.completed: set[int] = set()
        self.recognized = self.errors = self.publications = 0
        self.lines: dict[str, float] = {}
        self.covered: set[str] = set()
        self.lags: list[float] = []
        self.ages: list[float] = []
        self.lock = threading.RLock()

    def published(self, directory: Path, revision: int, included: set[str]) -> None:
        """Observe only a successfully persisted nonempty, gap-free publication."""
        try:
            data = json.loads((directory / "live_summary.json").read_text())
        except (OSError, ValueError):
            return
        if (
            data.get("revision") != revision
            or data.get("status") != "ok"
            or not data.get("sections")
            or data.get("summary_gaps")
        ):
            return
        with self.lock:
            self.covered = set(included) & self.lines.keys()
            self.publications += 1
            self.age()

    def age(self) -> None:
        """Sample audio-boundary age; missing or noncontiguous coverage is unknown."""
        if self.lines:
            ordered = sorted(self.lines, key=self.lines.get)
            prefix = []
            for entry in ordered:
                if entry not in self.covered:
                    break
                prefix.append(entry)
            self.ages.append(
                max(self.lines.values()) - (self.lines[prefix[-1]] if prefix else 0)
            )

    def receipt(self, expected: int) -> dict:
        """Emit no qualifying receipt for missing STT returns or publication work."""
        with self.lock:
            complete = (
                self.workload is not None
                and expected > 0
                and len(self.completed) == expected
                and not self.errors
                and len(self.lines) == expected
                and self.publications > 0
                and self.covered == self.lines.keys()
                and bool(self.ages)
            )
            cadence = (
                cadence_receipt(
                    workload=self.workload,
                    completed_work=len(self.completed),
                    summary_coverage_hash=hashlib.sha256(
                        ",".join(
                            sorted(self.covered, key=lambda x: int(x.split("_")[1]))
                        ).encode()
                    ).hexdigest(),
                    stt_lags=self.lags,
                    summary_ages=self.ages,
                    lost_work=expected - len(self.completed),
                )
                if complete
                else None
            )
            return {
                "cadence_status": "COMPLETE" if complete else "UNQUALIFIED",
                "cadence_receipt": cadence,
                "stt_completed_chunks": len(self.completed),
                "stt_recognized_chunks": self.recognized,
                "stt_failed_chunks": self.errors,
                "synthetic_input_lines": len(self.lines) if self.workload else 0,
                "published_summary_count": self.publications,
                "published_coverage_count": len(self.covered),
            }


# --------------------------------------------------------------------- child


def build_scheduler_class():
    from scarecrow.live_summary import LiveSummaryScheduler

    class BenchScheduler(LiveSummaryScheduler):
        """Records trigger -> publish/abandon latency per refresh."""

        records: list
        abandon_at: dict

        def _publish_locked(self, sections, stored, status, *, content=True):
            super()._publish_locked(sections, stored, status, content=content)
            if content and self._session_dir is not None:
                self.evidence.published(
                    self._session_dir, self.revision, set(self._included_entries)
                )

        def retain_reset(self, directory):
            """Reset session accounting only after workers stop; retain exact child."""
            self._stop_event.set()
            for handle in (self._thread, self._worker):
                if handle is not None:
                    handle.join(2.0)
                    if handle.is_alive():
                        raise RuntimeError("summary worker did not quiesce")
            with self._lock:
                child, self._child = self._child, None
                paused = getattr(self, "_child_stopped", False)
            if child is not None and paused:
                self._signal_fn(child.pid, signal.SIGCONT)
            try:
                super().begin(directory)
            finally:
                with self._lock:
                    self._child = child
            if child is None or not child.alive():
                raise RuntimeError("retained GGUF child unavailable")

        def _poll_admission(self):
            before = self.abandoned
            super()._poll_admission()
            if self.abandoned > before:
                self.abandon_at[self._generation] = time.monotonic()

        def _execute_refresh(self, generation):
            started, revision = time.monotonic(), self.revision
            super()._execute_refresh(generation)
            if self._stop_event.is_set():
                return  # cut off by teardown: not a finished refresh
            if generation in self.abandon_at:
                self.records.append((self.abandon_at[generation] - started, True))
            elif self.revision > revision:
                self.records.append((time.monotonic() - started, False))

    return BenchScheduler


# -------------------------------------------------------------------- replay


def load_pcm(recording: Path, minutes: float, start_minute: float) -> np.ndarray:
    """First ``minutes`` of the sys track as mono 16 kHz float32 (read-only)."""
    import numpy as np
    import soundfile as sf
    from scipy.signal import resample_poly

    path = recording / "audio_sys.flac"
    rate = sf.info(str(path)).samplerate
    data, _ = sf.read(
        str(path), start=int(start_minute * 60 * rate), frames=int(minutes * 60 * rate),
        dtype="float32", always_2d=True,
    )  # fmt: skip
    divisor = math.gcd(SAMPLE_RATE, rate)
    mono = resample_poly(data.mean(axis=1), SAMPLE_RATE // divisor, rate // divisor)
    return np.ascontiguousarray(mono, dtype=np.float32)


def app_recording() -> bool:
    """True when the Scarecrow Mac app process is running (do not compete)."""
    for argv in (
        ["pgrep", "-x", "ScarecrowMac"],
        ["pgrep", "-f", "ScarecrowMac.app/Contents/MacOS"],
    ):
        if subprocess.run(argv, capture_output=True).returncode == 0:
            return True
    return False


def replay(
    label: str,
    gguf: Path | None,
    pcm: np.ndarray,
    args,
    scratch: Path,
    *,
    measurement=None,
) -> dict:
    """One full replay; ``gguf=None`` is the no-summary baseline."""
    from scarecrow.live_speaker_detection import LiveSpeakerDetector
    from scarecrow.transcriber import Transcriber

    if app_recording():
        raise RuntimeError("ScarecrowMac is running; replay not started")
    if not 0 <= getattr(args, "summary_timeout", 60.0) <= 120:
        raise ValueError("summary timeout must be between 0 and 120 seconds")
    workload = (
        synthetic_workload(
            chunks=len(pcm) // int(args.chunk * SAMPLE_RATE), chunk_seconds=args.chunk
        )
        if getattr(args, "synthetic", False)
        else None
    )
    if measurement is not None:
        if gguf is None or workload is None:
            raise ValueError("measurement requires summary-enabled synthetic replay")
        if Path(gguf).resolve() != measurement.model_path:
            raise ValueError("selected GGUF differs from frozen model path")
        if (
            args.speed != 1.0
            or workload["chunks"] * args.chunk < measurement.warmup_seconds
        ):
            raise ValueError(
                "measurement requires realtime workload of at least warmup duration"
            )
        measurement.preflight(bootstrap=True)
    clock = measurement.clock if measurement else time.monotonic
    sleep = measurement.sleep if measurement else time.sleep
    evidence = ReplayEvidence(workload)
    session = scratch / label
    session.mkdir(parents=True)
    transcript = session / "transcript.jsonl"
    transcript.write_text(json.dumps({"type": "session_start"}) + "\n")
    state = {"lines": 1}
    pending = {}
    write_lock = threading.Lock()
    transcriber = Transcriber(cfg=Config())
    transcriber.preload_batch_model()
    detector = LiveSpeakerDetector(library_loader=lambda: None, split_enabled=True)
    detector.begin(session)
    tracker, to_t, quiet = Tracker(), [], []
    scheduler = retained = None
    if measurement is not None:
        retained = create_bench_child(gguf, tracker)
        try:
            retained.wait_ready(clock=clock)
            measurement.ready(retained)
        except BaseException:
            retained.close()
            detector.end()
            transcriber.shutdown()
            raise
    try:
        if gguf is not None:
            scheduler = build_scheduler_class()(
                gguf_path=gguf, detector=detector, transcriber=transcriber,
                spawn_fn=lambda path: retained or create_bench_child(path, tracker),
                clock=clock,
                signal_fn=make_signal_fn(tracker, to_t, quiet),
            )  # fmt: skip
            scheduler.records, scheduler.abandon_at = [], {}
            scheduler.evidence = evidence
            scheduler.begin(session)
            if retained is not None:
                with scheduler._lock:
                    scheduler._child = retained
    except BaseException:
        if retained is not None:
            retained.close()
        detector.end()
        transcriber.shutdown()
        raise
    arrivals = {"load": 0, "prompt": 0, "generate": 0, "idle": 0}
    chunk = int(args.chunk * SAMPLE_RATE)

    def job(index: int, due: float) -> None:
        audio = pcm[index * chunk : (index + 1) * chunk]
        try:
            result = transcriber.transcribe_batch(
                audio,
                int(index * args.chunk),
                source="sys",
                emit_callback=False,
                with_tokens=True,
            )
        except Exception:
            with evidence.lock:
                evidence.errors += 1
            return
        recognized = bool(result and str(result).strip())
        with evidence.lock:
            evidence.completed.add(index)
            evidence.recognized += int(recognized)
            evidence.lags.append(max(0.0, clock() - due))
        # Injected text is explicit benchmark input, never a speech-recognition claim.
        text = (
            f"Synthetic agenda item {index + 1}. "
            + "The team reviewed progress and agreed to complete the scheduled work. "
            * 8
            if workload
            else str(result)
            if recognized
            else ""
        )
        if not text:
            return
        with write_lock, evidence.lock:
            pending[index] = text
            # Synthetic line order is input order even if STT completes out of order.
            ready = [index] if workload is None else []
            next_index = state["lines"] - 1
            while workload and next_index in pending:
                ready.append(next_index)
                next_index += 1
            for item in ready:
                entry_id = f"line_{state['lines']}"
                state["lines"] += 1
                evidence.lines[entry_id] = (item + 1) * args.chunk
                event = {
                    "type": "transcript",
                    "text": pending.pop(item),
                    "source": "sys",
                    "elapsed": (item + 1) * args.chunk,
                    "benchmark_input": "synthetic" if workload else "recognized_speech",
                }
                with open(transcript, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event) + "\n")
                evidence.age()
        if recognized and workload is None:
            detector.submit(entry_id, "sys", audio, SAMPLE_RATE, words=result.words)

    count = len(pcm) // chunk
    phases = ("warmup", "measured") if measurement else ("measured",)
    boundary = {"measurement_status": "UNQUALIFIED"}
    started = last_print = clock()
    try:
        for phase in phases:
            started = last_print = clock()
            pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stt")
            try:
                for index in range(count):
                    due = started + (index + 1) * args.chunk / args.speed
                    while (now := clock()) < due:
                        if measurement and phase == "measured":
                            measurement.poll()
                        if now - last_print >= 10:
                            last_print = now
                            report_progress(label, now - started, scheduler)
                        sleep(min(1.0, due - now))
                    arrivals[tracker.name] += 1
                    pool.submit(job, index, due)
            finally:
                pool.shutdown(wait=True)
            deadline = clock() + getattr(args, "summary_timeout", 60.0)
            while scheduler is not None and clock() < deadline:
                with evidence.lock:
                    if (
                        evidence.covered == evidence.lines.keys()
                        and evidence.publications
                    ):
                        break
                    evidence.age()
                if measurement and phase == "measured":
                    measurement.poll()
                report_progress(label, clock() - started, scheduler)
                sleep(min(1.0, max(0.0, deadline - clock())))
            if measurement and phase == "warmup":
                # Same complete workload has warmed both backends; never just sleep.
                if evidence.receipt(count)["cadence_status"] != "COMPLETE":
                    raise RuntimeError("warmup transcript/summary incomplete")
                session = scratch / f"{label}-measured"
                session.mkdir()
                transcript = session / "transcript.jsonl"
                transcript.write_text(json.dumps({"type": "session_start"}) + "\n")
                scheduler.retain_reset(session)
                evidence = ReplayEvidence(workload)
                scheduler.evidence = evidence
                scheduler.records, scheduler.abandon_at = [], {}
                state, pending = {"lines": 1}, {}
                arrivals = dict.fromkeys(arrivals, 0)
                to_t.clear()
                quiet.clear()
                if scheduler._child is not retained:
                    raise RuntimeError("GGUF child replaced at measured boundary")
                measurement.begin()
            elif measurement:
                boundary = measurement.finish()
    finally:
        report_progress(label, clock() - started, scheduler)
        if scheduler is not None:
            scheduler.end()
        detector.end()
        transcriber.shutdown()
        if retained is not None and retained.alive():
            retained.close()
    record = {
        "stt_lag_p95": pct(evidence.lags, 95),
        "chunks": count,
        "stt_lag_samples": len(evidence.lags),
        **evidence.receipt(count),
        **(boundary if measurement else {}),
    }
    if scheduler is not None:
        done = scheduler.records
        latencies = [seconds for seconds, _ in done]
        abandons = sum(1 for _, abandoned in done if abandoned)
        record.update(
            refresh_p50=pct(latencies, 50), refresh_p95=pct(latencies, 95),
            suspend_to_quiet_p95_ms=pct(quiet, 95), suspend_to_T_p95_ms=pct(to_t, 95),
            suspends=len(quiet), abandons=abandons, refreshes=len(done),
            abandon_rate=abandons / len(done) if done else None,
            arrivals_during={k: arrivals[k] for k in ("load", "prompt", "generate")},
            arrivals_idle=arrivals["idle"], calibration_ms=[tracker.ubatch_ms, tracker.step_ms],
        )  # fmt: skip
    return record


def report_progress(label: str, elapsed: float, scheduler) -> None:
    done = scheduler.records if scheduler is not None else []
    abandons = sum(1 for _, abandoned in done if abandoned)
    print(
        f"[{label}] t={elapsed:.0f}s refreshes={len(done)} abandons={abandons}",
        file=sys.stderr, flush=True,
    )  # fmt: skip


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", type=Path, help="validate a results.json and exit")
    parser.add_argument("--minutes", type=float, default=10.0)
    parser.add_argument("--start-minute", type=float, default=0.0)
    parser.add_argument("--speed", type=float, default=2.0, help="replay speed factor")
    parser.add_argument(
        "--chunk", type=float, default=6.0, help="seconds per STT chunk"
    )
    parser.add_argument(
        "--recording",
        type=Path,
        help="Recording folder to replay (contains the session audio and transcript).",
    )
    parser.add_argument(
        "--synthetic", action="store_true", help="generated tone workload"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="content-free plan; no inference"
    )
    parser.add_argument("--summary-timeout", type=float, default=60.0)
    parser.add_argument("--models", default=",".join(n for n, _ in MODELS))
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--reuse", action="store_true", help="keep finished runs in --out"
    )
    args = parser.parse_args()
    if args.check:
        return check(args.check)

    if args.recording and args.synthetic:
        parser.error("choose recording or synthetic")
    if not args.recording:
        args.synthetic = True
    if args.minutes <= 0 or args.chunk <= 0 or args.speed <= 0:
        parser.error("minutes, chunk and speed must be positive")
    workload = (
        synthetic_workload(
            chunks=max(1, int(args.minutes * 60 / args.chunk)), chunk_seconds=args.chunk
        )
        if args.synthetic
        else None
    )
    if args.dry_run:
        if workload is None:
            parser.error("dry-run requires synthetic workload")
        print(json.dumps(workload))
        return 0

    previous = {}
    if args.reuse and args.out.exists():
        previous = json.loads(args.out.read_text())
    results = {
        "baseline": previous.get("baseline", {}),
        "models": list(previous.get("models", [])),
        "selected": None,
        "settings": {
            "recording": args.recording.name if args.recording else "generated-tone-v1", "track": "audio_sys.flac (mono, 16 kHz)",
            "minutes": args.minutes, "start_minute": args.start_minute,
            "speed": args.speed, "chunk_seconds": args.chunk,
            "units": "refresh_* seconds; suspend_* ms; stt_lag_p95 seconds",
            "bars": BARS,
        },
    }  # fmt: skip

    def save() -> None:
        base = results["baseline"].get("stt_lag_p95")
        results["selected"] = select(results["models"], base)
        for model in results["models"]:
            model["meets"] = meets_bars(model, base)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(results, indent=2) + "\n")

    scratch = Path(
        subprocess.check_output(
            [str(Path.home() / ".agent/bin/scratch-dir")], text=True
        ).strip()
    )
    pcm = (
        generated_pcm(workload)
        if workload
        else load_pcm(args.recording, args.minutes, args.start_minute)
    )
    print(
        f"loaded {len(pcm) / SAMPLE_RATE / 60:.1f} min of {args.recording.name if args.recording else 'generated-tone-v1'}",
        file=sys.stderr,
    )
    wanted = [m for m in MODELS if m[0] in args.models.split(",")]
    runs = [("baseline", None)] + [(n, MODELS_DIR / f) for n, f in wanted]
    try:
        for label, gguf in runs:
            done = results["baseline"] if gguf is None else next(
                (m for m in results["models"] if m["name"] == label), None
            )  # fmt: skip
            if args.reuse and done:
                continue
            if app_recording():
                print(
                    "ScarecrowMac is running; stopping to avoid competing for the daemon.",
                    file=sys.stderr,
                )
                save()
                return 3
            record = replay(label, gguf, pcm, args, scratch)
            if gguf is None:
                results["baseline"] = record
            else:
                record.update(name=label, path=str(gguf))
                results["models"] = [
                    m for m in results["models"] if m["name"] != label
                ] + [record]
            save()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)  # exact path printed by scratch-dir
    print(
        json.dumps({k: results[k] for k in ("baseline", "selected")}), file=sys.stderr
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
