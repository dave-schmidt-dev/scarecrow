"""Durable additive recording documents with immutable source anchors."""

from __future__ import annotations

import base64
import hashlib
import json
import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from .runtime_protocol import (
    budget_document_response_payload as budget_document_response_payload,
)
from .transcript_words import normalize_words

DOCUMENT_VERSION = 2
FEATURE_DOCUMENT_VERSION = 3
SUPPORTED_DOCUMENT_VERSIONS = (1, 2, 3)
RECORDING_DOCUMENT_FILENAME = "recording_document.json"
RECORDING_DOCUMENT_LOCK_FILENAME = ".recording_document.lock"

MAX_DOCUMENT_BYTES = 10 * 1024 * 1024  # 10 MiB hard ceiling
MAX_ENTRY_TEXT_BYTES = 64 * 1024  # 64 KiB single entry budget
MAX_HISTORY_ENTRIES = 100  # most recent human operations; byte budget wins
MAX_HISTORY_BYTES = 2 * 1024 * 1024
MAX_MUTATION_RECEIPTS = 256  # bounded client receipt reconciliation
DEFAULT_PAGE_BYTES = 120_000  # conservative byte budget under 256 KiB frame cap
MAX_FRAME_BYTES = 256 * 1024  # 256 KiB frame cap


class DocumentAction(StrEnum):
    """Logical actions tracked in recording document history."""

    EDIT = "edit"
    UNDO = "undo"
    NOTE = "note"
    TASK = "task"
    ASSIGN_VOICE = "assign_voice"
    SELECT_SUMMARY = "select_summary"


class RecordingDocumentError(Exception):
    """Base exception for recording document store failures."""


class DocumentNotFoundError(RecordingDocumentError):
    """Recording directory or address not found."""


class DocumentConflictError(RecordingDocumentError):
    """Base class for document conflict errors."""


class DocumentRevisionConflictError(DocumentConflictError):
    """Expected revision does not match the current document revision."""


class DocumentSourceConflictError(DocumentConflictError):
    """Source transcript SHA-256 does not match sidecar expectation."""


class DocumentCapacityError(RecordingDocumentError):
    """Sidecar or history capacity exceeded."""


class DocumentCorruptError(RecordingDocumentError):
    """Sidecar file exists but is malformed JSON or invalid schema."""


class DocumentValidationError(RecordingDocumentError):
    """Entry text, address, or mutation request failed validation."""


class DocumentReadOnlyError(RecordingDocumentError):
    """Mutation attempted on an uneditable or read-only recording."""


class DocumentUnsupportedVersionError(RecordingDocumentError):
    """Validated envelope whose correction/history semantics are unavailable."""

    def __init__(self, revision: int, source_sha256: str, reason: str) -> None:
        super().__init__(reason)
        self.revision = revision
        self.source_sha256 = source_sha256


def compute_digest(content: str | bytes) -> str:
    """Compute hex SHA-256 digest of string or bytes."""
    data = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.sha256(data).hexdigest()


