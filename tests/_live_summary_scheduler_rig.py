"""Shared fake processes and fixture setup for the live-summary scheduler tests."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import numpy as np

from scarecrow.live_summary import (
    PASS_A_SYSTEM,
    PASS_A_SYSTEM_UNATTRIBUTED,
    PASS_B_SYSTEM,
    LiveSummaryScheduler,
)

RATE = 16000


def tone(seconds: float, amp: float = 0.3) -> np.ndarray:
    t = np.arange(int(seconds * RATE)) / RATE
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def words(count: int) -> str:
    return " ".join(f"w{i}" for i in range(count))


def sections(overview: str) -> dict[str, object]:
    return {
        "overview": overview,
        "key_points": [],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }


def batch(overview_add: str) -> dict[str, object]:
    """An append-contract pass A answer carrying only an overview sentence."""
    return {
        "overview_add": overview_add,
        "key_points": [],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }


def transcript_event(text: str, source: str = "mic") -> dict[str, object]:
    return {
        "type": "transcript",
        "text": text,
        "source": source,
        "elapsed": 0.0,
        "timestamp": "2026-10-09T00:00:00",
    }


def note_event(
    text: str, annotation_id: str = "ann1", tag: str = "TASK"
) -> dict[str, object]:
    return {
        "type": "note",
        "tag": tag,
        "text": text,
        "annotation_id": annotation_id,
        "source": "native",
        "timestamp": "2026-10-09T00:00:00",
    }


def delete_event(annotation_id: str = "ann1") -> dict[str, object]:
    return {
        "type": "annotation_delete",
        "annotation_id": annotation_id,
        "operation_id": f"op-{annotation_id}",
        "text": "",
        "source": "native",
        "timestamp": "2026-10-09T00:00:01",
    }


def make_session(tmp_path: Path) -> Path:
    directory = tmp_path / "session"
    directory.mkdir()
    (directory / "transcript.jsonl").touch()
    return directory


def append_event(directory: Path, event: dict[str, object]) -> None:
    with open(directory / "transcript.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def wait_for(predicate, timeout: float = 6.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


class Signals:
    """Recording signal_fn: never touches a real process."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []
        self._lock = threading.Lock()

    def __call__(self, pid: int, sig: int) -> None:
        with self._lock:
            self.calls.append((pid, sig))

    def count(self, call: tuple[int, int]) -> int:
        with self._lock:
            return self.calls.count(call)


class FakeChild:
    """Scripted generation child; records prompts and peak concurrency."""

    def __init__(self, responses=None, gate: threading.Event | None = None) -> None:
        self.pid = 43210
        self.responses = list(responses or [])
        self.gate = gate
        self.prompts: list[tuple[str, str]] = []
        self.closed = False
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def generate(
        self, system_prompt: str, user_content: str, *, timeout: float | None = None
    ) -> str:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.prompts.append((system_prompt, user_content))
            if self.gate is not None:
                assert self.gate.wait(5), "generation gate never released"
            if self.closed:
                raise EOFError("child killed")
            response = (
                self.responses.pop(0)
                if self.responses
                else json.dumps(batch("running"))
            )
            if isinstance(response, BaseException):
                raise response
            return response
        finally:
            with self._lock:
                self.active -= 1

    def close(self) -> None:
        self.closed = True
        if self.gate is not None:
            self.gate.set()


class FakeDetector:
    def __init__(self) -> None:
        self.is_busy = False

    def busy(self) -> bool:
        return self.is_busy


class FakeTranscriber:
    def __init__(self) -> None:
        self.pending = 0

    def pending_batches(self) -> int:
        return self.pending


class GatedEmbedder:
    """Embedding backend that blocks until the test releases it."""

    def __init__(self, gate: threading.Event) -> None:
        self.gate = gate

    def embed(self, pcm, sample_rate):
        assert self.gate.wait(5), "embedding gate never released"
        return np.ones(256)

    def close(self) -> None:
        pass


def scheduler_for(
    child: FakeChild,
    signals: Signals | None = None,
    detector=None,
    transcriber=None,
    **kwargs,
) -> tuple[LiveSummaryScheduler, Signals]:
    signals = signals or Signals()
    kwargs.setdefault("poll_interval", 0.01)
    kwargs.setdefault("refresh_interval", 5.0)
    scheduler = LiveSummaryScheduler(
        gguf_path=Path("model.gguf"),
        detector=detector if detector is not None else FakeDetector(),
        transcriber=transcriber if transcriber is not None else FakeTranscriber(),
        spawn_fn=lambda _path: child,
        signal_fn=signals,
        **kwargs,
    )
    return scheduler, signals


def start(scheduler: LiveSummaryScheduler, directory: Path, events: list):
    def content_event(payload):
        # Existing content assertions ignore transition-only activity snapshots.
        if payload["revision"] > (events[-1]["revision"] if events else 0):
            events.append(payload)

    scheduler.begin(directory, content_event)


def sidecar(directory: Path) -> dict:
    return json.loads((directory / "live_summary.json").read_text(encoding="utf-8"))


def pass_a_prompts(child: FakeChild) -> list[str]:
    return [
        text
        for system, text in child.prompts
        if system in (PASS_A_SYSTEM, PASS_A_SYSTEM_UNATTRIBUTED)
    ]


def rewrite_prompts(child: FakeChild) -> list[str]:
    return [
        text for system, text in child.prompts if "Return the full JSON summary" in text
    ]


def pass_b_prompts(child: FakeChild) -> list[str]:
    return [text for system, text in child.prompts if system == PASS_B_SYSTEM]


def manual_scheduler(tmp_path, monkeypatch):
    """Drive real scheduler methods with a fake clock and deferred worker start."""
    from types import SimpleNamespace

    import scarecrow.live_summary_scheduling as scheduling
    from benchmarks._pipeline_qualification.runtime_adapter import FakeClock

    clock = FakeClock()
    clock.advance(100)
    child, detector, transcriber = FakeChild(), FakeDetector(), FakeTranscriber()
    scheduler, signals = scheduler_for(
        child, detector=detector, transcriber=transcriber, clock=clock.monotonic
    )
    directory, workers = make_session(tmp_path), []
    scheduler._session_dir = directory

    class ManualWorker:
        def __init__(self, *, target, args, daemon):
            self.target, self.args = target, args

        def start(self):
            workers.append(self)

        def run(self):
            self.target(*self.args)

        def join(self, _timeout):
            pass

        def is_alive(self):
            return False

    monkeypatch.setattr(scheduling, "threading", SimpleNamespace(Thread=ManualWorker))
    return SimpleNamespace(
        clock=clock,
        child=child,
        detector=detector,
        transcriber=transcriber,
        scheduler=scheduler,
        signals=signals,
        directory=directory,
        workers=workers,
    )


def paired_policy_receipt(candidate_cost=80):
    """Reuse the5.1 synthetic receipt fixture; no live metrics or inference."""
    from tests._gpu_cadence_cases import gpu_fixture

    receipt = gpu_fixture()
    for trial in receipt["trials"]:
        trial["runtime_identity_hash"] = "e" * 64
        for row in trial["device_samples"]:
            row["power_mw"] = 100 if trial["role"] == "baseline" else candidate_cost
    return receipt
