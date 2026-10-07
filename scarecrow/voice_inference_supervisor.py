"""Serving-side supervisor for the isolated inference child.

Every public method returns without waiting on inference: ``submit`` is a
bounded enqueue, ``status``/``cancel``/``stop`` only take a short lock. A
single background thread owns the child process. The serving process never
imports an adapter, loads a model, or changes its own environment.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from scarecrow.voice_excerpt_audio import CanonicalPCM
from scarecrow.voice_inference_protocol import (
    ERR_CANCELLED,
    ERR_CRASH,
    ERR_DEADLINE,
    ERR_LOAD_FAILED,
    ERR_QUEUE_FULL,
    ERR_STOPPED,
    JOB_EXCERPT,
    JOB_KINDS,
    AdapterPin,
    ProtocolError,
    decode,
    encode,
)

TERMINAL = frozenset({"done", "failed", "cancelled"})


class QueueFullError(RuntimeError):
    """The bounded job queue has no room."""


# Names the child needs to start the venv interpreter and find cached models.
# Anything else (tokens, API keys, cloud credentials) stays in the parent.
_ENV_ALLOW = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "HF_HOME",
        "HF_HUB_CACHE",
        "XDG_CACHE_HOME",
    }
)


def child_environment(parent) -> dict[str, str]:
    """Explicit allowlisted environment for the inference child."""
    return {k: v for k, v in parent.items() if k in _ENV_ALLOW or k.startswith("LC_")}


@dataclass
class JobRecord:
    """Mutable job state guarded by the supervisor lock."""

    job_id: str
    pcm: CanonicalPCM
    state: str = "queued"
    progress: float = 0.0
    attempts: int = 0
    kind: str = JOB_EXCERPT
    vector: list[float] | None = None
    error: str | None = None
    done: threading.Event = field(default_factory=threading.Event)


class VoiceInferenceSupervisor:
    """Bounded queue, deadline, cancel, retry, and crash handling for one child."""

    def __init__(
        self,
        pin: AdapterPin,
        *,
        max_queue: int = 4,
        job_deadline_s: float = 30.0,
        load_deadline_s: float = 30.0,
        cancel_grace_s: float = 1.0,
        max_attempts: int = 2,
        python: str | None = None,
    ) -> None:
        self.pin = pin
        self.max_queue, self.job_deadline_s = max_queue, job_deadline_s
        self.load_deadline_s, self.cancel_grace_s = load_deadline_s, cancel_grace_s
        self.max_attempts = max_attempts
        self._python = python or sys.executable
        self._lock = threading.Lock()
        self._jobs: dict[str, JobRecord] = {}
        self._queue: queue.Queue[JobRecord] = queue.Queue()
        self._seq = 0
        self._stopped = False
        self._proc: subprocess.Popen | None = None
        self._frames: queue.Queue = queue.Queue()
        self._tmp = Path(tempfile.mkdtemp(prefix="scarecrow-voice-"))
        self._tmp.chmod(0o700)
        self.child_env: dict | None = None
        self.spawns = 0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    # -- serving-side API: never blocks on inference -----------------------
    def submit(self, pcm: CanonicalPCM, *, kind: str = JOB_EXCERPT) -> str:
        """Enqueue a job or raise ``QueueFullError``/``RuntimeError`` immediately."""
        if kind not in JOB_KINDS:
            raise ValueError("undeclared job kind")
        with self._lock:
            if self._stopped:
                raise RuntimeError(ERR_STOPPED)
            active = sum(1 for j in self._jobs.values() if j.state not in TERMINAL)
            if active >= self.max_queue:
                raise QueueFullError(ERR_QUEUE_FULL)
            self._seq += 1
            job = JobRecord(f"job-{self._seq}", pcm, kind=kind)
            self._jobs[job.job_id] = job
        self._queue.put(job)
        return job.job_id

    def status(self) -> dict:
        """Snapshot of all jobs without touching the child."""
        with self._lock:
            return {
                "stopped": self._stopped,
                "jobs": {
                    j.job_id: {
                        "state": j.state,
                        "progress": j.progress,
                        "attempts": j.attempts,
                        "kind": j.kind,
                        "error": j.error,
                    }
                    for j in self._jobs.values()
                },
            }

    def cancel(self, job_id: str) -> bool:
        """Request cancel; queued jobs finish immediately, running jobs next poll."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state in TERMINAL:
                return False
            if job.state == "queued":
                self._finish(job, "cancelled", ERR_CANCELLED)
            else:
                job.state = "cancelling"
                proc = self._proc
                if proc and proc.stdin:
                    try:
                        proc.stdin.write(encode({"type": "cancel", "job_id": job_id}))
                        proc.stdin.flush()
                    except (OSError, ValueError):
                        pass
            return True

    def job(self, job_id: str) -> JobRecord | None:
        """Return the job record, if any (read-only use by callers)."""
        return self._jobs.get(job_id)

    def result(self, job_id: str, timeout: float) -> JobRecord:
        """Wait (bounded) for a terminal state; the caller picks the thread."""
        job = self._jobs[job_id]
        job.done.wait(timeout)
        return job

    def stop(self) -> None:
        """Cancel everything, kill the child, remove scratch; bounded and idempotent."""
        with self._lock:
            self._stopped = True
            for job in self._jobs.values():
                if job.state not in TERMINAL:
                    self._finish(job, "cancelled", ERR_STOPPED)
            proc = self._proc
        self._queue.put(None)  # type: ignore[arg-type]
        if proc:
            self._kill(proc)
        self._thread.join(timeout=self.cancel_grace_s + 2)
        shutil.rmtree(self._tmp, ignore_errors=True)

    # -- internals ---------------------------------------------------------
    def _finish(self, job: JobRecord, state: str, error: str | None = None) -> None:
        job.state, job.error = state, error
        job.done.set()

    def _kill(self, proc: subprocess.Popen) -> None:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass

    def _spawn(self) -> bool:
        proc = subprocess.Popen(
            [self._python, "-m", "scarecrow.voice_inference_worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parents[1]),
            env=child_environment(os.environ),  # child sets its own offline env
        )
        self.spawns += 1
        frames: queue.Queue = queue.Queue()

        def pump() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                try:
                    frames.put(decode(line))
                except ProtocolError:
                    continue
            frames.put(None)

        threading.Thread(target=pump, daemon=True).start()
        with self._lock:
            self._proc, self._frames = proc, frames
        proc.stdin.write(
            encode({"type": "load", "job_id": "load", "pin": self.pin.as_dict()})
        )
        proc.stdin.flush()
        frame = self._next(self.load_deadline_s)
        if frame and frame.get("type") == "loaded":
            self.child_env = frame.get("env")
            return True
        self._kill(proc)
        return False

    def _next(self, timeout: float):
        try:
            return self._frames.get(timeout=max(timeout, 0))
        except queue.Empty:
            return "timeout"

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            with self._lock:
                if job.state != "queued":
                    continue
            self._execute(job)

    def _execute(self, job: JobRecord) -> None:
        while True:
            with self._lock:
                if self._stopped:
                    return
                job.attempts += 1
                job.state = "running"
            if not self._alive() and not self._spawn():
                with self._lock:
                    self._finish(job, "failed", ERR_LOAD_FAILED)
                return
            outcome = self._infer_once(job)
            if outcome == "retry" and job.attempts < self.max_attempts:
                continue
            if outcome == "retry":
                outcome = ERR_CRASH
            with self._lock:
                if not job.done.is_set():
                    if outcome == "ok":
                        self._finish(job, "done")
                    elif outcome == ERR_CANCELLED:
                        self._finish(job, "cancelled", ERR_CANCELLED)
                    else:
                        self._finish(job, "failed", outcome)
            return

    def _infer_once(self, job: JobRecord) -> str:
        path = self._tmp / f"{job.job_id}-{job.attempts}.pcm"
        path.write_bytes(job.pcm.data)
        meta = job.pcm.metadata
        proc = self._proc
        assert proc is not None and proc.stdin is not None
        try:
            proc.stdin.write(
                encode(
                    {
                        "type": "infer",
                        "job_id": job.job_id,
                        "job_kind": job.kind,
                        "pcm_path": str(path),
                        "pcm_sha256": meta.sha256,
                        "sample_rate": meta.sample_rate,
                        "channels": meta.channels,
                    }
                )
            )
            proc.stdin.flush()
        except (OSError, ValueError):
            path.unlink(missing_ok=True)
            return "retry"
        deadline = time.monotonic() + self.job_deadline_s
        cancel_at: float | None = None
        try:
            while True:
                with self._lock:
                    if job.done.is_set():  # stop() already finalized it
                        return ERR_STOPPED
                    cancelling = job.state == "cancelling"
                if cancelling and cancel_at is None:
                    cancel_at = time.monotonic() + self.cancel_grace_s
                limit = cancel_at if cancel_at is not None else deadline
                frame = self._next(min(0.05, max(limit - time.monotonic(), 0)))
                if frame == "timeout":
                    if time.monotonic() >= limit:
                        self._kill(proc)
                        return ERR_CANCELLED if cancel_at is not None else ERR_DEADLINE
                    continue
                if frame is None:
                    return ERR_CANCELLED if cancel_at is not None else "retry"
                kind = frame.get("type")
                if kind == "progress" and frame.get("job_id") == job.job_id:
                    with self._lock:
                        job.progress = float(frame.get("fraction", 0.0))
                elif kind == "result" and frame.get("job_id") == job.job_id:
                    if frame.get("pcm_sha256") != meta.sha256:
                        return "digest_mismatch"
                    with self._lock:
                        job.vector = [float(x) for x in frame["vector"]]
                    return "ok"
                elif kind == "error" and frame.get("job_id") == job.job_id:
                    return str(frame.get("code", "inference_failed"))
        finally:
            path.unlink(missing_ok=True)
