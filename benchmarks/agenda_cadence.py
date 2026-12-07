#!/usr/bin/env python3
"""Agenda cadence check: does agenda coverage slow the live summary?

Replays one stored recording through the replay rig in
``benchmarks/live_summary_cadence.py`` (imported, never edited) in up to three
arms: ``baseline`` (no summary), ``off`` (summary, no agenda) and ``on``
(summary plus a synthetic 40-item agenda attached at start). ``--finalize``
turns the arm files into ``results.json`` and ``verdict.json``.

Results are numeric only: no transcript or summary text is read, printed or
stored, and the recording is identified by a hash. Everything stays on this Mac.

Definitions (wall clock, ``time.monotonic``):
- due: the first scheduler poll at which a summary is due and no summary job is
  running (``_trigger_ready``); an agenda or format job in flight does not hide it.
- queue wait: due -> the summary refresh starts. The rig's refresh latency
  starts at refresh start, so it excludes this.
- due-to-published: due -> the summary sidecar is published.
- agenda failed: a request the child rejected or answered unusably (structural,
  transport error, or unparsable output); abandoned: a suspension that outlived
  the abandon limit while an agenda job ran.

Differences from the rig: the child is the production ``SpawnedChild``, so
agenda and summary requests carry their JSON grammar and token cap (the rig's
streaming child ignores both). The agenda emitter is a no-op counter.

Usage (one arm per command; each stays under ten minutes):
    uv run python benchmarks/agenda_cadence.py --arm baseline --recording DIR
    uv run python benchmarks/agenda_cadence.py --arm off --recording DIR
    uv run python benchmarks/agenda_cadence.py --arm on --recording DIR
    uv run python benchmarks/agenda_cadence.py --finalize
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from benchmarks import live_summary_cadence as rig  # noqa: E402
from scarecrow.config import LIVE_SUMMARY_GGUF_FILENAME  # noqa: E402

_RIG_SCHEDULER_FACTORY = rig.build_scheduler_class  # run_arm patches the rig
DEFAULT_OUT = PROJECT_ROOT / ".logs" / "agenda-cadence" / "2026-12-07"
LATENCY_RATIO = 1.25
AGENDA_ITEMS = 40
ARMS = ("baseline", "off", "on")
RECENT_SECONDS = 120.0
EXIT_BUSY = 3
EXIT_RERUN = 4
TOPICS = (
    "budget review", "hiring plan", "release schedule", "vendor contract",
    "security audit", "customer onboarding", "roadmap priorities", "support backlog",
)  # fmt: skip


class BusyError(RuntimeError):
    """The machine is recording or running another heavy job."""


class Recorder:
    """Numeric measurements gathered from one arm's scheduler."""

    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.due_at: float | None = None
        self.last_publish = 0.0
        self.queue_waits: list[float] = []
        self.due_to_published: list[float] = []
        self.summary = {"published": 0, "unpublished": 0}
        self.abandons: list[str] = []
        self.drops: list[tuple[str, str]] = []
        self.requests: list[dict] = []
        self.parse_failures = 0
        self.emits = 0
        self.final: dict = {}


def synthetic_agenda() -> dict:
    """Return a 40-item agenda payload with invented, content-free item text."""
    items = [
        {
            "id": f"item-{n:02d}",
            "text": f"Agenda item {n}: {TOPICS[n % len(TOPICS)]} for team {n}",
            "priority": n % 10 == 0,
            "manual": None,
        }
        for n in range(1, AGENDA_ITEMS + 1)
    ]
    return {"schema": 1, "revision": 0, "items": items, "planned_end": None}


