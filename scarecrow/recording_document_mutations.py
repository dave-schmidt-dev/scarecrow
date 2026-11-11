"""Pure anchored mutation construction; persistence belongs to the store."""

from __future__ import annotations

import copy
import time

from .recording_document import (
    DocumentAction,
    DocumentCapacityError,
    DocumentConflictError,
    DocumentNotFoundError,
    DocumentReadOnlyError,
    DocumentRevisionConflictError,
    DocumentSourceConflictError,
    DocumentValidationError,
    HistoryEntry,
    MutationReceipt,
    RecordingDocument,
    RecordingEntry,
    RecordingEntryEdit,
    _read_file_safe,
    compute_digest,
    compute_entry_digest,
    parse_sidecar_data,
)
from .recording_document_history import build_history_payload, state_at
from .recording_root_summary import publish_root_summary
from .session_layout import RECORDING_DOCUMENT


def require_guards(
    doc: RecordingDocument, revision: int | None, source: str | None
) -> None:
    """Reject unguarded or stale writes after durable receipt reconciliation."""
    if type(revision) is not int or revision < 0 or not isinstance(source, str):
        raise DocumentValidationError("expected revision and source SHA are required")
    if revision != doc.revision:
        raise DocumentRevisionConflictError("stale expected revision")
    if source != doc.source_sha256:
        raise DocumentSourceConflictError("stale source sha")


def undo_request_intent(
    expected_revision: int | None,
    expected_source_sha256: str | None,
    target_revision: int | None,
    acknowledge_nonundoable: bool,
) -> tuple[int, str]:
    """Validate and bind an Undo to the original guarded, normalized intent.

    The archive address is deliberately excluded: portable recordings retain
    their immutable transcript identity when their directory is renamed.
    """
    if type(expected_revision) is not int or expected_revision < 0:
        raise DocumentValidationError("expected revision is required")
    if (
        not isinstance(expected_source_sha256, str)
        or len(expected_source_sha256) != 64
        or any(c not in "0123456789abcdef" for c in expected_source_sha256)
    ):
        raise DocumentValidationError("expected source SHA256 is required")
    if type(acknowledge_nonundoable) is not bool:
        raise DocumentValidationError("nonundoable acknowledgement must be boolean")
    target = expected_revision - 1 if target_revision is None else target_revision
    if type(target) is not int or target < 0 or target >= expected_revision:
        raise DocumentValidationError(f"invalid target undo revision: {target}")
    return target, compute_entry_digest(
        {
            "action": "undo",
            "source_sha256": expected_source_sha256,
            "expected_revision": expected_revision,
            "target_revision": target,
            "acknowledge_nonundoable": acknowledge_nonundoable,
        }
    )


def _preserve_mixed_cluster_exclusions(current: dict, target: dict) -> dict:
    """Keep safety exclusions while Undo restores historical speaker ranges."""
    from .recording_document_split_metadata import HUMAN_SPEAKER_SPLITS_KEY

    current_wrapper = current.get(HUMAN_SPEAKER_SPLITS_KEY)
    current_value = (
        current_wrapper.get("value", {}) if isinstance(current_wrapper, dict) else {}
    )
    current_exclusions = current_value.get("mixed_exclusions", [])
    if not current_exclusions:
        return target

    target_wrapper = target.get(HUMAN_SPEAKER_SPLITS_KEY)
    target_value = (
        target_wrapper.get("value", {}) if isinstance(target_wrapper, dict) else {}
    )
    scope_fields = (
        "recording_id",
        "source_sha256",
        "run_id",
        "segment_id",
        "source",
        "cluster_label",
    )
    exclusions = []
    seen = set()
    for scope in [*target_value.get("mixed_exclusions", []), *current_exclusions]:
        identity = tuple(scope[field] for field in scope_fields)
        if identity not in seen:
            exclusions.append(copy.deepcopy(scope))
            seen.add(identity)

    wrapper = copy.deepcopy(current_wrapper)
    wrapper["value"] = {
        "version": 1,
        "splits": copy.deepcopy(target_value.get("splits", {})),
        "mixed_exclusions": exclusions,
    }
    target[HUMAN_SPEAKER_SPLITS_KEY] = wrapper
    return target


