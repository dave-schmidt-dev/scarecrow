"""Synthetic complete-stream replay through the unchanged production coordinator.

Labels encode original samples in fake f32 arrays, not private audio. Production
admission, drain, policy, callbacks, future settlement and shutdown actually run.
Only clock/executor/recorders/transcriber are doubles, scoped to this instance.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import asdict
from types import SimpleNamespace

from .manifest import (
    digest,
    integer,
    require,
    schema_receipt,
    self_bound,
)
from .resources import ResourceSampler
from .runtime_adapter import (
    MISSING_LOCAL_RECEIPTS,
    FakeClock,
    FakeExecutor,
    FakeRecorder,
    FakeTranscriber,
    _labels,
    binding,
    validate_evidence,
    validate_replay,
)


def _seal(value: dict) -> dict:
    value["evidence_digest"] = digest(value)
    return value


def _events(spec: dict) -> list[dict]:
    if "events" in spec:
        return spec["events"]
    window = spec.get("window_samples", 16)
    counts = {s["id"]: s["sample_count"] for s in spec["streams"]}
    events = []
    while any(c >= window for c in counts.values()):
        feed = {key: window for key, count in counts.items() if count >= window}
        for key, count in feed.items():
            counts[key] -= count
        events.append(
            {
                "action": "poll",
                "feed": feed,
                "advance_seconds": spec.get("delay_seconds", 0) * 2,
            }
        )
    events.append({"action": "flush", "feed": counts})
    return events


class ReplaySession:
    """One isolated mock run; production modules are imported only after validation."""

    def __init__(self, spec: dict, *, progress: Callable[[dict], None]) -> None:
        validate_replay(spec)
        from scarecrow.batching import BatchCoordinator, BatchCoordinatorBindings

        self.spec = spec
        self.progress = progress
        self.clock = FakeClock()
        self.executor = FakeExecutor(
            self.clock,
            capacity=spec.get("queue_capacity", 4),
            delay=spec.get("delay_seconds", 0),
        )
        self.executor.deadline = spec.get("deadline_seconds", 300)
        self.labels = _labels(spec)
        self.results: list[dict] = []
        self.delivered: set[str] = set()
        self.warnings: list[str] = []
        self.admitted: set[int] = set()
        self.fed = dict.fromkeys((s["id"] for s in spec["streams"]), 0)
        self.recorders = {
            s["source"]: FakeRecorder(
                spec.get("window_samples", 16), spec.get("sample_rate", 16000)
            )
            for s in spec["streams"]
        }
        self.transcriber = FakeTranscriber(
            spec.get("window_samples", 16), spec.get("retries", 0)
        )
        cfg = SimpleNamespace(
            SAMPLE_RATE=spec.get("sample_rate", 16000),
            VAD_MAX_BUFFER_SECONDS=30,
            VAD_SILENCE_THRESHOLD=0.2,
            VAD_MIN_SPEECH_RATIO=0.25,
            VAD_MIC_ABS_ENERGY_FLOOR=0.002,
            VAD_LOW_FLOOR_STREAK=2,
            SYS_VAD_SILENCE_THRESHOLD=0.2,
            SYS_VAD_MIN_SPEECH_RATIO=0.5,
            SYS_VAD_MIN_SILENCE_MS=1250,
            SYS_VAD_MAX_BUFFER_SECONDS=30,
            SYS_VAD_MIN_BUFFER_SECONDS=0.01,
        )
        self.coordinator = BatchCoordinator(
            BatchCoordinatorBindings(
                transcriber=self.transcriber,
                cfg=cfg,
                on_transcript=self._result,
                on_warning=self._warning,
                on_error=self._warning,
                post_to_ui=lambda callback, *args: callback(*args),
                mic_muted=lambda: False,
                sys_muted=lambda: False,
                rotation_guard=lambda: False,
                on_submit=self._submitted,
                on_status=self._warning,
            )
        )
        # Inject only per-instance seams; never patch module clocks or globals.
        self.coordinator._impl._monotonic = self.clock.monotonic
        self.coordinator._impl._jobs.executor = self.executor
        self.transcriber.callback = self.coordinator.on_result
        self.sampler = ResourceSampler()
        self.completed_events = 0
        self.backlog_peak = 0
        self.last_progress = time.monotonic()

    def _warning(self, message, **_kwargs) -> None:
        self.warnings.append(message)

    def _submitted(self, _source, audio, _elapsed) -> None:
        self.admitted.update(int(value) for value in audio)

    def _result(self, response, _elapsed, **_kwargs) -> None:
        value = json.loads(response)
        ids = [self.labels[label] for label in value["labels"]]
        require(
            not (set(ids) & self.delivered) and len(set(ids)) == len(ids),
            "duplicate original sample result",
        )
        self.delivered.update(ids)
        self.results.append(
            {
                "batch_id": digest({"source": value["source"], "sample_ids": ids}),
                "source": value["source"],
                "sample_ids": ids,
                "original_samples": len(ids),
                "padding_samples": value["padding_samples"],
                "final_tail": len(ids) % self.spec.get("window_samples", 16) != 0,
            }
        )

    def _feed(self, feed: dict) -> None:
        offset = 1
        for stream in self.spec["streams"]:
            count = feed.get(stream["id"], 0)
            first = offset + self.fed[stream["id"]]
            recorder = self.recorders[stream["source"]]
            require(
                len(recorder.samples) + count <= 2 * recorder.window,
                "bounded recorder backlog exceeded",
            )
            recorder.feed(list(range(first, first + count)))
            self.fed[stream["id"]] += count
            offset += stream["sample_count"]

    def _advance(self, seconds: float) -> bool:
        remaining = self.spec.get("deadline_seconds", 300) - self.clock.seconds
        self.executor.advance(min(seconds, max(0, remaining)))
        self.coordinator.reap()
        return seconds <= remaining

    def step(self, event: dict) -> str | None:
        """Drive real drain/admission paths; bound queue before destructive drains."""
        self._feed(event.get("feed", {}))
        action = event["action"]
        elapsed = int(self.clock.seconds)
        mic, sys = self.recorders.get("mic"), self.recorders.get("sys")
        if action == "cancel":
            return "FAILED"
        if action == "fence":
            self.coordinator.set_ignore_results(True)
            self.coordinator.set_ignore_results(False)
        elif action == "breaker":
            self.transcriber.consecutive_failures = 3
        elif action == "unavailable":
            self.transcriber.unavailable_until = self.clock.seconds + 1
        elif action == "submit":
            for source in ("sys", "mic"):
                if recorder := self.recorders.get(source):
                    audio = recorder.drain_buffer()
                    if audio is not None:
                        self.coordinator.submit(source, audio, elapsed)
        elif action in ("poll", "pause", "rotation", "flush"):
            # One feed is <=one window per source; at most two drains/source
            # on pause (buffer cap). Retain audio if admission capacity is full.
            reserve = sum(
                (len(r.samples) + r.window - 1) // r.window
                if action == "pause"
                else int(bool(r.samples))
                for r in self.recorders.values()
            )
            if len(self.executor.tasks) + reserve <= self.executor.capacity:
                if action == "poll":
                    self.coordinator.poll_drain(mic, sys, elapsed)
                elif action == "pause":
                    self.coordinator.pause_drain(mic, sys, elapsed)
                elif action == "rotation":
                    self.coordinator.boundary_drain(mic, sys, elapsed)
                    self.coordinator.reset_windows(elapsed)
                else:
                    finished = self.coordinator.shutdown_flush(mic, sys)
                    if not finished:
                        return "INCOMPLETE"
                    self.coordinator.set_ignore_results(False)
        self.backlog_peak = max(
            self.backlog_peak, sum(len(r.samples) for r in self.recorders.values())
        )
        if not self._advance(event.get("advance_seconds", 0)):
            return "INCOMPLETE"
        return None

    def run(self, *, cancelled: Callable[[], bool] = lambda: False) -> dict:
        """Always clean owned tasks; retain partial results on cancel/deadline/error."""
        execution, reason = "COMPLETE", None
        self.sampler.sample(force=True)
        try:
            for event in _events(self.spec):
                if cancelled():
                    execution, reason = "FAILED", "cancelled"
                    break
                if self.clock.seconds >= self.spec.get("deadline_seconds", 300):
                    execution, reason = "INCOMPLETE", "deadline"
                    break
                terminal = self.step(event)
                self.completed_events += 1
                self.progress(
                    {
                        "completed_events": self.completed_events,
                        "pending_jobs": len(self.executor.tasks),
                    }
                )
                self.last_progress = time.monotonic()
                self.sampler.sample()
                if terminal:
                    execution = terminal
                    reason = (
                        "cancelled"
                        if terminal == "FAILED"
                        else "deadline/drain timeout"
                    )
                    break
            if execution == "COMPLETE" and not self._advance(
                self.spec.get("delay_seconds", 0) * len(self.executor.tasks)
            ):
                execution, reason = "INCOMPLETE", "deadline"
            if execution == "COMPLETE" and self.executor.failed_jobs:
                execution, reason = "FAILED", "synthetic worker retry budget exhausted"
        except KeyboardInterrupt:
            execution, reason = "FAILED", "cancelled"
        except Exception as exc:
            execution, reason = "FAILED", str(exc)
        finally:
            pending_labels = set(self.admitted) - {
                label
                for label, sample_id in self.labels.items()
                if sample_id in self.delivered
            }
            if execution != "COMPLETE" and pending_labels:
                bucket = "failed_drops" if execution == "FAILED" else "timeout_drops"
                self.coordinator.record_loss(bucket, len(pending_labels))
            self.coordinator.set_ignore_results(True)
            self.coordinator.shutdown(wait=False)
            self.sampler.sample(force=True)
        all_ids = set(self.labels.values())
        # Drained but not delivered is explicit loss; buffered/not-fed is remaining.
        drained = {
            self.labels[label] for r in self.recorders.values() for label in r.drained
        }
        lost = drained - self.delivered
        remaining = all_ids - self.delivered - lost
        if execution == "COMPLETE" and remaining:
            execution, reason = "INCOMPLETE", "remaining source samples"
        self.progress({"execution_status": execution, "cleanup": "owned tasks closed"})
        rate = self.spec.get("sample_rate", 16000)
        seconds = len(self.delivered) / rate
        return _seal(
            {
                "status": "UNQUALIFIED",
                "schema_receipt": schema_receipt(),
                "missing_receipts": list(MISSING_LOCAL_RECEIPTS),
                "execution_status": execution,
                "reason": reason,
                "evidence_boundary": "synthetic production-seam replay; no native timing",
                "binding": binding(self.spec),
                "results": self.results,
                "delivered_sample_ids": sorted(self.delivered),
                "lost_sample_ids": sorted(lost),
                "remaining_sample_ids": sorted(remaining),
                "original_samples": len(all_ids),
                "delivered_samples": len(self.delivered),
                "lost_samples": len(lost),
                "backlog_samples": len(remaining),
                "backlog_peak_samples": self.backlog_peak,
                "queue_peak_jobs": self.executor.peak_pending,
                "loss_counters": asdict(self.coordinator.snapshot.loss),
                "fake_rpc_attempts": self.transcriber.attempts,
                "original_audio_seconds": len(all_ids) / rate,
                "delivered_original_audio_seconds": seconds,
                "rtf_denominator": "delivered_original_audio_seconds",
                "remaining_work_sample_ids": sorted(all_ids - self.delivered),
                "synthetic_rtf": self.clock.seconds / seconds if seconds else None,
                "padding_samples": sum(r["padding_samples"] for r in self.results),
                "resources": self.sampler.observations,
                "warnings": self.warnings,
                "cleanup": {
                    "owned_children": [],
                    "pending_jobs": len(self.executor.tasks),
                    "executor_closed": self.executor.closed,
                },
            }
        )


def mock_replay(
    spec: dict,
    *,
    resume: dict | None = None,
    progress: Callable[[dict], None] = lambda _value: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> dict:
    """Replay a deterministic prefix on resume, reconciling each saved result once.

    Recomputing fake work is intentional: no unverified saved result may skip
    production execution. This is not a neural inference resume implementation.
    """
    validate_replay(spec)
    if resume is not None:
        validate_evidence(spec, resume)
    result = ReplaySession(spec, progress=progress).run(cancelled=cancelled)
    if resume is not None:
        actual = {row["batch_id"]: row for row in result["results"]}
        require(
            all(actual.get(row["batch_id"]) == row for row in resume["results"]),
            "resume result prefix drift/missing",
        )
        result.pop("evidence_digest")
        result["resume_reconciled_results"] = len(resume["results"])
        _seal(result)
    return result


def replay_shard(spec: dict, index: int, count: int, **kwargs) -> dict:
    """Explicit stream shards bind full corpus/snapshot and selected source plan."""
    validate_replay(spec)
    require(
        integer(count, 1)
        and count <= len(spec["streams"])
        and integer(index)
        and index < count,
        "shard geometry",
    )
    require("events" not in spec, "custom event schedules cannot be stream-sharded")
    streams = [s for i, s in enumerate(spec["streams"]) if i % count == index]
    selected = {**spec, "streams": streams}
    value = mock_replay(selected, **kwargs)
    return _seal(
        {
            "schema_receipt": schema_receipt(),
            "status": "UNQUALIFIED",
            "binding": binding(spec),
            "index": index,
            "count": count,
            "selected_digest": digest(selected),
            "evidence": value,
        }
    )


def merge_shards(spec: dict, shards: list[dict], count: int) -> dict:
    """Missing shards retain partial evidence; stale/duplicate shards are rejected."""
    validate_replay(spec)
    require(integer(count, 1) and count <= len(spec["streams"]), "shard count")
    require("events" not in spec, "custom event schedules cannot be stream-sharded")
    seen = set()
    for shard in shards:
        self_bound(shard, "evidence_digest")
        index = shard["index"]
        require(
            integer(index) and index < count and index not in seen,
            "duplicate/invalid shard",
        )
        require(
            shard["binding"] == binding(spec) and shard["count"] == count,
            "stale shard binding",
        )
        selected = {
            **spec,
            "streams": [s for i, s in enumerate(spec["streams"]) if i % count == index],
        }
        require(shard["selected_digest"] == digest(selected), "selected shard drift")
        validate_evidence(selected, shard["evidence"])
        seen.add(index)
    missing = sorted(set(range(count)) - seen)
    complete = not missing and all(
        s["evidence"]["execution_status"] == "COMPLETE" for s in shards
    )
    delivered = {
        sample
        for shard in shards
        for sample in shard["evidence"]["delivered_sample_ids"]
    }
    lost = {
        sample for shard in shards for sample in shard["evidence"]["lost_sample_ids"]
    }
    all_ids = set(_labels(spec).values())
    remaining = all_ids - delivered - lost
    return _seal(
        {
            "status": "UNQUALIFIED",
            "schema_receipt": schema_receipt(),
            "original_samples": len(all_ids),
            "delivered_sample_ids": sorted(delivered),
            "lost_sample_ids": sorted(lost),
            "remaining_sample_ids": sorted(remaining),
            "delivered_samples": len(delivered),
            "lost_samples": len(lost),
            "backlog_samples": len(remaining),
            "remaining_work_sample_ids": sorted(all_ids - delivered),
            "execution_status": (
                "FAILED"
                if any(
                    shard["evidence"]["execution_status"] == "FAILED"
                    for shard in shards
                )
                else "COMPLETE"
                if complete
                else "INCOMPLETE"
            ),
            "binding": binding(spec),
            "missing_shards": missing,
            "shards": sorted(shards, key=lambda s: s["index"]),
            "results": [
                row
                for shard in sorted(shards, key=lambda s: s["index"])
                for row in shard["evidence"]["results"]
            ],
        }
    )