def make_scheduler_class(rec: Recorder, agenda: bool):
    """Subclass the rig's scheduler to time due, queue wait and agenda requests."""
    from scarecrow.agenda import AgendaStore, CoverageStore

    base = _RIG_SCHEDULER_FACTORY()

    class AgendaBench(base):
        def begin(self, session_dir, emit=None):
            super().begin(session_dir, emit)
            if not agenda:
                return
            AgendaStore(session_dir).replace(synthetic_agenda(), 0)
            self.attach_agenda(
                AgendaStore(session_dir),
                CoverageStore(session_dir),
                lambda: setattr(rec, "emits", rec.emits + 1),
            )

        def end(self):
            if self._session_dir is not None and not rec.final:
                with self._lock:
                    store = self._agenda_coverage_store
                    processed = (
                        len(store.load().get("processed_entry_ids", ()))
                        if store is not None
                        else 0
                    )
                    rec.final = {
                        "child_failed": bool(self._child_failed),
                        "agenda_unavailable": bool(self._agenda_unavailable),
                        "warnings": sorted(str(w) for w in self._warnings),
                        "transcript_lines": len(self._all_lines),
                        "agenda_processed_lines": processed,
                    }
            super().end()

        def _maybe_start_refresh(self):
            with self._lock:
                running_summary = self._in_flight and self._job_kind == "summary"
                if (
                    rec.due_at is None
                    and not running_summary
                    and self._session_dir is not None
                    and self._trigger_ready()
                ):
                    rec.due_at = self._clock()
            super()._maybe_start_refresh()

        def _publish_locked(self, sections, stored, status, *, content=True):
            super()._publish_locked(sections, stored, status, content=content)
            if content:
                rec.last_publish = self._clock()

        def _execute_refresh(self, generation):
            started, revision = self._clock(), self.revision
            with self._lock:
                due = started if rec.due_at is None else rec.due_at
                rec.due_at = None
            super()._execute_refresh(generation)
            if self._stop_event.is_set():
                return
            if self.revision > revision:
                rec.queue_waits.append(max(0.0, started - due))
                rec.due_to_published.append(max(0.0, rec.last_publish - due))
                rec.summary["published"] += 1
            else:
                rec.summary["unpublished"] += 1

        def _poll_admission(self):
            before, kind = self.abandoned, self._job_kind
            super()._poll_admission()
            if self.abandoned > before:
                rec.abandons.append(kind or "none")

        def _drop_child(self, child, *, reason, kind=None, error=None):
            owned = self._child is child
            super()._drop_child(child, reason=reason, kind=kind, error=error)
            if owned:
                rec.drops.append((reason, kind or "none"))

        def _exchange(self, request, generation):
            if request.kind != "agenda":
                return super()._exchange(request, generation)
            began = time.monotonic()
            result = super()._exchange(request, generation)
            meta = getattr(result[2], "last_completion_metadata", None) or {}
            rec.requests.append(
                {
                    "start_s": round(began - rec.t0, 2),
                    "seconds": round(time.monotonic() - began, 3),
                    "outcome": result[1],
                    **{k: v for k, v in meta.items() if isinstance(v, int | float)},
                    "finish_reason": meta.get("finish_reason"),
                }
            )
            return result

        def _record_agenda_failure_locked(self, batch):
            rec.parse_failures += 1
            return super()._record_agenda_failure_locked(batch)

    return AgendaBench


def summarize(rec: Recorder) -> dict:
    """Reduce a recorder to per-arm numeric fields."""
    sent = len(rec.requests)
    outcomes = [r["outcome"] for r in rec.requests]
    by_kind = {}
    for kind in rec.abandons:
        by_kind[kind] = by_kind.get(kind, 0) + 1
    drops = {}
    for reason, kind in rec.drops:
        drops[f"{reason}/{kind}"] = drops.get(f"{reason}/{kind}", 0) + 1
    return {
        "due_to_published_p50": rig.pct(rec.due_to_published, 50),
        "due_to_published_p95": rig.pct(rec.due_to_published, 95),
        "queue_wait_p50": rig.pct(rec.queue_waits, 50),
        "queue_wait_p95": rig.pct(rec.queue_waits, 95),
        "summary_samples": len(rec.due_to_published),
        "summary_published": rec.summary["published"],
        "summary_unpublished": rec.summary["unpublished"],
        "abandons_by_kind": by_kind,
        "summary_abandons": by_kind.get("summary", 0),
        "child_drops": drops,
        "agenda_requests_sent": sent,
        "agenda_requests_completed": outcomes.count("content"),
        "agenda_requests_abandoned": by_kind.get("agenda", 0),
        "agenda_requests_failed": outcomes.count("structural") + rec.parse_failures,
        "agenda_requests_deferred": outcomes.count("deferred"),
        "agenda_parse_failures": rec.parse_failures,
        "agenda_emits": rec.emits,
        "agenda_request_timings": rec.requests,
        **rec.final,
    }


def running(name: str) -> bool:
    """True when a process called exactly ``name`` is running."""
    return subprocess.run(["pgrep", "-x", name], capture_output=True).returncode == 0


def recent_session_activity() -> bool:
    """True when a session directory's transcript changed in the last minutes.

    Only file modification times are read, never contents.
    """
    root = Path.home() / "recordings"
    now = time.time()
    try:
        for entry in os.scandir(root):
            try:
                stat = (Path(entry.path) / "transcript.jsonl").stat()
            except OSError:
                continue
            if now - stat.st_mtime < RECENT_SECONDS:
                return True
    except OSError:
        pass
    return False


