"""Isolated inference child: cached-only pinned adapter load, then serve jobs.

Run as ``python -m scarecrow.voice_inference_worker``. The offline environment
is set here, in the child, never in the serving process. A reader thread keeps
``cancel`` responsive while an adapter is inferring.
"""

from __future__ import annotations

import hashlib
import importlib
import math
import os
import sys
import threading
import time
from pathlib import Path

import numpy as np

from scarecrow.voice_inference_protocol import (
    ERR_BAD_REQUEST,
    ERR_CANCELLED,
    ERR_DIGEST_MISMATCH,
    ERR_INFERENCE,
    ERR_LOAD_FAILED,
    ERR_PIN_MISMATCH,
    JOB_EXCERPT,
    JOB_KINDS,
    JOB_LIVE,
    MAX_VECTOR_DIMS,
    AdapterPin,
    ProtocolError,
    decode,
    encode,
)

OFFLINE_ENV = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}


class JobCancelledError(Exception):
    """Raised by an adapter checkpoint when the job was cancelled."""


def apply_offline_env() -> None:
    """Force cached-only loading inside this process only."""
    os.environ.update(OFFLINE_ENV)


class SyntheticAdapter:
    """Deterministic stand-in adapter; never loads a model or touches network.

    ``params``: ``delay_s`` (cancellable sleep), ``crash_marker`` (path; the
    first inference creates it then hard-exits), ``crash_always``, ``identity``
    (override, for pin-mismatch tests), ``dims``.
    """

    def __init__(self, pin: AdapterPin) -> None:
        self.params = pin.params
        self.identity = tuple(
            self.params.get("identity", (pin.model_id, pin.revision, pin.config_digest))
        )
        self.load_env = {k: os.environ.get(k) for k in OFFLINE_ENV}

    def embed(self, samples, rate, channels, checkpoint) -> list[float]:
        """Return a digest-derived vector after cancellable synthetic delay."""
        deadline = time.monotonic() + float(self.params.get("delay_s", 0))
        while time.monotonic() < deadline:
            checkpoint()
            time.sleep(0.01)
        marker = self.params.get("crash_marker")
        if self.params.get("crash_always") or (marker and not Path(marker).exists()):
            if marker:
                Path(marker).write_text("crashed")
            os._exit(17)
        checkpoint()
        dims = int(self.params.get("dims", 8))
        mono = samples.reshape(-1, channels).mean(axis=1)
        chunks = np.array_split(mono, dims)
        vec = np.array([float(c.mean()) if c.size else 0.0 for c in chunks])
        return [float(x) for x in vec]


def synthetic_adapter(pin: AdapterPin) -> SyntheticAdapter:
    """Pin factory ``scarecrow.voice_inference_worker:synthetic_adapter``."""
    return SyntheticAdapter(pin)


def load_adapter(pin: AdapterPin):
    """Resolve ``module:factory`` in this child and enforce the exact pin."""
    module_name, _, factory_name = pin.adapter.partition(":")
    factory = getattr(importlib.import_module(module_name), factory_name)
    adapter = factory(pin)
    if tuple(adapter.identity) != (pin.model_id, pin.revision, pin.config_digest):
        raise PermissionError("adapter identity does not match pin")
    return adapter


