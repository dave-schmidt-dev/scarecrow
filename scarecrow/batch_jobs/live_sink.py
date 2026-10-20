"""Mirrors a session's transcript lines into a LivePublisher and attaches span maps.

Every line the session writes to ``transcript.jsonl`` is appended, in file
order and byte form, to a ``LiveRecording``; the live prefix digest and entry
ids therefore equal those of a re-read of the file. A transcript turn's frozen
span map arrives later (after STT) and is published as a machine update on the
turn that was mirrored when its line was persisted.

The sink exists only when a publisher is injected; without one the batch
coordinator's ``on_turn`` binding stays ``None`` and the TUI path is unchanged.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from typing import TYPE_CHECKING

from scarecrow.recording_document_live import LiveRecording, LiveTurn

from .turn_clock import BatchTurn, span_map_for_recording

if TYPE_CHECKING:
    from scarecrow.native_runtime.live_publication import LivePublisher

log = logging.getLogger(__name__)
NO_PCM_LOG = "Live speaker detection skipped turns without PCM: no_pcm=%d"


def document_entry_id(turn_id: str) -> str:
    """Document entry id (``line_<index>``) of the mirrored line ``line-<index>``.

    The mirror replays every ``transcript.jsonl`` line from the start, so the
    live count at append equals the line's file index, which is exactly what
    ``recording_document_io.parse_source_entries`` names ``line_<index>``.
    """
    return "line_" + turn_id.removeprefix("line-")


class PersistedEvents:
    """Bounded index from persisted transcript events to their live turn ids."""

    def __init__(self, limit: int = 64) -> None:
        self._items: deque[tuple[dict, str]] = deque(maxlen=limit)
        self._lock = threading.Lock()

    def record(self, event: dict, turn_id: str) -> None:
        with self._lock:
            self._items.append((event, turn_id))

    def clear(self) -> None:
        """Forget every pending line id (a recording ended)."""
        with self._lock:
            self._items.clear()

    def take(self, turn: BatchTurn) -> str | None:
        """Pop the oldest persisted event matching ``turn``; return its turn id."""
        with self._lock:
            for item in self._items:
                event = item[0]
                if (
                    event.get("source") == turn.source
                    and event.get("elapsed") == turn.elapsed
                    and event.get("text") == turn.text
                ):
                    self._items.remove(item)
                    return item[1]
        return None


class LiveTurnSink:
    """Publishes a completed turn's span map on its already-mirrored line."""

    def __init__(
        self,
        publisher: LivePublisher,
        live: LiveRecording,
        persisted: PersistedEvents,
        detector=None,
        journal=None,
    ) -> None:
        self._journal = journal
        self._publisher, self._live, self._persisted = publisher, live, persisted
        self._detector = detector
        self._lock = threading.Lock()
        self._accepting = True
        self.no_pcm = 0  # persisted turns that reached detection without PCM

    def __call__(self, turn: BatchTurn) -> dict:
        """Publish ``turn``'s span map; a turn never persisted publishes nothing."""
        with self._lock:
            live = self._live
            if not self._accepting:
                return {"kind": "sealed", "recording_id": live.recording_id}
            turn_id = self._persisted.take(turn)
            if turn_id is None:
                return {"kind": "unpersisted", "recording_id": live.recording_id}
            journal_status = None
            try:
                span_map = span_map_for_recording(turn.span_map, live.recording_id)
            except Exception:
                span_map = None
                journal_status = "unavailable"
                self._archive_unavailable("invalid producer turn map")
                log.debug("live turn map conversion failed", exc_info=True)
            if span_map is None:
                result = {"kind": "no_span_map", "recording_id": live.recording_id}
                if self._journal is not None:
                    journal_status = "unavailable"
                    self._archive_unavailable("persisted turn has no archive map")
            else:
                span_map, journal_status = self._archive_map(turn_id, span_map)
                try:
                    result = self._publisher.update(
                        live.recording_id,
                        turn_id,
                        {"span_map": span_map},
                        generation=live.generation,
                    )
                except Exception:
                    journal_status = "unavailable"
                    self._archive_unavailable("turn span publication failed")
                    log.debug("live turn span publication failed", exc_info=True)
                    result = {
                        "kind": "span_publication_unavailable",
                        "recording_id": live.recording_id,
                    }
            if journal_status is not None:
                result = dict(result, archive_span_status=journal_status)
            if self._detector is not None and turn.pcm is None:
                self.no_pcm += 1
            elif self._detector is not None:
                try:  # non-blocking hand-off; detection never fails a turn
                    self._submit_detection(document_entry_id(turn_id), turn)
                except Exception:
                    log.debug("live speaker hand-off failed", exc_info=True)
            return result

    def _archive_unavailable(self, reason):
        if self._journal is not None:
            try:
                self._journal.mark_unavailable(reason)
            except Exception:
                log.debug("archive availability hand-off failed", exc_info=True)

    def _archive_map(self, turn_id, original):
        """Ancillary failures retain the original live publication hand-off."""
        from scarecrow.source_sample_clock import ClockEnvelope
        from scarecrow.source_span_buffer import (
            FrozenSpanMap,
            compact_acknowledged_spans,
        )

        try:
            compacted = compact_acknowledged_spans(
                FrozenSpanMap(
                    tuple(
                        ClockEnvelope.from_dict(e, resource_incarnation="turn-journal")
                        for e in original["spans"]
                    )
                )
            ).to_dict()
            status = None
            if self._journal is not None:
                digest = self._live._line_digests.get(turn_id)
                if digest is None:
                    raise ValueError("turn source digest unavailable")
                status = self._journal.submit(turn_id, digest, compacted)
                if status not in {"queued", "duplicate"}:
                    self._archive_unavailable("turn journal hand-off unavailable")
            return compacted, status
        except Exception:
            self._archive_unavailable("turn archive map unavailable")
            log.debug("turn archive mapping failed", exc_info=True)
            return original, "unavailable"

    def seal(self, deadline):
        """Fence admission, then join in-flight publication within Stop's budget."""
        import time

        from scarecrow.session.archive_spans import ArchiveUnavailableError

        self._accepting = False
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise ArchiveUnavailableError("turn publication remains in flight")
        self._lock.release()

    def _submit_detection(self, entry_id: str, turn: BatchTurn) -> None:
        """Hand one persisted turn to detection; words travel only when present."""
        extra = {"words": turn.words} if turn.words else {}
        self._detector.submit(
            entry_id, turn.source, turn.pcm, turn.sample_rate, **extra
        )