def preflight(wait_minutes: float) -> None:
    """Wait for ``xcodebuild`` to end, then refuse if a recording looks active."""
    deadline = time.monotonic() + wait_minutes * 60
    last = 0.0
    while running("xcodebuild"):
        if time.monotonic() > deadline:
            raise BusyError("xcodebuild still running after the wait budget")
        if time.monotonic() - last >= 30:
            last = time.monotonic()
            print(
                "preflight: waiting for xcodebuild to finish",
                file=sys.stderr,
                flush=True,
            )
        time.sleep(5)
    settle = time.monotonic() + 90
    while rig.app_recording():
        if time.monotonic() > settle:
            raise BusyError(
                "ScarecrowMac is running with no xcodebuild: possible recording"
            )
        print(
            "preflight: ScarecrowMac still exiting after xcodebuild",
            file=sys.stderr,
            flush=True,
        )
        time.sleep(5)
    if recent_session_activity():
        raise BusyError("a session transcript changed within the last two minutes")
    print("preflight: no xcodebuild, no ScarecrowMac, no recent session writes",
          file=sys.stderr, flush=True)  # fmt: skip


def run_arm(args) -> int:
    """Replay one arm and write its numeric record."""
    from scarecrow.live_summary_child import SpawnedChild

    try:
        preflight(args.wait_minutes)
    except BusyError as exc:
        print(f"BUSY: {exc}", file=sys.stderr)
        return EXIT_BUSY
    gguf = (
        None if args.arm == "baseline" else rig.MODELS_DIR / LIVE_SUMMARY_GGUF_FILENAME
    )
    os.environ["SCARECROW_AGENDA_COVERAGE"] = "1" if args.arm == "on" else "0"
    rec = Recorder()
    rig.build_scheduler_class = lambda: make_scheduler_class(rec, args.arm == "on")
    rig.create_bench_child = lambda path, tracker: SpawnedChild(path)
    state = {"last": 0.0}

    def progress(label: str, elapsed: float, scheduler) -> None:
        now = time.monotonic()
        if now - state["last"] < 30:
            return
        state["last"] = now
        done = scheduler.records if scheduler is not None else []
        print(
            f"[{label}] t={elapsed:.0f}s refreshes={len(done)} "
            f"agenda_requests={len(rec.requests)}",
            file=sys.stderr, flush=True,
        )  # fmt: skip

    rig.report_progress = progress
    scratch = Path(
        subprocess.check_output(
            [str(Path.home() / ".agent/bin/scratch-dir")], text=True
        ).strip()
    )
    try:
        pcm = rig.load_pcm(args.recording, args.minutes, args.start_minute)
        run_args = SimpleNamespace(
            chunk=args.chunk, speed=args.speed, summary_timeout=args.summary_timeout,
            synthetic=False,
        )  # fmt: skip
        rec.t0 = time.monotonic()
        record = rig.replay(args.arm, gguf, pcm, run_args, scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)  # exact path scratch-dir printed
    keep = (
        "stt_lag_p95", "stt_lag_samples", "chunks", "cadence_status", "refresh_p50",
        "refresh_p95", "refreshes", "abandons", "suspends", "published_summary_count",
    )  # fmt: skip
    out = {
        "arm": args.arm,
        "attempt": args.attempt,
        "recording_id": hashlib.sha256(args.recording.name.encode()).hexdigest()[:12],
        "minutes": args.minutes, "speed": args.speed, "chunk_seconds": args.chunk,
        "rig": {k: record.get(k) for k in keep},
        **summarize(rec),
    }  # fmt: skip
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"arm-{args.arm}-{args.attempt}.json").write_text(
        json.dumps(out, indent=2) + "\n"
    )
    print(f"[{args.arm}] done: refreshes={record.get('refreshes')} "
          f"agenda_requests={len(rec.requests)}", file=sys.stderr, flush=True)  # fmt: skip
    return 0


def load_arm(out: Path, arm: str, attempt: int) -> dict | None:
    """Load an arm's record for ``attempt``, falling back to attempt 1."""
    for number in (attempt, 1):
        path = out / f"arm-{arm}-{number}.json"
        if path.exists():
            return json.loads(path.read_text())
    return None