def build_corrections(
    edits: list[dict[str, object] | RecordingEntryEdit],
    entries_by_id: dict[str, RecordingEntry],
    existing_corrections: dict[str, dict[str, object]],
    mutation_id: str,
) -> tuple[dict[str, dict[str, object]], dict[str, object]]:
    """Build a validated correction candidate without modifying prior snapshots."""
    new_corrections = dict(existing_corrections)
    changes_detail: dict[str, object] = {}

    for raw_edit in edits:
        edit = (
            raw_edit
            if isinstance(raw_edit, RecordingEntryEdit)
            else RecordingEntryEdit.from_dict(raw_edit)
        )

        # Only an explicit note addition may introduce a new anchor.
        edit = RecordingEntryEdit.from_dict(edit.to_dict())
        if len(edit.text.encode("utf-8")) > 64 * 1024:
            raise DocumentCapacityError("entry text exceeds limit")
        if edit.entry_id not in entries_by_id and edit.entry_type != "note":
            raise DocumentValidationError("unknown edit anchor")
        if (
            edit.entry_id not in entries_by_id
            or entries_by_id[edit.entry_id].is_sidecar_addition
        ):
            note_id = edit.entry_id or f"sidecar_note_{mutation_id}"
            before_info = new_corrections.get(note_id, {})
            if edit.entry_type not in (None, "note"):
                raise DocumentValidationError("only explicit notes may be added")
            if (
                note_id in entries_by_id
                and edit.expected_digest != entries_by_id[note_id].source_digest
            ):
                raise DocumentConflictError("missing or stale note anchor digest")
            corr_entry = {
                "entry_id": note_id,
                "line_index": -1,
                "source_digest": "",
                "entry_type": "note",
                "original_text": "",
                "is_sidecar_addition": True,
                "source": "sidecar",
                "elapsed": 0.0,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "tag": "NOTE",
                "speaker": None,
                **before_info,
                "text": edit.text,
                "is_deleted": edit.is_deleted,
            }
            for field in ("source", "elapsed", "timestamp", "tag", "speaker"):
                value = getattr(edit, field)
                if value is not None:
                    corr_entry[field] = value
            new_corrections[note_id] = corr_entry
            changes_detail[note_id] = {
                "before": before_info,
                "after": dict(corr_entry),
            }
            continue

        entry = entries_by_id[edit.entry_id]
        if edit.expected_digest != entry.source_digest:
            raise DocumentConflictError(
                f"anchor digest mismatch for {edit.entry_id}: "
                f"expected {edit.expected_digest}, "
                f"current {entry.source_digest}"
            )

        before_info = new_corrections.get(
            entry.entry_id,
            {
                "line_index": entry.line_index,
                "source_digest": entry.source_digest,
                "text": entry.text,
                "is_deleted": entry.is_deleted,
            },
        )
        corr_entry = {
            "line_index": entry.line_index,
            "source_digest": entry.source_digest,
            "text": edit.text,
            "is_deleted": edit.is_deleted,
            "entry_type": entry.entry_type,
            "source": entry.source,
            "elapsed": entry.elapsed,
            "timestamp": entry.timestamp,
            "speaker": entry.speaker,
            "annotation_id": entry.annotation_id,
            "tag": entry.tag,
        }
        new_corrections[entry.entry_id] = corr_entry
        changes_detail[entry.entry_id] = {
            "before": before_info,
            "after": dict(corr_entry),
        }
    return new_corrections, changes_detail


