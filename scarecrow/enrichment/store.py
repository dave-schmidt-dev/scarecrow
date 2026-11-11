"""Bounded recording sidecar with source binding and guarded decisions."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from scarecrow.recording_document import validate_session_address
from scarecrow.session.rename_handoff import RecordingFence
from scarecrow.session_layout import (
    ENRICHMENT,
    ENRICHMENT_LOCK,
    open_state_dir_fd,
    state_dir,
)

from .catalog import exclusive_file_lock
from .codec import serialize_document as _serialize
from .matching import is_exact_alias_span, stable_reference_id, validate_span
from .models import (
    CatalogSnapshot,
    DecisionEvent,
    EnrichmentDocument,
    EnrichmentItem,
    SourceEntry,
)
from .validation import (
    MAX_DECISION_COMMAND_ID,
    MAX_DECISION_HISTORY,
    MAX_DISPLAY_NAME_BYTES,
    MAX_ENTRY_TEXT_BYTES,
    MAX_ITEMS,
    MAX_LINES_PER_TICK,
    MAX_METADATA_FIELDS,
    MAX_METADATA_KEY_BYTES,
    MAX_METADATA_VALUE_BYTES,
    MAX_PROPOSALS_PER_TICK,
    MAX_SIDECAR_BYTES,
    EnrichmentCapacityError,
    EnrichmentConflictError,
    EnrichmentError,
    atomic_publish,
    parse_enrichment_document,
    read_regular_file,
    validate_catalog_snapshot,
    validate_digest,
    validate_https_url,
    validate_identifier,
    validate_source_text,
    validate_text,
)

SIDECAR_FILENAME = ENRICHMENT.name
SIDECAR_LOCK_FILENAME = ENRICHMENT_LOCK.name


@dataclass(frozen=True, slots=True)
class LoadResult:
    """Explicit sidecar load state, including stale and malformed evidence."""

    status: str
    document: EnrichmentDocument | None = None
    error: str | None = None


class EnrichmentStore:
    """Store one recording's separate local enrichment sidecar under Trash admission."""

    def __init__(
        self,
        recordings_root: Path | str,
        address: str,
        recording_id: str,
        *,
        publication_guard=None,
        fence_identity=None,
    ) -> None:
        """Bind sidecar operations to a validated recording address and stable ID."""
        self.recordings_root = Path(recordings_root).expanduser().resolve(strict=True)
        self.address = address
        validate_identifier(recording_id, "recording ID")
        self.recording_id = recording_id
        self.fence_identity = fence_identity or recording_id
        self.directory = validate_session_address(self.recordings_root, address)
        self.fence = RecordingFence(self.recordings_root)
        self.publication_guard = publication_guard or contextlib.nullcontext
        self._permits = threading.local()

    @contextlib.contextmanager
    def _guard(self, *, write: bool):
        """Hold the shared Trash lease and pinned recording directory descriptor."""
        with self.fence.acquire(self.address, identity=self.fence_identity) as permit:
            if permit.identity != self.fence_identity:
                raise EnrichmentConflictError("recording stable identity changed")
            permit.check_current()
            previous = getattr(self._permits, "current", None)
            self._permits.current = permit
            directory = validate_session_address(self.recordings_root, self.address)
            recording_fd = os.open(
                directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
            try:
                if not stat.S_ISDIR(os.fstat(recording_fd).st_mode):
                    raise EnrichmentError("recording sidecar parent is not a directory")
                fd = open_state_dir_fd(recording_fd)
                try:
                    if write:
                        with exclusive_file_lock(
                            fd,
                            ENRICHMENT_LOCK.name,  # layout-ok: name: state-dir fd
                        ):
                            permit.check_current()
                            yield fd
                    else:
                        yield fd
                finally:
                    os.close(fd)
            finally:
                self._permits.current = previous
                os.close(recording_fd)

    def load(self, transcript_digest: str) -> LoadResult:
        """Load the last complete sidecar and report missing, stale or invalid state."""
        validate_digest(transcript_digest, "current transcript digest")
        with self._guard(write=False) as fd:
            try:
                raw = read_regular_file(
                    fd,
                    ENRICHMENT.name,  # layout-ok: name: state-dir fd
                    MAX_SIDECAR_BYTES,
                )
            except FileNotFoundError:
                return LoadResult("absent")
            except EnrichmentError as exc:
                return LoadResult("invalid", error=str(exc))
            try:
                document = parse_enrichment_document(raw)
            except EnrichmentError as exc:
                return LoadResult("invalid", error=str(exc))
        if document.recording_id != self.recording_id:
            return LoadResult("stale", document, "recording identity changed")
        if document.transcript_digest != transcript_digest:
            return LoadResult("stale", document, "transcript digest changed")
        return LoadResult("valid", document)

    def create(
        self, transcript_digest: str, snapshot: CatalogSnapshot
    ) -> EnrichmentDocument:
        """Create an empty sidecar bound to the exact source and catalog snapshot."""
        validate_digest(transcript_digest, "transcript digest")
        validate_catalog_snapshot(snapshot)
        with self._guard(write=True) as fd:
            try:
                read_regular_file(
                    fd,
                    ENRICHMENT.name,  # layout-ok: name: state-dir fd
                    MAX_SIDECAR_BYTES,
                )
            except FileNotFoundError:
                pass
            else:
                raise EnrichmentConflictError("enrichment sidecar already exists")
            document = EnrichmentDocument(
                recording_id=self.recording_id,
                transcript_digest=transcript_digest,
                catalog_id=snapshot.catalog_id,
                catalog_revision=snapshot.revision,
                catalog_digest=snapshot.digest,
                revision=0,
                complete=False,
                items=(),
                history=(),
            )
            self._publish(fd, document)
            return document

    def merge_proposals(
        self,
        proposals: tuple[EnrichmentItem, ...],
        *,
        transcript_digest: str,
        expected_revision: int,
        complete: bool,
        source_entries: Mapping[str, SourceEntry],
        catalog_snapshot: CatalogSnapshot,
    ) -> EnrichmentDocument:
        """Merge source-bound proposals using an expected document revision."""
        validate_digest(transcript_digest, "transcript digest")
        validate_catalog_snapshot(catalog_snapshot)
        if type(expected_revision) is not int or expected_revision < 0:
            raise EnrichmentError("invalid expected document revision")
        if type(complete) is not bool:
            raise EnrichmentError("completion status must be boolean")
        if len(proposals) > MAX_PROPOSALS_PER_TICK:
            raise EnrichmentCapacityError("proposal batch exceeds tick limit")
        if len(source_entries) > MAX_LINES_PER_TICK:
            raise EnrichmentCapacityError("source batch exceeds tick limit")
        with self._guard(write=True) as fd:
            document = self._current_for_mutation(fd, transcript_digest)
            if (
                catalog_snapshot.catalog_id != document.catalog_id
                or catalog_snapshot.revision != document.catalog_revision
                or catalog_snapshot.digest != document.catalog_digest
            ):
                raise EnrichmentConflictError("catalog snapshot identity is stale")
            if document.revision != expected_revision:
                raise EnrichmentConflictError("enrichment document revision changed")
            items = {item.reference_id: item for item in document.items}
            for proposal in proposals:
                source = source_entries.get(proposal.source_id)
                if source is None:
                    raise EnrichmentConflictError("proposal source is unavailable")
                self._validate_proposal(document, proposal, source, catalog_snapshot)
                prior = items.get(proposal.reference_id)
                if prior is None:
                    items[proposal.reference_id] = proposal
                elif replace(prior, state="proposed", decision_revision=0) != proposal:
                    raise EnrichmentConflictError(
                        "reference ID maps to different evidence"
                    )
            if len(items) > MAX_ITEMS:
                raise EnrichmentCapacityError("enrichment item count exceeds limit")
            updated = replace(
                document,
                revision=document.revision + 1,
                complete=complete,
                items=tuple(
                    sorted(
                        items.values(),
                        key=lambda item: (
                            item.source_id,
                            item.span.start,
                            item.span.end,
                        ),
                    )
                ),
            )
            self._publish(fd, updated)
            return updated

    def decide(
        self,
        command_id: str,
        reference_id: str,
        expected_decision_revision: int,
        new_state: str,
        *,
        transcript_digest: str,
    ) -> EnrichmentDocument:
        """Accept or reject a proposal with durable idempotency and ABA guards."""
        if new_state not in ("accepted", "rejected"):
            raise EnrichmentError("decision state must be accepted or rejected")
        return self._apply_command(
            "decision",
            command_id,
            reference_id,
            expected_decision_revision,
            new_state,
            transcript_digest,
        )

    def undo(
        self,
        command_id: str,
        reference_id: str,
        expected_decision_revision: int,
        *,
        transcript_digest: str,
    ) -> EnrichmentDocument:
        """Restore the previous state for one item as a new guarded revision."""
        return self._apply_command(
            "undo",
            command_id,
            reference_id,
            expected_decision_revision,
            None,
            transcript_digest,
        )

    def _apply_command(
        self,
        kind: str,
        command_id: str,
        reference_id: str,
        expected_decision_revision: int,
        requested_state: str | None,
        transcript_digest: str,
    ) -> EnrichmentDocument:
        """Apply one exact decision request or return its prior receipt result."""
        validate_identifier(command_id, "decision command ID")
        if len(command_id) > MAX_DECISION_COMMAND_ID:
            raise EnrichmentCapacityError("decision command ID exceeds limit")
        validate_identifier(reference_id, "reference ID")
        if (
            type(expected_decision_revision) is not int
            or expected_decision_revision < 0
        ):
            raise EnrichmentError("invalid expected decision revision")
        validate_digest(transcript_digest, "transcript digest")
        request = {
            "kind": kind,
            "reference_id": reference_id,
            "expected": expected_decision_revision,
            "state": requested_state,
        }
        request_digest = hashlib.sha256(
            json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        with self._guard(write=True) as fd:
            document = self._current_for_mutation(fd, transcript_digest)
            prior_command = next(
                (event for event in document.history if event.command_id == command_id),
                None,
            )
            if prior_command is not None:
                if prior_command.request_digest != request_digest:
                    raise EnrichmentConflictError("decision command ID was reused")
                return document
            if len(document.history) >= MAX_DECISION_HISTORY:
                raise EnrichmentCapacityError("decision history count exceeds limit")
            item_index = next(
                (
                    index
                    for index, item in enumerate(document.items)
                    if item.reference_id == reference_id
                ),
                None,
            )
            if item_index is None:
                raise EnrichmentConflictError("reference is absent")
            item = document.items[item_index]
            if item.decision_revision != expected_decision_revision:
                raise EnrichmentConflictError("decision revision changed")
            if kind == "decision":
                if item.state != "proposed" or requested_state not in (
                    "accepted",
                    "rejected",
                ):
                    raise EnrichmentConflictError(
                        "only proposed references can be decided"
                    )
                result_state = requested_state
            else:
                latest = next(
                    (
                        event
                        for event in reversed(document.history)
                        if event.reference_id == reference_id
                    ),
                    None,
                )
                if (
                    item.state == "proposed"
                    or latest is None
                    or latest.kind != "decision"
                ):
                    raise EnrichmentConflictError(
                        "no reversible decision for reference"
                    )
                result_state = latest.previous_state
            revision = document.revision + 1
            new_item = replace(
                item, state=result_state, decision_revision=item.decision_revision + 1
            )
            event = DecisionEvent(
                command_id=command_id,
                request_digest=request_digest,
                reference_id=reference_id,
                kind=kind,
                requested_state=requested_state,
                previous_state=item.state,
                result_state=result_state,
                decision_revision=new_item.decision_revision,
                document_revision=revision,
            )
            items = list(document.items)
            items[item_index] = new_item
            updated = replace(
                document,
                revision=revision,
                items=tuple(items),
                history=(*document.history, event),
            )
            self._publish(fd, updated)
            return updated

    def _current_for_mutation(
        self, fd: int, transcript_digest: str
    ) -> EnrichmentDocument:
        """Read exact current identity; absent or stale state never retargets."""
        try:
            document = parse_enrichment_document(
                read_regular_file(
                    fd,
                    ENRICHMENT.name,  # layout-ok: name: state-dir fd
                    MAX_SIDECAR_BYTES,
                )
            )
        except FileNotFoundError as exc:
            raise EnrichmentConflictError("enrichment sidecar is absent") from exc
        if (
            document.recording_id != self.recording_id
            or document.transcript_digest != transcript_digest
        ):
            raise EnrichmentConflictError("recording or transcript identity is stale")
        return document

    def _validate_proposal(
        self,
        document: EnrichmentDocument,
        proposal: EnrichmentItem,
        source: SourceEntry,
        catalog_snapshot: CatalogSnapshot,
    ) -> None:
        """Require every proposal to match the sidecar's frozen identities."""
        validate_source_text(source)
        validate_identifier(proposal.reference_id, "reference ID")
        validate_identifier(proposal.source_id, "source ID")
        validate_digest(proposal.source_digest, "source digest")
        validate_identifier(proposal.catalog_entry_id, "catalog entry ID")
        validate_text(proposal.surface, "reference surface", MAX_ENTRY_TEXT_BYTES)
        validate_span(proposal.span, source.original_text, proposal.source_id)
        entry = next(
            (
                row
                for row in catalog_snapshot.entries
                if row.entry_id == proposal.catalog_entry_id
            ),
            None,
        )
        if (
            proposal.reference_id
            != stable_reference_id(
                proposal.recording_id,
                proposal.source_id,
                proposal.span.start,
                proposal.span.end,
            )
            or proposal.recording_id != document.recording_id
            or proposal.catalog_id != document.catalog_id
            or proposal.catalog_revision != document.catalog_revision
            or entry is None
            or proposal.display_name != entry.display_name
            or proposal.metadata != entry.metadata
            or proposal.url != entry.url
            or source.source_id != proposal.source_id
            or source.source_digest != proposal.source_digest
            or source.deleted
            or not source.finalized
            or source.original_text[proposal.span.start : proposal.span.end]
            != proposal.surface
            or not is_exact_alias_span(
                source.original_text,
                proposal.span.start,
                proposal.span.end,
                entry.aliases if entry is not None else (),
            )
            or proposal.timestamp != source.timestamp
            or proposal.state != "proposed"
            or proposal.decision_revision != 0
            or proposal.span.end - proposal.span.start != len(proposal.surface)
        ):
            raise EnrichmentConflictError("proposal does not match frozen recording")
        validate_text(proposal.display_name, "display name", MAX_DISPLAY_NAME_BYTES)
        if len(proposal.metadata) > MAX_METADATA_FIELDS:
            raise EnrichmentCapacityError("reference metadata count exceeds limit")
        for key, value in proposal.metadata:
            validate_text(key, "metadata key", MAX_METADATA_KEY_BYTES)
            validate_text(value, "metadata value", MAX_METADATA_VALUE_BYTES)
        validate_https_url(proposal.url)

    def _publish(self, fd: int, document: EnrichmentDocument) -> None:
        """Validate bounded complete contents before atomic replacement."""
        raw = _serialize(document)
        atomic_publish(
            fd,
            ENRICHMENT.name,  # layout-ok: name: state-dir fd
            raw,
            MAX_SIDECAR_BYTES,
            publish=lambda: self._publication(fd),
        )

    @contextlib.contextmanager
    def _publication(self, fd):
        """Recheck recording identity before the short caller-owned commit gate."""
        self._permits.current.check_current()
        with self.fence.acquire(self.address, identity=self.fence_identity) as permit:
            if permit.identity != self.fence_identity:
                raise EnrichmentConflictError("recording stable identity changed")
            permit.check_current()
            current = state_dir(
                validate_session_address(self.recordings_root, self.address)
            ).stat()
            pinned = os.fstat(fd)
            if (current.st_dev, current.st_ino) != (pinned.st_dev, pinned.st_ino):
                raise EnrichmentConflictError("recording directory changed")
            with self.publication_guard():
                yield
