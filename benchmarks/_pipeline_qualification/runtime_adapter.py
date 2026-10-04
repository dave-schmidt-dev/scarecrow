"""Fail-closed local gate and deterministic doubles for production batch seams.

No shared Voices3.2/6.1 worker protocol exists in this candidate. This module
must never substitute a local loader, daemon client, or invented neural RPC.
"""

from __future__ import annotations

import json
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

from .manifest import digest, fields, integer, number, require, self_bound, text

MISSING_LOCAL_RECEIPTS = (
    "owner authority: local qualification/private-input execution not authorized",
    "runtime: Voices3.2/6.1 shared isolated offline worker protocol absent",
    "runtime: pinned checkpoint/cache hashes, licenses and dependency identity absent",
    "producer: Voices5.1 durable clock v1/source-span receipt absent",
    "producer: Voices3.1 canonical PCM digest/buffer receipt absent",
    "producer: native render/frame-0 identity and latency receipt absent",
    "comparison: owner-authorized cross-repo models-runtime-identity receipt absent",
)


def local_preflight() -> dict:
    """Refuse before reading inputs, importing inference, or constructing workers."""
    return {
        "status": "UNQUALIFIED",
        "execution_status": "NOT_STARTED",
        "missing_receipts": list(MISSING_LOCAL_RECEIPTS),
        "reason": "shared isolated worker protocol and execution authority unavailable",
        "constructed_workers": 0,
    }


@dataclass
class FakeClock:
    """Explicit synthetic seconds; never a capture or native latency identity."""

    seconds: float = 0.0

    def monotonic(self) -> float:
        return self.seconds

    def advance(self, seconds: float) -> None:
        require(seconds >= 0, "clock cannot go backwards")
        self.seconds += seconds


class FakeFuture(Future):
    """A bounded deterministic wait advances only the owned fake executor."""

    def __init__(self, executor: FakeExecutor) -> None:
        super().__init__()
        self.executor = executor

    def result(self, timeout: float | None = None) -> Any:
        if not self.done():
            ready = next(
                (task[0] for task in self.executor.tasks if task[1] is self),
                self.executor.clock.seconds,
            )
            budget = 0.0 if timeout is None else timeout
            self.executor.advance(
                min(budget, max(0.0, ready - self.executor.clock.seconds))
            )
        return super().result(timeout=0)


class FakeExecutor:
    """FIFO fake scheduling of the *actual* production coordinator worker calls.

    No threads/processes start. Queue saturation raises before ownership transfer;
    replay bounds recorder drains so pause's queue cannot grow without a limit.
    """

    def __init__(self, clock: FakeClock, *, capacity: int, delay: float) -> None:
        self.clock = clock
        self.capacity = capacity
        self.delay = delay
        self.tasks: deque = deque()
        self.peak_pending = 0
        self.closed = False
        self.deadline = 3600.0
        self.failed_jobs = 0

    def submit(self, fn, *args, **kwargs) -> FakeFuture:
        require(not self.closed, "executor closed")
        require(len(self.tasks) < self.capacity, "bounded replay queue full")
        future = FakeFuture(self)
        ready = max(self.clock.seconds, self.tasks[-1][0] if self.tasks else 0)
        self.tasks.append((ready + self.delay, future, fn, args, kwargs))
        self.peak_pending = max(self.peak_pending, len(self.tasks))
        return future

    def advance(self, seconds: float) -> None:
        self.clock.advance(min(seconds, max(0.0, self.deadline - self.clock.seconds)))
        while self.tasks and self.tasks[0][0] <= self.clock.seconds:
            _, future, fn, args, kwargs = self.tasks.popleft()
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(fn(*args, **kwargs))
            except Exception as exc:
                self.failed_jobs += 1
                future.set_exception(exc)

    def shutdown(self, *, wait: bool = True, cancel_futures: bool = True) -> None:
        del wait
        if cancel_futures:
            for _, future, *_ in self.tasks:
                future.cancel()
        self.tasks.clear()
        self.closed = True


