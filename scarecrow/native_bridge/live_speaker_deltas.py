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

A resumed live fold stamps its assignments (``TrackedAssignments``) with the
lines it changed, so for those frames the writer builds the same delta from
the changed lines and the few small fields alone: no parse of the frame and
no pass over every line. A stamped frame that does not follow the last one
written (another fold run, an evicted run) goes full. Frames without a stamp
(roster mode, a refold the bridge cannot relate) take the parse-and-diff path.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from scarecrow.live_speaker_assignments import TrackedAssignments
from scarecrow.runtime_protocol import EventName

from .framing import BridgeProtocolError, encode_frame

CAPABILITY = "live_speaker_deltas_v1"
# A periodic full frame bounds how long a broken chain can go unnoticed.
FULL_EVERY = 32


def diff(base: Mapping[str, object], payload: Mapping[str, object]) -> dict:
    """The changes that turn ``base`` into ``payload``.

    A top-level value that is an object on both sides is patched by key;
    any other changed value is replaced whole. Removed keys are listed sorted,
    as the sorted wire JSON of ``base`` lists them.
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
                "unset": sorted(k for k in old if k not in value),
            }
        else:
            changes[key] = value
    return {
        "changes": changes,
        "removed": sorted(key for key in base if key not in payload),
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
        # Observable work counter (tests): frames diffed whole.
        self.full_diffs = 0

    def encode(
        self, frame: bytes, message: Mapping[str, object] | None = None
    ) -> bytes:
        """The bytes to write for one encoded full ``live_speakers`` frame.

        ``message`` is the mapping ``frame`` encodes; with stamped assignments
        it lets the delta skip the frame's parse and whole diff.
        """
        payload = message.get("payload") if isinstance(message, Mapping) else None
        if isinstance(payload, Mapping) and isinstance(
            payload.get("assignments"), TrackedAssignments
        ):
            return self._encode_stamped(frame, message, payload)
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
        self.full_diffs += 1
        delta = self._delta(frame, message, session, diff(base, payload))
        if delta is None:
            return self._full(frame, payload)
        self._base = payload
        return delta

    def _encode_stamped(self, frame, message, payload) -> bytes:
        assignments = payload["assignments"]
        # The other fields are small; as wire JSON they compare as the client's.
        rest = json.loads(
            json.dumps(
                {k: v for k, v in payload.items() if k != "assignments"},
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        current = {**rest, "assignments": assignments}
        session = payload.get("session_id")
        base = self._base
        if base is None or session != self._session or self._revision + 1 >= FULL_EVERY:
            return self._full(frame, current)
        old = base.get("assignments")
        if not isinstance(old, dict):
            self.full_diffs += 1
            changes = diff(base, current)
        else:
            changes = diff({k: v for k, v in base.items() if k != "assignments"}, rest)
            patch = assignments.patch_from(old)
            if patch is None:  # not the same fold run: compare every line
                self.full_diffs += 1
                patch = diff({"a": old}, {"a": assignments})["patches"].get("a")
            if patch is not None and (patch["set"] or patch["unset"]):
                changes["patches"]["assignments"] = patch
        delta = self._delta(frame, message, session, changes)
        if delta is None:
            return self._full(frame, current)
        self._base = current
        return delta

    def _delta(self, frame, message, session, changes) -> bytes | None:
        """The delta frame for ``changes``, or None when full is no larger."""
        revision = self._revision + 1
        body = {key: value for key, value in message.items() if key != "payload"}
        body["event"] = EventName.LIVE_SPEAKERS_DELTA.value
        body["payload"] = {
            "session_id": session,
            "base_revision": self._revision,
            "revision": revision,
            **changes,
        }
        try:
            delta = encode_frame(body)
        except BridgeProtocolError:
            return None
        if len(delta) >= len(frame):
            return None
        self._revision = revision
        return delta

    def _full(self, frame: bytes, payload: dict[str, object] | None) -> bytes:
        self._session = None if payload is None else payload.get("session_id")
        self._base = payload
        self._revision = 0
        return bytes(frame)
