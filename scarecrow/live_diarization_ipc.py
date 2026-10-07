"""Declared live-job contract between the live scheduler and the shared child.

Only ``live_speaker_embed`` jobs over local, digest-bound PCM files may cross
the pipe, next to the shared 3.2 ``load``/``infer``/``cancel`` frames. Nothing
here loads a model or starts a process, and nothing may change the parent
environment or network policy. Capture callbacks are marked so any blocking
entry point can refuse them with an explicit rejection.
"""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from scarecrow.voice_excerpt_audio import CanonicalPCM
from scarecrow.voice_inference_protocol import JOB_KINDS, JOB_LIVE

LIVE_MAX_SECONDS = 10
MAX_ID_BYTES = 128
_SHA = re.compile(r"[0-9a-f]{64}")
_FRAME_KEYS = {
    "load": {"type", "job_id", "pin"},
    "cancel": {"type", "job_id"},
    "shutdown": {"type"},
    "infer": {
        "type",
        "job_id",
        "job_kind",
        "pcm_path",
        "pcm_sha256",
        "sample_rate",
        "channels",
    },
}

REJECT_CALLBACK = "callback_thread"
REJECT_ENVIRONMENT = "parent_environment_immutable"
REJECT_UNDECLARED = "undeclared_job"
REJECT_BACKLOG = "backlog_full"
REJECT_STOPPED = "stopped"


class IPCError(ValueError):
    """A live job or wire frame is outside the declared local contract."""


_state = threading.local()


@contextmanager
def capture_callback():
    """Mark the current thread as a capture callback (nesting allowed)."""
    _state.depth = getattr(_state, "depth", 0) + 1
    try:
        yield
    finally:
        _state.depth -= 1


def in_capture_callback() -> bool:
    """True while the calling thread is inside a capture callback."""
    return getattr(_state, "depth", 0) > 0


@dataclass(frozen=True)
class Decision:
    """Outcome of a scheduling request; rejection is explicit, never silent."""

    accepted: bool
    reason: str = ""


@dataclass(frozen=True)
class LiveJob:
    """One declared live speaker job with run-scoped identity and a deadline."""

    run_id: str
    turn_id: str
    source: str
    config_digest: str
    pcm: CanonicalPCM
    human_revision: int = 0
    kind: str = JOB_LIVE


def _text(value: object, name: str) -> None:
    if not isinstance(value, str) or not 0 < len(value.encode()) <= MAX_ID_BYTES:
        raise IPCError(f"{name} must be a bounded non-empty string")


def validate_job(job: LiveJob) -> None:
    """Reject anything outside the declared live job shape."""
    if job.kind not in JOB_KINDS or job.kind != JOB_LIVE:
        raise IPCError("undeclared job kind")
    for name in ("run_id", "turn_id", "source", "config_digest"):
        _text(getattr(job, name), name)
    if job.source not in ("mic", "sys"):
        raise IPCError("source must be mic or sys")
    if type(job.human_revision) is not int or job.human_revision < 0:
        raise IPCError("human_revision must be a non-negative integer")


def validate_frame(frame: dict, scratch: Path | None = None) -> None:
    """Check one parent-to-child frame is declared, bounded and local."""
    kind = frame.get("type")
    if kind not in _FRAME_KEYS or set(frame) != _FRAME_KEYS[kind]:
        raise IPCError("undeclared frame shape")
    if kind != "infer":
        return
    if frame["job_kind"] not in JOB_KINDS:
        raise IPCError("undeclared job kind")
    path = str(frame["pcm_path"])
    if "://" in path or not path.startswith("/"):
        raise IPCError("pcm_path must be a local absolute path")
    if scratch is not None and Path(path).parent != scratch:
        raise IPCError("pcm_path outside the private scratch directory")
    if not _SHA.fullmatch(str(frame["pcm_sha256"])):
        raise IPCError("pcm_sha256 must be SHA-256")
