"""Incremental ``live_speakers`` frames for a client that opts in at hello.

Each ``live_speakers`` event carries the session's whole speaker snapshot, so
its size grows with the transcript. A client whose hello lists
``live_speaker_deltas_v1`` instead gets ``live_speakers_delta`` frames that
carry only what changed since the previous ``live_speakers`` frame written to
that connection. The writer thread diffs at write time, against the frame it
last actually wrote, so a frame the bounded queue evicts never becomes a base.

A full frame is today's bytes, unchanged, and restarts the chain at revision
0. The first frame, a session change, every ``FULL_EVERY``-th frame and any
delta no smaller than the full frame are sent full. Clients without the
capability get only full frames.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from scarecrow.runtime_protocol import EventName

from .framing import BridgeProtocolError, encode_frame

CAPABILITY = "live_speaker_deltas_v1"
# A periodic full frame bounds how long a broken chain can go unnoticed.
FULL_EVERY = 32


def diff(base: Mapping[str, object], payload: Mapping[str, object]) -> dict:
    """The changes that turn ``base`` into ``payload``.

    A top-level value that is an object on both sides is patched by key;
    any other changed value is replaced whole.
    """
    changes: dict[str, object] = {}
    patches: dict[str, dict[str, object]] = {}
    for key, value in payload.items():
        if key not in base:
            changes[key] = value
            continue
        old = base[key]
        if old == value:
            continue
        if isinstance(old, dict) and isinstance(value, dict):
            patches[key] = {
                "set": {k: v for k, v in value.items() if k not in old or old[k] != v},
                "unset": [k for k in old if k not in value],
            }
        else:
            changes[key] = value
    return {
        "changes": changes,
        "removed": [key for key in base if key not in payload],
        "patches": patches,
    }


def apply(base: Mapping[str, object], delta: Mapping[str, object]) -> dict:
    """``base`` with ``delta`` applied; ``base`` itself is not changed."""
    removed = set(delta["removed"])
    payload = {key: value for key, value in base.items() if key not in removed}
    for key, patch in delta["patches"].items():
        value = {k: v for k, v in base[key].items() if k not in set(patch["unset"])}
        value.update(patch["set"])
        payload[key] = value
    payload.update(delta["changes"])
    return payload


class DeltaEncoder:
    """One connection's ``live_speakers`` chain; used only by its writer thread."""

    def __init__(self) -> None:
        self._session: object = None
        self._base: dict[str, object] | None = None
        self._revision = 0

    def encode(self, frame: bytes) -> bytes:
        """The bytes to write for one encoded full ``live_speakers`` frame."""
        # Diff the exact wire JSON: the base owns its data, and tuples or
        # other non-JSON shapes cannot make two equal frames look different.
        message = json.loads(frame)
        payload = message.get("payload")
        if not isinstance(payload, dict):
            return self._full(frame, None)
        session = payload.get("session_id")
        base = self._base
        if base is None or session != self._session or self._revision + 1 >= FULL_EVERY:
            return self._full(frame, payload)
        revision = self._revision + 1
        message["event"] = EventName.LIVE_SPEAKERS_DELTA.value
        message["payload"] = {
            "session_id": session,
            "base_revision": self._revision,
            "revision": revision,
            **diff(base, payload),
        }
        try:
            delta = encode_frame(message)
        except BridgeProtocolError:
            return self._full(frame, payload)
        if len(delta) >= len(frame):
            return self._full(frame, payload)
        self._base = payload
        self._revision = revision
        return delta

    def _full(self, frame: bytes, payload: dict[str, object] | None) -> bytes:
        self._session = None if payload is None else payload.get("session_id")
        self._base = payload
        self._revision = 0
        return bytes(frame)