class RecordingMutationsMixin:
    """Shared guarded edit and Undo implementation for the durable store."""

    def apply_edits(
        self,
        address: str,
        *,
        edits: list[dict[str, object] | RecordingEntryEdit],
        mutation_id: str,
        expected_revision: int | None = None,
        expected_source_sha256: str | None = None,
        acknowledge_nonundoable: bool = False,
    ) -> MutationReceipt:
        """Apply human corrections additively to the document sidecar."""
        if type(acknowledge_nonundoable) is not bool:
            raise DocumentValidationError("nonundoable acknowledgement must be boolean")
        if (
            not isinstance(mutation_id, str)
            or not mutation_id
            or len(mutation_id.encode()) > 128
        ):
            raise DocumentValidationError("mutation_id must be a non-empty string")
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            raise DocumentValidationError("invalid expected revision")
        session_dir = self.validate_address(address)

        with self._lock_session(session_dir):
            doc = self.load_document(address)
            from .recording_document_receipts import edit_request_intent

            for receipt in doc.receipts:
                if receipt.mutation_id == mutation_id:
                    request_digest = edit_request_intent(
                        edits,
                        expected_revision,
                        expected_source_sha256,
                        acknowledge_nonundoable,
                    )
                    if receipt.request_digest != request_digest:
                        raise DocumentConflictError(
                            "mutation intent collision or unprovable legacy receipt"
                        )
                    return receipt

            if any(h.mutation_id == mutation_id for h in doc.history):
                raise DocumentCapacityError(
                    "persisted mutation receipt expired; do not retry"
                )
            if doc.has_conflict:
                raise DocumentSourceConflictError(
                    doc.conflict_reason or "source conflict"
                )
            if doc.is_read_only:
                reason = doc.conflict_reason or "protected"
                raise DocumentReadOnlyError(
                    f"cannot edit read-only recording: {reason}"
                )
            require_guards(doc, expected_revision, expected_source_sha256)
            request_digest = edit_request_intent(
                edits,
                expected_revision,
                expected_source_sha256,
                acknowledge_nonundoable,
            )

            if not isinstance(edits, list) or not edits or len(edits) > 256:
                raise DocumentValidationError("edits must be a nonempty bounded list")
            entries_by_id = {e.entry_id: e for e in doc.entries}
            sidecar_path = RECORDING_DOCUMENT.at(session_dir)
            existing_corrections: dict[str, dict[str, object]] = {}
            if sidecar_path.exists() or sidecar_path.is_symlink():
                existing_corrections = parse_sidecar_data(
                    _read_file_safe(sidecar_path), session_dir.name
                )[2]

            new_corrections, changes_detail = build_corrections(
                edits, entries_by_id, existing_corrections, mutation_id
            )

            new_revision = doc.revision + 1
            now = time.time()
            new_history_entry = HistoryEntry(
                revision=new_revision,
                timestamp=now,
                mutation_id=mutation_id,
                action=DocumentAction.EDIT.value,
                details={
                    "changes": changes_detail,
                    "snapshot": new_corrections,
                },
            )
            new_receipt = MutationReceipt(
                mutation_id=mutation_id,
                revision=new_revision,
                source_sha256=doc.source_sha256,
                session_id=address,
                timestamp=now,
                ok=True,
                request_digest=request_digest,
            )

            self._persist_revision(
                session_dir,
                doc,
                new_history_entry,
                new_receipt,
                new_corrections,
                acknowledge_nonundoable=acknowledge_nonundoable,
            )
            return new_receipt

    def undo(
        self,
        address: str,
        *,
        mutation_id: str,
        expected_revision: int | None = None,
        target_revision: int | None = None,
        expected_source_sha256: str | None = None,
        acknowledge_nonundoable: bool = False,
    ) -> MutationReceipt:
        """Undo to a prior revision by recording an additive reversal."""
        if (
            not isinstance(mutation_id, str)
            or not mutation_id
            or len(mutation_id.encode()) > 128
        ):
            raise DocumentValidationError("mutation_id must be a non-empty string")
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            raise DocumentValidationError("invalid expected revision")
        session_dir = self.validate_address(address)

        with self._lock_session(session_dir):
            doc = self.load_document(address)
            for receipt in doc.receipts:
                if receipt.mutation_id == mutation_id:
                    _, request_digest = undo_request_intent(
                        expected_revision,
                        expected_source_sha256,
                        target_revision,
                        acknowledge_nonundoable,
                    )
                    if receipt.request_digest is None:
                        raise DocumentConflictError(
                            "legacy receipt cannot prove undo intent; reload/resync"
                        )
                    if receipt.request_digest != request_digest:
                        raise DocumentConflictError("mutation id collision")
                    publish_root_summary(session_dir)  # heals a failed publish
                    return receipt

            if any(h.mutation_id == mutation_id for h in doc.history):
                raise DocumentCapacityError(
                    "persisted mutation receipt expired; do not retry"
                )
            if doc.has_conflict:
                raise DocumentSourceConflictError(
                    doc.conflict_reason or "source conflict"
                )
            if doc.is_read_only:
                reason = doc.conflict_reason or "protected"
                raise DocumentReadOnlyError(
                    f"cannot undo read-only recording: {reason}"
                )
            target_rev, request_digest = undo_request_intent(
                expected_revision,
                expected_source_sha256,
                target_revision,
                acknowledge_nonundoable,
            )
            require_guards(doc, expected_revision, expected_source_sha256)
            if doc.revision == 0:
                raise DocumentValidationError("no revisions available to undo")
            if not doc.history:
                raise DocumentNotFoundError(
                    "undo history expired; reload/resync the document"
                )

            target_snapshot = state_at(
                doc.history_checkpoint, doc.base_revision, doc.history, target_rev
            )
            current_snapshot = state_at(
                doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
            )
            target_snapshot = _preserve_mixed_cluster_exclusions(
                current_snapshot, target_snapshot
            )

            new_revision = doc.revision + 1
            now = time.time()
            new_history_entry = HistoryEntry(
                revision=new_revision,
                timestamp=now,
                mutation_id=mutation_id,
                action=DocumentAction.UNDO.value,
                details={
                    "target_revision": target_rev,
                    "snapshot": target_snapshot,
                },
                reverted_revision=target_rev,
            )
            new_receipt = MutationReceipt(
                mutation_id=mutation_id,
                revision=new_revision,
                source_sha256=doc.source_sha256,
                session_id=address,
                timestamp=now,
                ok=True,
                request_digest=request_digest,
            )

            self._persist_revision(
                session_dir,
                doc,
                new_history_entry,
                new_receipt,
                target_snapshot,
                acknowledge_nonundoable=acknowledge_nonundoable,
            )
            # A publish failure never fails or rolls back the committed undo.
            publish_root_summary(session_dir)
            return new_receipt


