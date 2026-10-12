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
import json
import math
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scarecrow import live_summary_child as lsc  # noqa: E402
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


# --------------------------------------------------------------------- child


def _bench_child_main(conn, gguf_path: str) -> None:  # pragma: no cover - spawn
    """Copy of the production child that streams and calibrates (see module doc)."""
    os.nice(19)
    import warnings

    warnings.filterwarnings("ignore")
    try:
        from llama_cpp import Llama

        model = Llama(
            model_path=gguf_path, n_ctx=lsc.CHILD_CONTEXT, n_gpu_layers=-1,
            n_threads=lsc.CHILD_THREADS, n_batch=lsc.CHILD_BATCH,
            n_ubatch=lsc.CHILD_UBATCH, flash_attn=True, verbose=False,
        )  # fmt: skip
        tokens = model.tokenize(b"calibration text for a meeting " * 40)[:64]
        ubatch, step = [], []
        for _ in range(3):  # min of 3 discards runs that were SIGSTOPped
            model.reset()
            started = time.perf_counter()
            model.eval(tokens)
            ubatch.append(time.perf_counter() - started)
            started = time.perf_counter()
            model.eval(tokens[:1])
            step.append(time.perf_counter() - started)
        model.reset()
    except Exception as exc:
        conn.send(("error", f"{type(exc).__name__}: {exc}"))
        return
    conn.send(("ready", min(ubatch) * 1000, min(step) * 1000))
    while True:
        try:
            message = conn.recv()
        except (EOFError, OSError):
            return
        if not message or message[0] != "generate":
            return
        try:
            stream = model.create_chat_completion(
                messages=[
                    {"role": "system", "content": message[1]},
                    {"role": "user", "content": message[2]},
                ],
                max_tokens=lsc.CHILD_MAX_TOKENS, temperature=0.0, stream=True,
            )  # fmt: skip
            parts, first = [], True
            for chunk in stream:
                if first:
                    conn.send(("phase", "generate"))
                    first = False
                parts.append(chunk["choices"][0]["delta"].get("content") or "")
            conn.send(("ok", "".join(parts)))
        except Exception as exc:
            conn.send(("error", f"{type(exc).__name__}: {exc}"))


class Tracker:
    """Logical child phase (idle/load/prompt/generate) plus calibration."""

    def __init__(self) -> None:
        self.name, self.ubatch_ms, self.step_ms = "idle", 0.0, 0.0

    def drain_ms(self, phase: str) -> float:
        return {"prompt": self.ubatch_ms, "generate": self.step_ms}.get(phase, 0.0)


class BenchChild(lsc.SpawnedChild):
    """``SpawnedChild`` that tracks phases and consumes the ready message."""

    def __init__(self, gguf_path, tracker: Tracker) -> None:
        ctx = multiprocessing.get_context("spawn")
        self._conn, child_conn = ctx.Pipe()
        self._proc = ctx.Process(
            target=_bench_child_main, args=(child_conn, str(gguf_path)), daemon=True
        )
        self._tracker = tracker
        tracker.name = "load"
        self._proc.start()
        child_conn.close()
        self.pid = int(self._proc.pid)

    def generate(self, system_prompt, user_content, *, timeout):
        deadline = time.monotonic() + timeout
        self._conn.send(("generate", system_prompt, user_content))
        tracker = self._tracker
        while True:
            if not self._conn.poll(max(0.0, deadline - time.monotonic())):
                raise TimeoutError("live summary child did not answer in time")
            message = self._conn.recv()
            if message[0] == "ready":
                tracker.ubatch_ms, tracker.step_ms = message[1], message[2]
                tracker.name = "prompt"  # the pending request starts now
            elif message[0] == "phase":
                tracker.name = message[1]
            elif message[0] == "ok":
                tracker.name = "idle"
                return str(message[1])
            else:
                tracker.name = "idle"
                raise RuntimeError(f"bench child failed: {message[1]}")

    def close(self) -> None:
        self._tracker.name = "idle"
        super().close()