def compute_entry_digest(data: Mapping[str, object] | str | bytes) -> str:
    """Compute canonical full record digest."""
    if isinstance(data, Mapping):
        encoded = json.dumps(dict(data), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    if isinstance(data, str):
        return compute_digest(data.strip())
    return compute_digest(data)


def validate_address_format(address: str) -> str:
    """Return the stripped single-component address or raise; no filesystem."""
    if not isinstance(address, str) or not address.strip():
        raise DocumentValidationError("recording address must be a non-empty string")
    clean_name = address.strip()
    if (
        "/" in clean_name
        or "\\" in clean_name
        or "\0" in clean_name
        or clean_name in (".", "..")
        or clean_name.startswith(".")
    ):
        raise DocumentValidationError(
            f"invalid recording address format: {clean_name!r}"
        )
    return clean_name


def validate_session_address(recordings_root: Path, address: str) -> Path:
    """Validate and resolve a contained recording directory address."""
    clean_name = validate_address_format(address)

    raw_path = recordings_root / clean_name
    if raw_path.is_symlink():
        raise DocumentValidationError(
            f"symlinks rejected for recording address: {clean_name}"
        )

    try:
        resolved = raw_path.resolve(strict=True)
    except (OSError, FileNotFoundError) as exc:
        raise DocumentNotFoundError(
            f"recording directory not found: {clean_name}"
        ) from exc

    if not resolved.is_relative_to(recordings_root) or resolved == recordings_root:
        raise DocumentValidationError(f"address escapes recording root: {clean_name}")
    if not resolved.is_dir():
        raise DocumentNotFoundError(
            f"recording address is not a directory: {clean_name}"
        )
    if resolved.name.startswith("."):
        raise DocumentValidationError(
            f"hidden recording directory rejected: {clean_name}"
        )
    if (resolved / ".discarded").exists():
        raise DocumentValidationError(
            f"discarded recording session rejected: {clean_name}"
        )
    return resolved


def decode_search_cursor(cursor: str | None, binding: str = "") -> int:
    """Decode an opaque offset bound to query and catalog identity."""
    if cursor is None:
        return 0
    try:
        if not isinstance(cursor, str) or len(cursor) > 4096:
            raise ValueError("invalid cursor")
        data = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        offset = data["offset"]
        if type(offset) is not int or offset < 0 or data.get("binding") != binding:
            raise ValueError("cursor identity or offset mismatch")
        return offset
    except (ValueError, KeyError, TypeError) as exc:
        raise DocumentValidationError("invalid search cursor") from exc


def encode_search_cursor(offset: int, binding: str = "") -> str:
    """Encode offset and query/catalog binding."""
    return base64.urlsafe_b64encode(
        json.dumps({"offset": offset, "binding": binding}).encode("utf-8")
    ).decode("ascii")


def validate_fields(
    data: object, required: dict[str, type], optional: dict[str, type] | None = None
) -> None:
    """Reject coerced scalar types and non-finite numbers in stored/request data."""
    if not isinstance(data, dict):
        raise DocumentValidationError("expected an object")
    for key, expected in {**required, **(optional or {})}.items():
        if key not in data or data[key] is None:
            if key in required:
                raise DocumentValidationError(f"missing required field: {key}")
            continue
        value = data[key]
        valid = type(value) is expected
        if expected is float:
            valid = type(value) in (int, float) and math.isfinite(value)
        if not valid:
            raise DocumentValidationError(f"invalid type for {key}")


def validate_corrections(corrections: object) -> None:
    """Validate complete anchored corrections, including retained snapshots."""
    if not isinstance(corrections, dict):
        raise DocumentCorruptError("corrections must be an object")
    for entry_id, corr in corrections.items():
        from .recording_document_projection import METADATA_KEYS

        if entry_id in METADATA_KEYS:
            from .recording_document_projection import validate_projection_metadata

            validate_projection_metadata(entry_id, corr)
            continue
        if not isinstance(entry_id, str) or not entry_id:
            raise DocumentCorruptError("invalid correction identity")
        try:
            validate_fields(
                corr,
                {
                    "text": str,
                    "is_deleted": bool,
                    "line_index": int,
                    "source_digest": str,
                },
                {
                    "entry_type": str,
                    "source": str,
                    "elapsed": float,
                    "timestamp": str,
                    "tag": str,
                    "speaker": str,
                    "annotation_id": str,
                    "is_sidecar_addition": bool,
                },
            )
            if len(corr["text"].encode("utf-8")) > MAX_ENTRY_TEXT_BYTES:
                raise DocumentValidationError("correction text exceeds limit")
            if corr.get("is_sidecar_addition") and corr.get("entry_type") != "note":
                raise DocumentValidationError("only explicit notes may be added")
        except DocumentValidationError as exc:
            raise DocumentCorruptError(str(exc)) from exc


def parse_sidecar_data(
    raw_sidecar: bytes,
    expected_session_id: str | None = None,
) -> tuple[
    int,
    str,
    dict[str, dict[str, object]],
    list[HistoryEntry],
    list[MutationReceipt],
]:
    """Parse sidecar schema; legacy expected address is informational only.

    Retain the argument for callers that previously supplied the directory name.
    Immutable source hashes and anchors establish identity across directory renames.
    """
    del expected_session_id
    from .recording_document_history import parse_history_document

    return parse_history_document(raw_sidecar)


@dataclass(frozen=True, slots=True)
class RecordingEntry:
    """One immutable-original entry with anchored human corrections."""

    entry_id: str
    line_index: int
    source_digest: str
    entry_type: str = "transcript"
    source: str = "mic"
    elapsed: float = 0.0
    timestamp: str = ""
    text: str = ""
    original_text: str = ""
    speaker: str | None = None
    annotation_id: str | None = None
    tag: str | None = None
    is_modified: bool = False
    is_deleted: bool = False
    is_sidecar_addition: bool = False
    run_id: str | None = None
    segment_id: str = "unknown"
    cluster_label: str | None = None
    membership_proven: bool = False
    words: tuple[tuple[float, float, str], ...] | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "entry_id": self.entry_id,
            "line_index": self.line_index,
            "source_digest": self.source_digest,
            "entry_type": self.entry_type,
            "source": self.source,
            "elapsed": self.elapsed,
            "timestamp": self.timestamp,
            "text": self.text,
            "original_text": self.original_text,
            "is_modified": self.is_modified,
            "is_deleted": self.is_deleted,
        }
        payload.update(
            run_id=self.run_id,
            segment_id=self.segment_id,
            cluster_label=self.cluster_label,
            membership_proven=self.membership_proven,
        )
        if self.speaker is not None:
            payload["speaker"] = self.speaker
        if self.annotation_id is not None:
            payload["annotation_id"] = self.annotation_id
        if self.tag is not None:
            payload["tag"] = self.tag
        if self.is_sidecar_addition:
            payload["is_sidecar_addition"] = True
        if self.words is not None:
            payload["words"] = [list(word) for word in self.words]
        return payload

    @property
    def entry_digest(self) -> str:
        return self.source_digest

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> RecordingEntry:
        validate_fields(
            data,
            {"entry_id": str, "line_index": int, "source_digest": str},
            {
                "entry_type": str,
                "source": str,
                "elapsed": float,
                "timestamp": str,
                "text": str,
                "original_text": str,
                "speaker": str,
                "annotation_id": str,
                "tag": str,
                "is_modified": bool,
                "is_deleted": bool,
                "is_sidecar_addition": bool,
                "run_id": str,
                "segment_id": str,
                "cluster_label": str,
                "membership_proven": bool,
            },
        )
        return cls(
            words=normalize_words(data.get("words")),
            **{
                key: value
                for key, value in data.items()
                if key in cls.__dataclass_fields__ and key != "words"
            },
        )