def evaluate(base: dict, off: dict, on: dict) -> dict:
    """Return each bar with its threshold, both arms' values and pass state."""
    off_p95, on_p95 = off["due_to_published_p95"], on["due_to_published_p95"]
    lag_limit = base["rig"]["stt_lag_p95"] * rig.BARS["stt_lag"]
    on_lag, off_lag = on["rig"]["stt_lag_p95"], off["rig"]["stt_lag_p95"]
    limit = None if off_p95 is None else off_p95 * LATENCY_RATIO
    return {
        "due_to_published_p95": {
            "threshold": limit, "rule": f"on <= {LATENCY_RATIO} x off",
            "agenda_off": off_p95, "agenda_on": on_p95,
            "ratio": None if not off_p95 or on_p95 is None else on_p95 / off_p95,
            "passed": limit is not None and on_p95 is not None and on_p95 <= limit,
        },
        "stt_lag_p95": {
            "threshold": lag_limit, "rule": f"on <= {rig.BARS['stt_lag']} x no-summary baseline",
            "baseline": base["rig"]["stt_lag_p95"], "agenda_off": off_lag, "agenda_on": on_lag,
            "passed": on_lag is not None and on_lag <= lag_limit,
        },
        "summary_abandons": {
            "threshold": 0, "agenda_off": off["summary_abandons"],
            "agenda_on": on["summary_abandons"], "passed": on["summary_abandons"] == 0,
        },
        "child_failed": {
            "threshold": False, "agenda_off": off.get("child_failed"),
            "agenda_on": on.get("child_failed"), "passed": on.get("child_failed") is False,
        },
    }  # fmt: skip


def finalize(args) -> int:
    """Write results.json and verdict.json from the arm files."""
    out = args.out
    attempts, decisive = {}, None
    for number in sorted(
        {
            int(m.group(1))
            for p in out.glob("arm-on-*.json")
            if (m := re.search(r"-(\d+)\.json$", p.name))
        }
    ):
        arms = [load_arm(out, arm, number) for arm in ARMS]
        if None in arms:
            continue
        attempts[str(number)] = {
            "arms": dict(zip(ARMS, arms, strict=True)),
            "bars": evaluate(*arms),
        }
        decisive = number
    if args.attempt:
        decisive = args.attempt
    if decisive is None or str(decisive) not in attempts:
        print("no complete attempt (baseline, off, on) found", file=sys.stderr)
        return 2
    bars = attempts[str(decisive)]["bars"]
    failed = [name for name, bar in bars.items() if not bar["passed"]]
    (out / "results.json").write_text(json.dumps(
        {"attempts": attempts, "decisive_attempt": decisive, "bars_source": "verdict.json"},
        indent=2) + "\n")  # fmt: skip
    if failed == ["due_to_published_p95"] and decisive == 1:
        print(
            "only the latency bar failed on attempt 1: rerun the off and on arms",
            file=sys.stderr,
        )
        return EXIT_RERUN
    verdict = "pass" if not failed else "fallback"
    (out / "verdict.json").write_text(json.dumps({
        "verdict": verdict, "attempt": decisive, "failed_bars": failed,
        "default_coverage": "on" if verdict == "pass" else "off",
        "bars": bars,
    }, indent=2) + "\n")  # fmt: skip
    print(json.dumps({"verdict": verdict, "failed_bars": failed}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--arm", choices=ARMS, help="run one replay arm")
    parser.add_argument(
        "--finalize", action="store_true", help="write results and verdict"
    )
    parser.add_argument(
        "--recording", type=Path, help="recording folder with audio_sys.flac"
    )
    parser.add_argument(
        "--attempt", type=int, default=0, help="attempt number (arm: default 1)"
    )
    parser.add_argument("--minutes", type=float, default=10.0)
    parser.add_argument("--start-minute", type=float, default=0.0)
    parser.add_argument("--speed", type=float, default=2.0, help="replay speed factor")
    parser.add_argument(
        "--chunk", type=float, default=6.0, help="seconds per STT chunk"
    )
    parser.add_argument("--summary-timeout", type=float, default=60.0)
    parser.add_argument(
        "--wait-minutes", type=float, default=30.0, help="max wait for xcodebuild"
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    if args.finalize:
        return finalize(args)
    if not args.arm or not args.recording:
        parser.error("--arm and --recording are required unless --finalize")
    if min(args.minutes, args.chunk, args.speed) <= 0:
        parser.error("minutes, chunk and speed must be positive")
    args.attempt = args.attempt or 1
    return run_arm(args)


if __name__ == "__main__":
    sys.exit(main())
