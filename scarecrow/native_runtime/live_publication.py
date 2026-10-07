"""Bounded live recording projection deltas published as ``recording_live`` events.

Wire shape (consumed later by the Swift client; every event payload carries):

``kind``
    ``delta`` (bounded canonical projection delta), ``resync`` (digests only;
    the consumer re-reads the document through the archive read command),
    ``rebind`` (stable ``recording_id`` moved to a new ``address``) or
    ``rejected`` (a guard refused the write; nothing was published).
``recording_id``, ``address``
    Stable identity and its current directory address.
``seq``
    Per recording, starts at 1, +1 for every delta/resync/rebind. The consumer
    applies a delta only when ``seq == last_seq + 1`` and, for appends, when
    ``base_prefix_digest`` and ``base_count`` equal its accepted prefix. A
    ``seq <= last_seq`` event is a duplicate/reconnect replay and is ignored;
    a larger ``seq`` (gap) or a digest mismatch means out of order, and the
    consumer must resync instead of guessing.
``generation``
    Capture generation. Older than the consumer's is stale and ignored; newer
    requires a resync.
``count``, ``prefix_digest``, ``base_count``, ``base_prefix_digest``
    Accepted live prefix after and before this event.
``status`` (``accepted`` | ``updated``), ``suppressed``
    Receipt of the guarded write and any machine fields blocked by human edits.
``delta``
    ``projection_delta`` output (``changed``, ``removed``, ``truncated``,
    ``base_projection_digest``, ``projection_digest``). A truncated delta does
    not advance the publisher base; the consumer resyncs.
``reason`` (``rejected`` / ``resync`` only)
    ``stale_generation``, ``changed_prefix``, ``truncated_tail``,
    ``out_of_order``, ``read_only`` or a caller supplied resync reason.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from scarecrow.recording_document import DocumentConflictError, DocumentReadOnlyError
from scarecrow.recording_document_live import (
    ChangedPrefixError,
    LiveRecording,
    LiveTurn,
    OutOfOrderError,
    StaleGenerationError,
    TruncatedTailError,
)
from scarecrow.transcript_projection import LiveTranscriptProjector

_REASONS = (
    (StaleGenerationError, "stale_generation"),
    (OutOfOrderError, "out_of_order"),
    (TruncatedTailError, "truncated_tail"),
    (ChangedPrefixError, "changed_prefix"),
    (DocumentReadOnlyError, "read_only"),
)


class _Stream:
    def __init__(self, live: LiveRecording, address: str) -> None:
        self.projector = LiveTranscriptProjector(live)
        self.address = address
        self.seq = 0


class LivePublisher:
    """Serialises live writes per runtime and emits guarded delta events."""

    def __init__(self, emit: Callable[..., object]) -> None:
        self._emit = emit
        self._lock = threading.Lock()
        self._streams: dict[str, _Stream] = {}

    def attach(self, live: LiveRecording, address: str) -> None:
        """Start publishing ``live`` (idempotent per recording)."""
        with self._lock:
            self._streams.setdefault(live.recording_id, _Stream(live, address))

    def detach(self, recording_id: str) -> None:
        with self._lock:
            self._streams.pop(recording_id, None)

    def drain(self) -> None:
        """Return once every in-flight publication has finished (no lock kept)."""
        with self._lock:
            pass

    def _send(self, rid: str, stream: _Stream, kind: str, **fields: object) -> dict:
        stream.seq += 1
        payload = {
            "kind": kind,
            "recording_id": rid,
            "address": stream.address,
            "seq": stream.seq,
            "generation": stream.projector.live.generation,
            **fields,
        }
        self._emit(**payload)
        return payload

    def _guarded(self, rid: str, action: Callable[[_Stream], dict]) -> dict:
        with self._lock:
            stream = self._streams[rid]
            live = stream.projector.live
            before = (live.count, live.prefix_digest)
            try:
                delta = action(stream)
            except (DocumentConflictError, DocumentReadOnlyError) as exc:
                reason = next(
                    (r for t, r in _REASONS if isinstance(exc, t)), "conflict"
                )
                return {"kind": "rejected", "recording_id": rid, "reason": reason}
            if delta["status"] == "duplicate":
                return {"kind": "duplicate", "recording_id": rid}
            body = {
                k: delta[k] for k in ("status", "count", "prefix_digest", "suppressed")
            }
            body["base_count"], body["base_prefix_digest"] = before
            return self._send(rid, stream, "delta", delta=delta, **body)

    def append(self, recording_id: str, turn: LiveTurn, **guards: object) -> dict:
        """Append one turn; returns the published payload or an explicit refusal."""
        return self._guarded(recording_id, lambda s: s.projector.append(turn, **guards))

    def update(
        self, recording_id: str, turn_id: str, fields: dict, *, generation: int
    ) -> dict:
        """Apply a machine update and publish the effective delta."""
        return self._guarded(
            recording_id,
            lambda s: s.projector.update(turn_id, fields, generation=generation),
        )

    def resync(self, recording_id: str, reason: str = "requested") -> dict:
        """Reset the delta base and publish digests so the consumer re-reads."""
        with self._lock:
            stream = self._streams[recording_id]
            projection = stream.projector.resync()
            live = stream.projector.live
            return self._send(
                recording_id,
                stream,
                "resync",
                reason=reason,
                count=live.count,
                prefix_digest=live.prefix_digest,
                projection_digest=projection["projection_digest"],
            )

    def resync_for_read(self, ref: str, reason: str = "document_read") -> dict | None:
        """Resync the live stream whose id or address is ``ref``; None if none."""
        with self._lock:
            rid = next(
                (r for r, s in self._streams.items() if ref == r or ref == s.address),
                None,
            )
        return None if rid is None else self._resync_if_attached(rid, reason)

    def resync_all(self, reason: str = "reconnect") -> list[dict]:
        """Resync every live stream (a consumer reconnected and lost its state)."""
        with self._lock:
            rids = list(self._streams)
        out = [self._resync_if_attached(r, reason) for r in rids]
        return [p for p in out if p is not None]

    def _resync_if_attached(self, rid: str, reason: str) -> dict | None:
        try:
            return self.resync(rid, reason)
        except KeyError:  # detached between lookup and resync
            return None

    def rebind(self, recording_id: str, address: str) -> dict | None:
        """Announce the stable recording's new address after a rename handoff."""
        with self._lock:
            stream = self._streams.get(recording_id)
            if stream is None:
                return None
            stream.address = address
            return self._send(recording_id, stream, "rebind")