@dataclass(frozen=True, slots=True)
class RecordingEntryEdit:
    """One requested correction against an entry anchor."""

    entry_id: str
    expected_digest: str | None = None
    text: str = ""
    is_deleted: bool = False
    tag: str | None = None
    entry_type: str | None = None
    elapsed: float | None = None
    timestamp: str | None = None
    source: str | None = None
    speaker: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "entry_id": self.entry_id,
            "text": self.text,
            "is_deleted": self.is_deleted,
        }
        if self.expected_digest is not None:
            payload["expected_digest"] = self.expected_digest
        if self.tag is not None:
            payload["tag"] = self.tag
        if self.entry_type is not None:
            payload["entry_type"] = self.entry_type
        if self.elapsed is not None:
            payload["elapsed"] = self.elapsed
        if self.timestamp is not None:
            payload["timestamp"] = self.timestamp
        if self.source is not None:
            payload["source"] = self.source
        if self.speaker is not None:
            payload["speaker"] = self.speaker
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> RecordingEntryEdit:
        validate_fields(
            data,
            {"entry_id": str, "text": str},
            {
                "expected_digest": str,
                "is_deleted": bool,
                "tag": str,
                "entry_type": str,
                "elapsed": float,
                "timestamp": str,
                "source": str,
                "speaker": str,
            },
        )
        return cls(
            **{
                key: value
                for key, value in data.items()
                if key in cls.__dataclass_fields__
            }
        )


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    """Audit entry recording one durable mutation."""

    revision: int
    timestamp: float
    mutation_id: str
    action: str
    details: dict[str, object] = field(default_factory=dict)
    reverted_revision: int | None = None

    def to_dict(self) -> dict[str, object]:
        """Bounded public audit metadata; local undo snapshots stay on disk."""
        payload = self.to_storage_dict()
        payload.pop("details")
        return payload

    def to_storage_dict(self) -> dict[str, object]:
        """Complete local revision including immutable undo reconstruction data."""
        payload: dict[str, object] = {
            "revision": self.revision,
            "timestamp": self.timestamp,
            "mutation_id": self.mutation_id,
            "action": self.action,
            "details": dict(self.details),
        }
        if self.reverted_revision is not None:
            payload["reverted_revision"] = self.reverted_revision
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> HistoryEntry:
        validate_fields(
            data,
            {
                "revision": int,
                "timestamp": float,
                "mutation_id": str,
                "action": str,
                "details": dict,
            },
            {"reverted_revision": int},
        )
        if data["revision"] <= 0 or not data["mutation_id"]:
            raise DocumentValidationError("invalid history identity")
        if "snapshot" in data["details"]:
            validate_corrections(data["details"]["snapshot"])
        else:
            from .recording_document_history import validate_delta

            validate_delta(data["details"].get("delta"))
        return cls(
            **{
                key: value
                for key, value in data.items()
                if key in cls.__dataclass_fields__
            }
        )