class FakeRecorder:
    """Synthetic f32 sample labels with production recorder drain signatures."""

    def __init__(self, window: int, sample_rate: int) -> None:
        self.window = window
        self.sample_rate = sample_rate
        self.samples: list[int] = []
        self.drained: list[int] = []

    @property
    def buffer_seconds(self) -> float:
        return len(self.samples) / self.sample_rate

    def feed(self, labels: list[int]) -> None:
        self.samples.extend(labels)

    def _take(self, count: int):
        import numpy as np

        if not count:
            return None
        labels, self.samples = self.samples[:count], self.samples[count:]
        self.drained.extend(labels)
        return np.array(labels, dtype="<f4"), [1.0]

    def drain_to_silence(self, **_kwargs):
        if len(self.samples) < self.window:
            return None
        return self._take(self.window)

    def drain_buffer_with_energies(self):
        return self._take(len(self.samples))

    def drain_buffer(self):
        result = self.drain_buffer_with_energies()
        return None if result is None else result[0]


class FakeTranscriber:
    """Fake neural response, emitted through production result callback fencing.

    Retry arithmetic belongs only to this double; it does not qualify a daemon
    retry protocol. Explicit padding is metadata and never enters sample IDs.
    """

    def __init__(self, window: int, retries: int = 0) -> None:
        self.window = window
        self.retries = retries
        self.attempts = 0
        self.consecutive_failures = 0
        self.unavailable_until = 0.0
        self.callback = None

    def transcribe_batch(
        self, audio, elapsed, *, source="mic", emit_callback=True, max_retries=2
    ) -> str | None:
        self.attempts += 1 + min(self.retries, max_retries)
        if self.retries > max_retries:
            self.consecutive_failures += 1
            raise RuntimeError("synthetic RPC retry budget exhausted")
        self.consecutive_failures = 0
        labels = [int(value) for value in audio]
        text = json.dumps(
            {
                "source": source,
                "labels": labels,
                "padding_samples": (-len(labels)) % self.window,
            }
        )
        if emit_callback:
            self.callback(text, elapsed, source=source)
        return text


ACTIONS = {
    "poll",
    "pause",
    "rotation",
    "flush",
    "submit",
    "tick",
    "fence",
    "breaker",
    "unavailable",
    "cancel",
}


def validate_replay(spec: dict) -> None:
    """Bound all synthetic inputs before production imports or construction."""
    fields(spec, ("synthetic", "streams", "corpus", "snapshot"), "replay")
    require(spec["synthetic"] is True, "only explicit synthetic replay is allowed")
    require(
        isinstance(spec["corpus"], dict) and isinstance(spec["snapshot"], dict),
        "explicit corpus/snapshot objects",
    )
    streams = spec["streams"]
    require(isinstance(streams, list) and 1 <= len(streams) <= 2, "one/two streams")
    require(all(isinstance(s, dict) for s in streams), "stream object")
    ids, sources = set(), set()
    for stream in streams:
        fields(stream, ("id", "source", "sample_count"), "stream")
        require(text(stream["id"]) and stream["id"] not in ids, "unique stream ID")
        require(
            stream["source"] in ("mic", "sys") and stream["source"] not in sources,
            "unique MIC/SYS sources",
        )
        require(integer(stream["sample_count"]), "sample_count")
        ids.add(stream["id"])
        sources.add(stream["source"])
    require(sum(s["sample_count"] for s in streams) <= 100_000, "sample budget")
    for key, default, low, high in (
        ("window_samples", 16, 1, 65536),
        ("sample_rate", 16000, 1, 192000),
        ("queue_capacity", 4, 2, 32),
        ("retries", 0, 0, 3),
    ):
        value = spec.get(key, default)
        require(integer(value, low) and value <= high, key)
    for key, default in (("delay_seconds", 0), ("deadline_seconds", 300)):
        require(
            number(spec.get(key, default)) and 0 <= spec.get(key, default) <= 3600, key
        )
    if "events" in spec:
        require(
            isinstance(spec["events"], list) and len(spec["events"]) <= 10000,
            "event budget",
        )
        totals = dict.fromkeys(ids, 0)
        for event in spec["events"]:
            fields(event, ("action",), "event")
            require(event["action"] in ACTIONS, "event action")
            feed = event.get("feed", {})
            require(isinstance(feed, dict) and set(feed) <= ids, "event stream IDs")
            for key, count in feed.items():
                require(
                    integer(count) and count <= spec.get("window_samples", 16),
                    "bounded event feed",
                )
                totals[key] += count
            seconds = event.get("advance_seconds", 0)
            require(number(seconds) and 0 <= seconds <= 3600, "event clock advance")
        require(
            all(totals[s["id"]] <= s["sample_count"] for s in streams),
            "feed exceeds stream",
        )


