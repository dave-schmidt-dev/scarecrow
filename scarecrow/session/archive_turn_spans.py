"""Bounded authoritative turn-map journal, independent of UI projection eviction."""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections import deque
from pathlib import Path

from scarecrow.atomic_io import fsync_directory, full_fsync
from scarecrow.session_layout import (
    ARCHIVE_TURN_SPANS,
    ARCHIVE_TURN_SPANS_INCOMPLETE,
    state_dir,
)
from scarecrow.source_sample_clock import ClockEnvelope, canonical_digest, identity
from scarecrow.source_span_buffer import FrozenSpanMap

from .archive_spans import ArchiveSpanError, ArchiveUnavailableError

log = logging.getLogger(__name__)

JOURNAL_NAME = ARCHIVE_TURN_SPANS.name
MARKER_NAME = ARCHIVE_TURN_SPANS_INCOMPLETE.name
MAX_RECORD_BYTES = 256 * 1024
MAX_JOURNAL_BYTES = 128 * 1024 * 1024
MAX_PENDING_BYTES = 8 * 1024 * 1024
MAX_PENDING_TURNS = 32


def validate_turn_row(row, recording_id):
    """Validate exact immutable map schema and its existing canonical digest."""
    try:
        if (
            not isinstance(row, dict)
            or set(row) != {"version", "turn_id", "source_digest", "span_map"}
            or type(row["version"]) is not int
            or row["version"] != 1
        ):
            raise ValueError("invalid journal schema")
        identity(row["turn_id"], "turn_id")
        digest = row["source_digest"]
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise ValueError("invalid source digest")
        value = row["span_map"]
        if (
            not isinstance(value, dict)
            or set(value) != {"frozen", "spans", "digest"}
            or value["frozen"] is not True
            or not isinstance(value["spans"], list)
            or value["digest"] != canonical_digest(value["spans"])
        ):
            raise ValueError("invalid frozen map")
        spans = tuple(
            ClockEnvelope.from_dict(v, resource_incarnation="archive-journal")
            for v in value["spans"]
        )
        FrozenSpanMap(spans)
        if any(s.context.recording_id != recording_id for s in spans):
            raise ValueError("journal recording mismatch")
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise ArchiveSpanError("invalid turn journal row") from exc
    return row


def iter_archive_turn_spans(session_dir, recording_id, *, allow_incomplete=False):
    """Stream durable rows with bounded records; never infer missing maps.

    By default an incomplete journal (its marker still present) is unavailable
    as a whole. ``allow_incomplete`` is for read models that report each turn's
    own availability: every row yielded is still fully validated, a torn final
    line is dropped, and a turn without a row stays missing, never inferred.
    """
    directory = Path(session_dir)
    path = ARCHIVE_TURN_SPANS.at(directory)
    marker = ARCHIVE_TURN_SPANS_INCOMPLETE.at(directory)
    if (
        directory.is_symlink()
        or path.is_symlink()
        or (not allow_incomplete and marker.exists())
    ):
        raise ArchiveUnavailableError("turn journal incomplete")
    total, seen = 0, {}
    try:
        with path.open("rb") as handle:
            while True:
                data = handle.readline(MAX_RECORD_BYTES + 1)
                if not data:
                    break
                total += len(data)
                if (
                    allow_incomplete
                    and not data.endswith(b"\n")
                    and len(data) <= MAX_RECORD_BYTES
                ):
                    break  # torn tail of an interrupted writer
                if (
                    len(data) > MAX_RECORD_BYTES
                    or total > MAX_JOURNAL_BYTES
                    or not data.endswith(b"\n")
                ):
                    raise ArchiveSpanError("turn journal capacity/truncation")
                row = validate_turn_row(json.loads(data), recording_id)
                key = row["turn_id"]
                digest = canonical_digest(row)
                if key in seen:
                    if seen[key] != digest:
                        raise ArchiveSpanError("conflicting turn identity")
                    continue
                seen[key] = digest
                yield row
    except (OSError, ValueError, RecursionError) as exc:
        if isinstance(exc, ArchiveSpanError):
            raise
        raise ArchiveSpanError("invalid or absent turn journal") from exc


def load_archive_turn_spans(session_dir, recording_id):
    """Bounded convenience replay keyed by immutable turn ID."""
    return {
        row["turn_id"]: row
        for row in iter_archive_turn_spans(session_dir, recording_id)
    }