@dataclass(frozen=True, slots=True)
class MutationReceipt:
    """Small mutation outcome token retained for client reconciliation."""

    mutation_id: str
    revision: int
    source_sha256: str
    timestamp: float
    ok: bool = True
    error: str | None = None
    session_id: str = ""
    request_digest: str | None = None
    action: str | None = None

    def to_dict(self) -> dict[str, object]:
        res: dict[str, object] = {
            "mutation_id": self.mutation_id,
            "session_id": self.session_id,
            "revision": self.revision,
            "source_sha256": self.source_sha256,
            "timestamp": self.timestamp,
            "ok": self.ok,
        }
        if self.request_digest is not None:
            res["request_digest"] = self.request_digest
        if self.error:
            res["error"] = self.error
        if self.action is not None:
            res["action"] = self.action
        return res

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> MutationReceipt:
        validate_fields(
            data,
            {
                "mutation_id": str,
                "revision": int,
                "source_sha256": str,
                "timestamp": float,
                "ok": bool,
            },
            {
                "error": str,
                "session_id": str,
                "request_digest": str,
                "action": str,
            },
        )
        if data["revision"] <= 0 or not data["mutation_id"]:
            raise DocumentValidationError("invalid receipt identity")
        return cls(
            **{
                key: value
                for key, value in data.items()
                if key in cls.__dataclass_fields__
            }
        )


@dataclass(frozen=True, slots=True)
class RecordingSearchResult:
    """One search hit from the archive catalog."""

    address: str
    snippet: str
    match_count: int
    revision: int
    document_version: int = 2

    @property
    def session_id(self) -> str:
        return self.address

    def to_dict(self) -> dict[str, object]:
        return {
            "address": self.address,
            "session_id": self.address,
            "snippet": self.snippet,
            "match_count": self.match_count,
            "revision": self.revision,
            "document_version": self.document_version,
        }

    def __getitem__(self, item: str) -> object:
        return {
            "address": self.address,
            "session_id": self.address,
            "snippet": self.snippet,
            "match_count": self.match_count,
            "revision": self.revision,
            "document_version": self.document_version,
        }[item]

    def get(self, item: str, default: object = None) -> object:
        try:
            return self[item]
        except KeyError:
            return default


@dataclass(frozen=True, slots=True)
class RecordingSearchPage:
    """Paged archive search result envelope."""

    results: list[RecordingSearchResult]
    next_cursor: str | None
    has_more: bool
    incomplete: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "results": [r.to_dict() for r in self.results],
            "next_cursor": self.next_cursor,
            "has_more": self.has_more,
            "incomplete": self.incomplete,
        }

    def __getitem__(self, item: str) -> object:
        return {
            "results": self.results,
            "next_cursor": self.next_cursor,
            "has_more": self.has_more,
            "incomplete": self.incomplete,
        }[item]

    def get(self, item: str, default: object = None) -> object:
        try:
            return self[item]
        except KeyError:
            return default