def human_draft_request_digest(draft):
    """Bind a sealed receipt to the exact durable revision and human text."""
    return compute_entry_digest(
        {
            "binding": draft["binding"],
            "payload": draft["payload"],
            "draft_sequence": draft["draft_sequence"],
        }
    )


def human_draft_candidate(
    store, doc, draft, version=None, *, acknowledge_nonundoable=False
):
    """Use the actual history encoder to preflight the exact formal selection."""
    from .recording_document_metadata import HUMAN_DRAFTS_KEY, SUMMARY_KEY
    from .recording_summary_selection import metadata_correction

    corrections = state_at(
        doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
    )
    if draft["kind"] == "transcript":
        corrections, _ = build_corrections(
            draft["payload"]["edits"],
            {e.entry_id: e for e in doc.entries},
            corrections,
            draft["intent_id"],
        )
    else:
        manifest = version.manifest
        corrections[SUMMARY_KEY] = metadata_correction(
            {
                "version_id": version.version_id,
                "input_digest": manifest["input_digest"],
                "manifest_digest": compute_digest(version.manifest_json),
                "artifacts": manifest["artifacts"],
            }
        )
    corrections[HUMAN_DRAFTS_KEY] = metadata_correction(
        {
            "version": 1,
            "drafts": {
                "last_transaction": {
                    "intent_id": draft["intent_id"],
                    "draft_sequence": draft["draft_sequence"],
                    "kind": draft["kind"],
                    "request_digest": human_draft_request_digest(draft),
                }
            },
        }
    )
    now = time.time()
    receipt = MutationReceipt(
        draft["intent_id"],
        doc.revision + 1,
        doc.source_sha256,
        now,
        session_id=doc.session_id,
        request_digest=human_draft_request_digest(draft),
        action="human_" + draft["kind"],
    )
    history = HistoryEntry(
        doc.revision + 1, now, draft["intent_id"], receipt.action, {}
    )
    build_history_payload(
        doc,
        history,
        receipt,
        corrections,
        max_bytes=store.history_byte_budget,
        acknowledge_nonundoable=acknowledge_nonundoable,
    )
    return corrections, history, receipt
