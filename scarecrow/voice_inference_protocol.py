"""Line-delimited JSON protocol between the supervisor and the inference child.

Frames are small control messages. PCM never travels inline: the parent writes
the canonical buffer to a private file and the child verifies its SHA-256.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

MAX_LINE_BYTES = 65536
MAX_VECTOR_DIMS = 4096

# Error codes shared by child and supervisor.
ERR_PIN_MISMATCH = "pin_mismatch"
ERR_LOAD_FAILED = "load_failed"
ERR_BAD_REQUEST = "bad_request"
ERR_DIGEST_MISMATCH = "digest_mismatch"
ERR_INFERENCE = "inference_failed"
ERR_CANCELLED = "cancelled"
ERR_DEADLINE = "deadline_exceeded"
ERR_CRASH = "worker_crashed"
ERR_QUEUE_FULL = "queue_full"
ERR_STOPPED = "stopped"

# Declared job kinds. Both run inside the one shared inference child.
JOB_EXCERPT = "excerpt_embed"
JOB_LIVE = "live_speaker_embed"
JOB_KINDS = frozenset({JOB_EXCERPT, JOB_LIVE})


class ProtocolError(ValueError):
    """A frame is malformed or exceeds the bounded line size."""


@dataclass(frozen=True)
class AdapterPin:
    """Pinned adapter identity; the loaded adapter must report exactly this."""

    adapter: str  # "module:factory" resolved only inside the child
    model_id: str
    revision: str
    config_digest: str
    params: dict = field(default_factory=dict, hash=False, compare=False)

    def as_dict(self) -> dict:
        """Return a JSON-safe mapping."""
        return {
            "adapter": self.adapter,
            "model_id": self.model_id,
            "revision": self.revision,
            "config_digest": self.config_digest,
            "params": dict(self.params),
        }

    @classmethod
    def from_dict(cls, raw: object) -> AdapterPin:
        """Validate and build a pin from untrusted JSON."""
        if not isinstance(raw, dict):
            raise ProtocolError("pin must be an object")
        keys = ("adapter", "model_id", "revision", "config_digest")
        if not all(isinstance(raw.get(k), str) and raw[k] for k in keys):
            raise ProtocolError("pin fields must be non-empty strings")
        params = raw.get("params", {})
        if not isinstance(params, dict):
            raise ProtocolError("pin params must be an object")
        return cls(*(raw[k] for k in keys), params=params)


def encode(message: dict) -> bytes:
    """Encode one bounded frame."""
    line = json.dumps(message, sort_keys=True, separators=(",", ":")).encode()
    if len(line) + 1 > MAX_LINE_BYTES:
        raise ProtocolError("frame exceeds line limit")
    return line + b"\n"


def decode(line: bytes | str) -> dict:
    """Decode one frame; reject oversize, non-object, or untyped frames."""
    raw = line.encode() if isinstance(line, str) else line
    if len(raw) > MAX_LINE_BYTES:
        raise ProtocolError("frame exceeds line limit")
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ProtocolError("invalid JSON frame") from exc
    if not isinstance(value, dict) or not isinstance(value.get("type"), str):
        raise ProtocolError("frame must be an object with a type")
    return value