def binding(spec: dict) -> dict:
    """Bind resume/shards to complete inputs, including scheduling and identities."""
    return {
        "run_digest": digest(spec),
        "corpus_digest": digest(spec["corpus"]),
        "snapshot_digest": digest(spec["snapshot"]),
    }


def _labels(spec: dict) -> dict[int, str]:
    labels = {}
    for stream in spec["streams"]:
        for index in range(stream["sample_count"]):
            labels[len(labels) + 1] = f"{stream['id']}:{index}"
    return labels


def validate_evidence(spec: dict, evidence: dict) -> None:
    """Reject drift, duplicate results, and fabricated complete accounting."""
    self_bound(evidence, "evidence_digest")
    require(evidence["binding"] == binding(spec), "resume corpus/snapshot/run drift")
    require(evidence["status"] == "UNQUALIFIED", "mock cannot qualify runtime")
    require(
        evidence["execution_status"] in ("COMPLETE", "FAILED", "INCOMPLETE"),
        "execution status",
    )
    lists = [
        evidence[k]
        for k in ("delivered_sample_ids", "lost_sample_ids", "remaining_sample_ids")
    ]
    flattened = [sample for group in lists for sample in group]
    require(
        len(flattened) == len(set(flattened))
        and set(flattened) == set(_labels(spec).values()),
        "sample accounting drift",
    )
    result_ids, batch_ids = [], set()
    sources = {
        f"{stream['id']}:{i}": stream["source"]
        for stream in spec["streams"]
        for i in range(stream["sample_count"])
    }
    for row in evidence["results"]:
        require(
            bool(row["sample_ids"])
            and all(
                sources.get(sample) == row["source"] for sample in row["sample_ids"]
            ),
            "result source drift",
        )
        require(
            row["final_tail"]
            == (len(row["sample_ids"]) % spec.get("window_samples", 16) != 0),
            "tail drift",
        )
        expected = digest({"source": row["source"], "sample_ids": row["sample_ids"]})
        require(
            row["batch_id"] == expected and expected not in batch_ids,
            "duplicate/drifting batch result",
        )
        batch_ids.add(expected)
        result_ids.extend(row["sample_ids"])
        require(row["original_samples"] == len(row["sample_ids"]), "result count")
        require(
            row["padding_samples"]
            == (-len(row["sample_ids"])) % spec.get("window_samples", 16),
            "padding drift",
        )
    require(
        len(result_ids) == len(set(result_ids)) and set(result_ids) == set(lists[0]),
        "exactly-once result accounting",
    )
    for key, group in zip(
        ("delivered_samples", "lost_samples", "backlog_samples"), lists, strict=True
    ):
        require(evidence[key] == len(group), "sample counter drift")
    require(
        evidence["execution_status"] != "COMPLETE" or not lists[2],
        "finished run has remaining samples",
    )