class ArchiveTurnJournal:
    """One session-owned asynchronous writer; producers never wait for disk.

    Timeout retains worker ownership and the incomplete marker; it never
    detaches a live worker or publishes completeness on late completion.
    """

    def __init__(self, session, recording_id):

        self.session, self.recording_id = session, recording_id
        self._condition = threading.Condition()
        self._queue = deque()
        self._pending_bytes = self._pending_turns = self._total = 0
        self._identities = {}
        self._closing = False
        self.error = None
        self.unavailable_reason = None
        self._closed = False
        directory = session.session_dir
        if ARCHIVE_TURN_SPANS.at(directory).exists():
            raise ArchiveSpanError("journal identity reuse")
        # The marker is what recovery trusts, so its bytes are synced too.
        with ARCHIVE_TURN_SPANS_INCOMPLETE.at(directory).open("w") as marker:
            marker.write("writer active\n")
            marker.flush()
            full_fsync(marker.fileno())
        with ARCHIVE_TURN_SPANS.at(directory).open("xb") as handle:
            handle.flush()
            full_fsync(handle.fileno())
        fsync_directory(state_dir(directory))
        self._thread = threading.Thread(
            target=self._run, name="archive-turn-journal", daemon=True
        )
        self._thread.start()

    def mark_unavailable(self, reason):
        """Record missing ancillary mapping without performing filesystem IO."""
        with self._condition:
            if not self._closing:
                self.unavailable_reason = self.unavailable_reason or reason

    def submit(self, turn_id, source_digest, span_map):
        """Return queued/duplicate/unavailable, without filesystem operations."""
        with self._condition:
            if self._closing:
                return "closed"
        try:
            row = validate_turn_row(
                dict(
                    version=1,
                    turn_id=turn_id,
                    source_digest=source_digest,
                    span_map=span_map,
                ),
                self.recording_id,
            )
            data = (
                json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n"
            ).encode()
            digest = canonical_digest(row)
        except (ValueError, TypeError, RecursionError):
            with self._condition:
                if self._closing:
                    return "closed"
                self.unavailable_reason = (
                    self.unavailable_reason or "invalid journal row"
                )
            return "unavailable"
        with self._condition:
            if self._closing:
                return "closed"
            old = self._identities.get(turn_id)
            if old is not None:
                if old == digest:
                    return "duplicate"
                self.error = self.error or "conflicting turn identity"
                return "unavailable"
            if (
                self.error
                or self._closed
                or len(data) > MAX_RECORD_BYTES
                or self._total + len(data) > MAX_JOURNAL_BYTES
                or self._pending_turns >= MAX_PENDING_TURNS
                or self._pending_bytes + len(data) > MAX_PENDING_BYTES
            ):
                self.unavailable_reason = (
                    self.unavailable_reason
                    or "journal capacity or lifecycle unavailable"
                )
                return "unavailable"
            self._identities[turn_id] = digest
            self._total += len(data)
            self._pending_turns += 1
            self._pending_bytes += len(data)
            self._queue.append(data)
            self._condition.notify()
            return "queued"

    def _run(self):

        try:
            # Hold only the journal condition for bookkeeping, never Session's
            # mutation lock during disk IO (Stop may own it while joining).
            journal = ARCHIVE_TURN_SPANS.at(self.session.session_dir)
            with journal.open("ab") as handle:
                while True:
                    with self._condition:
                        while not self._queue and not self._closing:
                            self._condition.wait()
                        if not self._queue:
                            break
                        data = self._queue.popleft()
                    handle.write(data)
                    handle.flush()
                    # One flush per finished turn on this thread; the bounded
                    # queue absorbs the ~11 ms drive-cache flush.
                    full_fsync(handle.fileno())
                    with self._condition:
                        self._pending_turns -= 1
                        self._pending_bytes -= len(data)
        except Exception:
            with self._condition:
                self.error = self.error or "journal write/fsync failed"
                self._queue.clear()
        finally:
            with self._condition:
                self._closed = True
                self._condition.notify_all()

    @property
    def worker_alive(self):
        """Live resource ownership, independent of extraction availability."""
        return self._thread.is_alive()

    def close(self, deadline):
        """Drain/join within the capture's absolute deadline; retain failures."""
        with self._condition:
            self._closing = True
            self._condition.notify_all()
        self._thread.join(max(0.0, deadline - time.monotonic()))
        if self._thread.is_alive():
            self.unavailable_reason = (
                self.unavailable_reason or "journal stop deadline exceeded"
            )
            raise ArchiveUnavailableError(self.unavailable_reason)
        if self.error or self.unavailable_reason:
            raise ArchiveUnavailableError(self.error or self.unavailable_reason)
        with self.session._mutation_lock:
            directory = self.session.session_dir
            if not directory.is_dir():
                # The recording was discarded or trashed under the journal; the
                # worker has joined, so there is nothing left to commit. Never
                # fail the caller (often the next Start) over a folder that is gone.
                log.warning(
                    "Archive turn journal closed after %s was removed", directory
                )
                return
            marker = ARCHIVE_TURN_SPANS_INCOMPLETE.at(directory)
            try:
                marker.unlink(missing_ok=True)
                fsync_directory(state_dir(directory))
            except OSError as exc:
                # Restore the unavailable fence if directory commit failed.
                with contextlib.suppress(OSError):
                    marker.write_text("journal directory commit failed\n")
                self.error = "journal directory commit failed"
                raise ArchiveUnavailableError(self.error) from exc