@dataclass(slots=True)
class RecordingDocument:
    """Canonical memory model for an additive, revisioned recording document."""

    session_id: str
    source_sha256: str
    revision: int = 0
    entries: list[RecordingEntry] = field(default_factory=list)
    history: list[HistoryEntry] = field(default_factory=list)
    receipts: list[MutationReceipt] = field(default_factory=list)
    has_conflict: bool = False
    conflict_reason: str | None = None
    summary_text: str | None = None
    is_read_only: bool = False
    retained_corrections: dict[str, dict[str, object]] = field(default_factory=dict)
    base_revision: int = 0
    history_checkpoint: dict[str, dict[str, object]] = field(default_factory=dict)
    horizon_shortened: bool = False
    machine_revision: int = 0
    machine_state: dict[str, object] = field(default_factory=dict)
    voice_base: dict = field(default_factory=dict)
    voice_evidence: dict = field(default_factory=dict)
    voice_assignments: dict = field(default_factory=dict)
    entry_voice_overrides: dict = field(default_factory=dict)
    roster_names: dict = field(default_factory=dict)
    summary_selection: dict = field(default_factory=dict)
    participant_metadata: dict = field(default_factory=dict)
    feature_metadata: dict = field(default_factory=dict)
    document_version: int = 2

    def history_metadata(self) -> dict[str, object]:
        """Versioned bounded undo horizon; checkpoint/delta bytes stay local."""
        from .recording_document_history import history_bytes

        return {
            "version": 2,
            "base_revision": self.base_revision,
            "earliest_undoable_revision": self.base_revision,
            "retained_count": len(self.history),
            "retained_bytes": history_bytes(self.history),
            "horizon_shortened": self.horizon_shortened,
            "older_history_compacted": self.base_revision > 0,
        }

    @property
    def correction_state_available(self) -> bool:
        """False when opaque overlay/history bytes cannot be interpreted."""
        return not (self.conflict_reason or "").startswith(
            "correction-state-unavailable:"
        )

    @property
    def history_complete(self) -> bool:
        """Unknown history is never presented as an empty complete audit."""
        return self.correction_state_available

    def get_corrected_transcript_text(
        self, excluded_entry_ids: Collection[str] = ()
    ) -> str:
        """Export non-deleted entries as clean corrected text.

        ``excluded_entry_ids`` are lines the owner removed in the live speaker
        journal; take them from ``live_speaker_roster.journal_excluded_ids``
        (this module never imports the journal, so there is no import cycle).
        """
        if not self.correction_state_available:
            raise DocumentReadOnlyError("correction state unavailable; raw text only")
        if self.has_conflict:
            raise DocumentSourceConflictError(
                f"cannot export transcript with source hash conflict: "
                f"{self.conflict_reason or 'source mismatch'}"
            )
        hidden = frozenset(excluded_entry_ids)
        lines = [
            e.text
            for e in self.entries
            if not e.is_deleted and e.entry_id not in hidden and e.text.strip()
        ]
        return "\n".join(lines)

    def page_entries(
        self,
        cursor: int = 0,
        byte_budget: int = DEFAULT_PAGE_BYTES,
        *,
        request_id: str = "",
        command_name: str = "recording_document",
        state_str: str = "idle",
    ) -> tuple[list[dict[str, object]], int | None, bool]:
        """Return entry section and next whole-document cursor."""
        payload = budget_document_response_payload(
            self, cursor, byte_budget, request_id, command_name, state_str
        )
        return payload["entries"], payload["next_cursor"], payload["has_more"]

    def to_summary_dict(self) -> dict[str, object]:
        """Compact presentation summary of the document."""
        from .recording_document_projection import project_recording_document

        metadata = {}
        if self.correction_state_available and not self.has_conflict:
            projection = project_recording_document(self)
            metadata = {
                key: projection[key]
                for key in (
                    "projection_digest",
                    "mapping_digest",
                    "input_digest",
                    "selected_summary_version_id",
                    "selected_summary_input_digest",
                    "selected_summary_stale",
                )
            }
        return {
            **metadata,
            "document_version": self.document_version,
            **(
                {"feature_metadata": self.feature_metadata}
                if self.document_version == 3
                else {}
            ),
            **(
                {"participant_metadata": self.participant_metadata}
                if self.document_version == 3
                else {}
            ),
            "session_id": self.session_id,
            "source_sha256": self.source_sha256,
            "revision": self.revision,
            "has_conflict": self.has_conflict,
            "conflict_reason": self.conflict_reason,
            "is_read_only": self.is_read_only,
            "entry_count": len(self.entries),
            "history_count": len(self.history),
            "summary_available": self.summary_text is not None,
            "correction_state_available": self.correction_state_available,
            "history_complete": self.history_complete,
            **(
                {"history_version": 2, "history_metadata": self.history_metadata()}
                if self.correction_state_available
                else {"history_version": 1}
            ),
        }


def _read_file_safe(path: Path, max_bytes: int = MAX_DOCUMENT_BYTES) -> bytes:
    """Compatibility entry point for contained bounded artifact reads."""
    from .recording_document_io import _read_file_safe as read

    return read(path, max_bytes)


def _write_sidecar_atomic(
    session_dir: Path, payload: dict[str, object], publish=None
) -> None:
    """Compatibility entry point for atomic sidecar publication."""
    from .recording_document_io import _write_sidecar_atomic as write

    write(session_dir, payload, publish)


def verify_import_provenance(root: Path, session: Path, cache=None) -> None:
    """Compatibility entry point for current import integrity verification."""
    from .recording_document_io import verify_import_provenance as verify

    verify(root, session, cache)