class LiveSessionBinder:
    """Executor-lifetime ``on_turn`` target bound to one active recording at a time.

    The batch coordinator captures ``on_turn`` when it is built; the binder is
    that stable callable, and ``begin``/``end`` swap the per-recording state.
    """

    def __init__(
        self,
        publisher: LivePublisher,
        detector=None,
        enrichment=None,
    ) -> None:
        self._publisher = publisher
        self.enrichment = enrichment
        self.detector = detector  # LiveSpeakerDetector, or None when disabled
        self._persisted = PersistedEvents()
        self._sink: LiveTurnSink | None = None
        self._live: LiveRecording | None = None
        self._session: object | None = None
        self._diverged = False

    def begin(self, recording_id: str, address: str, session, generation: int = 0):
        """Attach a live recording and mirror ``session``'s file lines into it."""
        validate = getattr(session, "validate_archive_attachment", None)
        if callable(validate):
            validate(recording_id)
        if self._session is session and self._live is not None:
            if (self._live.recording_id, self._live.generation) != (
                recording_id,
                generation,
            ):
                raise ValueError("live session attachment identity changed")
            return
        self.end()
        live = LiveRecording(recording_id, generation)
        begin_archive = getattr(session, "begin_archive_spans", None)
        if callable(begin_archive):
            begin_archive(recording_id)
        self._publisher.attach(live, address)
        self._live, self._session, self._diverged = live, session, False
        self._sink = LiveTurnSink(
            self._publisher,
            live,
            self._persisted,
            self.detector,
            getattr(session, "archive_turn_journal", None),
        )
        session._archive_turn_admission_sealer = self._sink.seal
        if self.enrichment is not None:
            self.enrichment.attach(
                recording_id,
                address,
                lambda keys: self._enrichment_sources(live, keys),
                session=session,
            )
        session.observe_events(self._mirror)
        if self.detector is not None:
            try:
                self.detector.begin(session.session_dir)
            except Exception:
                log.warning("Live speaker detection did not start", exc_info=True)

    @property
    def live_recording_id(self) -> str | None:
        """Stable id of the recording currently being mirrored, if any."""
        return None if self._live is None else self._live.recording_id

    def end(self, deadline=None) -> None:
        import time

        deadline = time.monotonic() + 5.0 if deadline is None else deadline
        session, live, sink = self._session, self._live, self._sink
        if sink is not None:
            sink.seal(deadline)
        if session is not None:
            drain = getattr(session, "drain_archive_spans", None)
            if callable(drain):
                drain(deadline)
        if sink is not None and sink.no_pcm:
            log.warning(NO_PCM_LOG, sink.no_pcm)
        if session is not None:
            try:
                session.observe_events(None)
            except Exception:
                log.exception("Could not detach transcript observer")
        if live is not None:
            self._publisher.detach(live.recording_id)
        self._session = self._live = self._sink = None
        # Line ids are per recording; a later recording must never adopt them.
        self._persisted.clear()
        if self.detector is not None:
            self.detector.end()  # bounded; never raises

    def _mirror(self, event: dict, raw: bytes) -> None:
        """Append one persisted line (called under the session write lock)."""
        live = self._live
        if live is None or self._diverged:
            return
        turn_id = f"line-{live.count}"
        result = self._publisher.append(
            live.recording_id,
            LiveTurn(turn_id, event, raw=raw),
            generation=live.generation,
            expected_count=live.count,
            expected_prefix_digest=live.prefix_digest,
        )
        if result.get("kind") != "delta":
            # The live prefix can no longer equal the file: stop mirroring and
            # tell the consumer to re-read the archive document.
            self._diverged = True
            log.warning("Live mirror diverged (%s); resyncing", result.get("reason"))
            self._publisher.resync(live.recording_id, "mirror_failed")
        elif event.get("type") == "transcript":
            self._persisted.record(event, turn_id)
            if self.enrichment is not None:
                self.enrichment.enqueue(
                    live.recording_id,
                    f"line_{live.count - 1}",
                    live.count,
                    live.prefix_digest,
                )

    def _enrichment_sources(self, live, keys):
        """Read selected immutable entries under the existing publisher lock."""
        with self._publisher._lock:
            index = live.projection_index()
            return live.prefix_digest, {
                key: dict(value)
                for key in keys
                if (value := index.value(key)) is not None
            }

    def __call__(self, turn: BatchTurn) -> dict | None:
        sink = self._sink
        return None if sink is None else sink(turn)