class Worker:
    """Serial job loop with a concurrent control-reader thread."""

    def __init__(self, stdin, stdout) -> None:
        self.stdin, self.stdout = stdin, stdout
        self.cancelled: set[str] = set()
        self.current: str | None = None
        self.lock = threading.Lock()
        self.jobs: list[dict] = []
        self.wake = threading.Condition(self.lock)
        self.closed = False
        self.adapter = None

    def send(self, message: dict) -> None:
        """Write one frame and flush."""
        with self.lock:
            self.stdout.write(encode(message))
            self.stdout.flush()

    def reader(self) -> None:
        """Dispatch control frames; queue jobs; honour cancel immediately."""
        for line in self.stdin:
            try:
                msg = decode(line)
            except ProtocolError:
                self.send({"type": "error", "code": ERR_BAD_REQUEST, "job_id": None})
                continue
            with self.wake:
                if msg["type"] == "cancel":
                    self.cancelled.add(str(msg.get("job_id")))
                elif msg["type"] == "shutdown":
                    break
                else:
                    self.jobs.append(msg)
                self.wake.notify_all()
        with self.wake:
            self.closed = True
            self.wake.notify_all()

    def handle_load(self, msg: dict) -> None:
        """Set offline env, then load the pinned adapter."""
        try:
            pin = AdapterPin.from_dict(msg.get("pin"))
            apply_offline_env()
            self.adapter = load_adapter(pin)
        except PermissionError:
            self.send({"type": "error", "code": ERR_PIN_MISMATCH, "job_id": None})
            return
        except (ProtocolError, ImportError, AttributeError, OSError, ValueError):
            self.send({"type": "error", "code": ERR_LOAD_FAILED, "job_id": None})
            return
        env = {k: os.environ.get(k) for k in OFFLINE_ENV}
        self.send({"type": "loaded", "env": env})

    def handle_infer(self, msg: dict) -> None:
        """Verify the PCM file digest, run the adapter, report vector or error."""
        job = str(msg.get("job_id"))
        try:
            data = Path(msg["pcm_path"]).read_bytes()
            rate, channels = int(msg["sample_rate"]), int(msg["channels"])
            if hashlib.sha256(data).hexdigest() != msg["pcm_sha256"]:
                self.send({"type": "error", "code": ERR_DIGEST_MISMATCH, "job_id": job})
                return
            samples = np.frombuffer(data, dtype="<f4")
            kind = msg.get("job_kind", JOB_EXCERPT)
            if kind not in JOB_KINDS:
                raise ValueError("undeclared job kind")
            if self.adapter is None or channels not in (1, 2) or rate <= 0:
                raise ValueError("not ready")
        except (KeyError, OSError, ValueError, TypeError):
            self.send({"type": "error", "code": ERR_BAD_REQUEST, "job_id": job})
            return
        self.send({"type": "progress", "job_id": job, "fraction": 0.0})

        def checkpoint() -> None:
            with self.lock:
                if job in self.cancelled:
                    raise JobCancelledError

        try:
            if kind == JOB_LIVE:  # adapted onto this same child and adapter
                from scarecrow.live_diarization_worker import embed_live

                vector = embed_live(self.adapter, samples, rate, channels, checkpoint)
            else:
                vector = self.adapter.embed(samples, rate, channels, checkpoint)
            if (
                not vector
                or len(vector) > MAX_VECTOR_DIMS
                or not all(math.isfinite(x) for x in vector)
            ):
                raise ValueError("invalid vector")
        except JobCancelledError:
            self.send({"type": "error", "code": ERR_CANCELLED, "job_id": job})
            return
        except Exception:  # adapter boundary: report, never crash silently
            self.send({"type": "error", "code": ERR_INFERENCE, "job_id": job})
            return
        self.send({"type": "progress", "job_id": job, "fraction": 1.0})
        self.send(
            {
                "type": "result",
                "job_id": job,
                "vector": vector,
                "pcm_sha256": msg["pcm_sha256"],
            }
        )

    def run(self) -> None:
        """Serve until stdin closes or shutdown."""
        threading.Thread(target=self.reader, daemon=True).start()
        while True:
            with self.wake:
                while not self.jobs and not self.closed:
                    self.wake.wait()
                if not self.jobs:
                    return
                msg = self.jobs.pop(0)
                self.current = str(msg.get("job_id"))
                already = self.current in self.cancelled
            if msg["type"] == "load":
                self.handle_load(msg)
            elif msg["type"] == "infer":
                if already:
                    self.send(
                        {"type": "error", "code": ERR_CANCELLED, "job_id": self.current}
                    )
                else:
                    self.handle_infer(msg)
            else:
                self.send({"type": "error", "code": ERR_BAD_REQUEST, "job_id": None})


def main() -> int:
    """Child entry point."""
    Worker(sys.stdin.buffer, sys.stdout.buffer).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