def make_signal_fn(tracker: Tracker, to_t: list, quiet: list):
    """os.kill wrapper timing SIGSTOP -> process state 'stopped'."""
    import psutil

    def watch(pid: int, sent: float, phase: str) -> None:
        deadline = sent + 2.0
        while time.perf_counter() < deadline:
            try:
                if psutil.Process(pid).status() == psutil.STATUS_STOPPED:
                    ms = (time.perf_counter() - sent) * 1000
                    to_t.append(ms)
                    quiet.append(ms + tracker.drain_ms(phase))
                    return
            except psutil.Error:
                return  # child gone (abandoned/killed): not a sample
            time.sleep(0.0002)

    def send(pid: int, sig: int) -> None:
        sent, phase = time.perf_counter(), tracker.name
        os.kill(pid, sig)
        if sig == signal.SIGSTOP:
            threading.Thread(target=watch, args=(pid, sent, phase), daemon=True).start()

    return send


def build_scheduler_class():
    from scarecrow.live_summary import LiveSummaryScheduler

    class BenchScheduler(LiveSummaryScheduler):
        """Records trigger -> publish/abandon latency per refresh."""

        records: list
        abandon_at: dict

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


def replay(label: str, gguf: Path | None, pcm: np.ndarray, args, scratch: Path) -> dict:
    """One full replay; ``gguf=None`` is the no-summary baseline."""
    from scarecrow.live_speaker_detection import LiveSpeakerDetector
    from scarecrow.transcriber import Transcriber

    session = scratch / label
    session.mkdir(parents=True)
    transcript = session / "transcript.jsonl"
    transcript.write_text(json.dumps({"type": "session_start"}) + "\n")
    state = {"lines": 1}
    write_lock = threading.Lock()
    transcriber = Transcriber(cfg=Config())
    transcriber.preload_batch_model()
    detector = LiveSpeakerDetector(library_loader=lambda: None, split_enabled=True)
    detector.begin(session)
    tracker, to_t, quiet = Tracker(), [], []
    scheduler = None
    if gguf is not None:
        scheduler = build_scheduler_class()(
            gguf_path=gguf, detector=detector, transcriber=transcriber,
            spawn_fn=lambda path: BenchChild(path, tracker),
            signal_fn=make_signal_fn(tracker, to_t, quiet),
        )  # fmt: skip
        scheduler.records, scheduler.abandon_at = [], {}
        scheduler.begin(session)
    lags, arrivals = [], {"load": 0, "prompt": 0, "generate": 0, "idle": 0}
    chunk = int(args.chunk * SAMPLE_RATE)

    def job(index: int, due: float) -> None:
        audio = pcm[index * chunk : (index + 1) * chunk]
        result = transcriber.transcribe_batch(
            audio, int(index * args.chunk), source="sys", emit_callback=False,
            with_tokens=True,
        )  # fmt: skip
        lags.append(time.monotonic() - due)
        if not result or not str(result).strip():
            return
        with write_lock:  # line before submit so detector ops hit a real entry
            entry_id = f"line_{state['lines']}"
            state["lines"] += 1
            event = {"type": "transcript", "text": str(result), "source": "sys"}
            with open(transcript, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(event) + "\n")
        detector.submit(entry_id, "sys", audio, SAMPLE_RATE, words=result.words)

    count = len(pcm) // chunk
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stt")
    started = last_print = time.monotonic()
    try:
        for index in range(count):
            due = started + (index + 1) * args.chunk / args.speed
            while (now := time.monotonic()) < due:
                if now - last_print >= 10:
                    last_print = now
                    report_progress(label, now - started, scheduler)
                time.sleep(min(0.05, due - now))
            arrivals[tracker.name] += 1
            pool.submit(job, index, due)
        pool.shutdown(wait=True)
    finally:
        report_progress(label, time.monotonic() - started, scheduler)
        if scheduler is not None:
            scheduler.end()
        detector.end()
        transcriber.shutdown()
    record = {
        "stt_lag_p95": pct(lags, 95),
        "chunks": count,
        "stt_lag_samples": len(lags),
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
        required=True,
        help="Recording folder to replay (contains the session audio and transcript).",
    )
    parser.add_argument("--models", default=",".join(n for n, _ in MODELS))
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--reuse", action="store_true", help="keep finished runs in --out"
    )
    args = parser.parse_args()
    if args.check:
        return check(args.check)

    previous = {}
    if args.reuse and args.out.exists():
        previous = json.loads(args.out.read_text())
    results = {
        "baseline": previous.get("baseline", {}),
        "models": list(previous.get("models", [])),
        "selected": None,
        "settings": {
            "recording": args.recording.name, "track": "audio_sys.flac (mono, 16 kHz)",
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
    pcm = load_pcm(args.recording, args.minutes, args.start_minute)
    print(
        f"loaded {len(pcm) / SAMPLE_RATE / 60:.1f} min of {args.recording.name}",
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
