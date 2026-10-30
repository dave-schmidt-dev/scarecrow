"""Guarded saved speaker ranges and source-bound mixed-cluster exclusions."""

from __future__ import annotations

import logging
import stat
from itertools import pairwise
from pathlib import Path

from .mic_speaker_defaults import canonical_speaker_name
from .recording_document import (
    DocumentConflictError,
    DocumentReadOnlyError,
    DocumentValidationError,
    compute_entry_digest,
)
from .recording_document_history import state_at
from .recording_document_mutations import require_guards
from .recording_document_split_metadata import (
    HUMAN_SPEAKER_SPLITS_KEY,
    source_word_boundaries,
)
from .recording_summary_selection import (
    metadata_correction,
    publish_metadata,
    reconcile,
    validate_mutation_id,
)

log = logging.getLogger(__name__)


def word_tokens(text: str) -> list[str]:
    """Return whitespace tokens from immutable text with punctuation attached."""
    return text.split()


def _word_boundaries(text: str) -> tuple[list[str], list[int]]:
    if not isinstance(text, str) or not text.split():
        raise DocumentValidationError("split text has no words")
    try:
        return source_word_boundaries(text)
    except ValueError as exc:
        raise DocumentConflictError("source tokenizer could not anchor words") from exc


def normalize_split_items(doc, items: object) -> list[dict]:
    """Validate exact immutable parents and translate word boundaries to codepoints."""
    if not isinstance(items, list) or not 1 <= len(items) <= 64:
        raise DocumentValidationError("speaker split items must be a bounded list")
    by_id = {entry.entry_id: entry for entry in doc.entries}
    seen, normalized = set(), []
    for item in items:
        if not isinstance(item, dict) or set(item) != {
            "entry_id",
            "expected_digest",
            "at_words",
            "speakers",
        }:
            raise DocumentValidationError("invalid speaker split item")
        entry_id, digest = item["entry_id"], item["expected_digest"]
        if not isinstance(entry_id, str) or not entry_id:
            raise DocumentValidationError("split parent entry_id must be a string")
        entry = by_id.get(entry_id)
        if entry_id in seen:
            raise DocumentValidationError("duplicate speaker split parent")
        seen.add(entry_id)
        if (
            entry is None
            or entry.entry_type != "transcript"
            or entry.is_deleted
            or entry.is_modified
            or entry.text != entry.original_text
        ):
            raise DocumentConflictError("split parent was deleted or text-modified")
        if not (
            entry.membership_proven
            and entry.run_id
            and entry.segment_id
            and entry.source
            and entry.cluster_label
        ):
            raise DocumentConflictError(
                "split parent lacks exact speaker cluster membership"
            )
        if not isinstance(digest, str) or digest != entry.source_digest:
            raise DocumentConflictError("split parent source digest changed")
        at_words, speakers = item["at_words"], item["speakers"]
        if not isinstance(at_words, list) or not isinstance(speakers, list):
            raise DocumentValidationError("split boundaries and speakers must be lists")
        tokens, word_edges = _word_boundaries(entry.original_text)
        if (
            len(at_words) not in (0, 1)
            or len(speakers) != len(at_words) + 1
            or any(
                type(index) is not int or not 0 < index < len(tokens)
                for index in at_words
            )
            or any(a >= b for a, b in pairwise(at_words))
            or any(
                not isinstance(name, str) or canonical_speaker_name(name) is None
                for name in speakers
            )
        ):
            raise DocumentValidationError("invalid speaker boundary or part assignment")
        clean_speakers = [name.strip() for name in speakers]
        if len(clean_speakers) == 2 and canonical_speaker_name(
            clean_speakers[0]
        ) == canonical_speaker_name(clean_speakers[1]):
            raise DocumentValidationError("two speaker parts need distinct names")
        offsets = [
            0,
            *(word_edges[index] for index in at_words),
            len(entry.original_text),
        ]
        parts = [
            {"start": start, "end": end, "speaker": clean_speakers[index]}
            for index, (start, end) in enumerate(pairwise(offsets))
        ]
        if any(not entry.original_text[p["start"] : p["end"]].strip() for p in parts):
            raise DocumentValidationError("speaker split contains an empty text part")
        normalized.append(
            {
                "entry_id": entry_id,
                "source_digest": entry.source_digest,
                "run_id": entry.run_id if entry.membership_proven else None,
                "segment_id": entry.segment_id,
                "source": entry.source,
                "cluster_label": entry.cluster_label or "",
                "parts": parts,
            }
        )
    speaker_names = {
        canonical_speaker_name(part["speaker"])
        for row in normalized
        for part in row["parts"]
    }
    if len(speaker_names) not in (1, 2):
        raise DocumentValidationError("speaker corrections allow one or two people")
    return normalized


def save_speaker_splits(
    store,
    recording_id: str,
    *,
    items: list[dict],
    expected_revision: int,
    expected_source_sha256: str,
    mutation_id: str,
):
    """Persist part ranges and mixed exclusions through canonical history/receipts."""
    validate_mutation_id(mutation_id)
    request_digest = compute_entry_digest(
        {
            "action": "speaker_split",
            "recording_id": recording_id,
            "items": items,
            "expected_revision": expected_revision,
            "source_sha256": expected_source_sha256,
        }
    )
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        doc = store.load_document(recording_id)
        receipt = reconcile(doc, mutation_id, request_digest)
        if receipt:
            return receipt
        if doc.has_conflict or doc.is_read_only or not doc.correction_state_available:
            raise DocumentReadOnlyError("speaker split requires an editable source")
        require_guards(doc, expected_revision, expected_source_sha256)
        rows = normalize_split_items(doc, items)
        corrections = state_at(
            doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
        )
        prior = corrections.get(HUMAN_SPEAKER_SPLITS_KEY, {}).get("value", {})
        splits = dict(prior.get("splits", {}))
        exclusions = list(prior.get("mixed_exclusions", []))
        scope_fields = (
            "recording_id",
            "source_sha256",
            "run_id",
            "segment_id",
            "source",
            "cluster_label",
        )
        excluded_keys = {tuple(row[k] for k in scope_fields) for row in exclusions}
        for row in rows:
            entry_id = row.pop("entry_id")
            split = {
                key: row[key]
                for key in (
                    "source_digest",
                    "run_id",
                    "segment_id",
                    "source",
                    "cluster_label",
                    "parts",
                )
            }
            splits[entry_id] = split
            if split["run_id"] and split["cluster_label"]:
                scope = {
                    "recording_id": doc.session_id,
                    "source_sha256": doc.source_sha256,
                    "run_id": split["run_id"],
                    "segment_id": split["segment_id"],
                    "source": split["source"],
                    "cluster_label": split["cluster_label"],
                }
                key = tuple(scope[k] for k in scope_fields)
                if key not in excluded_keys:
                    exclusions.append(scope)
                    excluded_keys.add(key)
        value = {"version": 1, "splits": splits, "mixed_exclusions": exclusions}
        wrapper = metadata_correction(value)
        from .recording_document_metadata import validate_projection_metadata

        validate_projection_metadata(HUMAN_SPEAKER_SPLITS_KEY, wrapper)
        corrections[HUMAN_SPEAKER_SPLITS_KEY] = wrapper
        return publish_metadata(
            store,
            session,
            doc,
            corrections,
            mutation_id,
            request_digest,
            "speaker_split",
        )


def save_mixed_cluster_exclusion(
    store,
    recording_id: str,
    *,
    run_id: str,
    segment_id: int | str,
    source: str,
    cluster_label: str,
    expected_revision: int,
    expected_source_sha256: str,
    mutation_id: str,
):
    """Persist a source-bound exclusion after an accepted split cannot be saved."""
    scope_values = (run_id, str(segment_id), source, cluster_label)
    if not all(isinstance(value, str) and value for value in scope_values):
        raise DocumentValidationError("mixed cluster scope must be fully source-bound")
    validate_mutation_id(mutation_id)
    request_digest = compute_entry_digest(
        {
            "action": "speaker_split_exclusion",
            "recording_id": recording_id,
            "run_id": run_id,
            "segment_id": str(segment_id),
            "source": source,
            "cluster_label": cluster_label,
            "expected_revision": expected_revision,
            "source_sha256": expected_source_sha256,
        }
    )
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        doc = store.load_document(recording_id)
        receipt = reconcile(doc, mutation_id, request_digest)
        if receipt:
            return receipt
        if doc.has_conflict or doc.is_read_only or not doc.correction_state_available:
            raise DocumentReadOnlyError("mixed cluster exclusion needs editable source")
        require_guards(doc, expected_revision, expected_source_sha256)
        if not any(
            entry.entry_type == "transcript"
            and not entry.is_deleted
            and entry.membership_proven
            and entry.run_id == run_id
            and entry.segment_id == str(segment_id)
            and entry.source == source
            and entry.cluster_label == cluster_label
            for entry in doc.entries
        ):
            raise DocumentConflictError("mixed cluster membership changed")
        corrections = state_at(
            doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
        )
        prior = corrections.get(HUMAN_SPEAKER_SPLITS_KEY, {}).get("value", {})
        value = {
            "version": 1,
            "splits": dict(prior.get("splits", {})),
            "mixed_exclusions": list(prior.get("mixed_exclusions", [])),
        }
        scope = {
            "recording_id": doc.session_id,
            "source_sha256": doc.source_sha256,
            "run_id": run_id,
            "segment_id": str(segment_id),
            "source": source,
            "cluster_label": cluster_label,
        }
        if scope not in value["mixed_exclusions"]:
            value["mixed_exclusions"].append(scope)
        wrapper = metadata_correction(value)
        from .recording_document_metadata import validate_projection_metadata

        validate_projection_metadata(HUMAN_SPEAKER_SPLITS_KEY, wrapper)
        corrections[HUMAN_SPEAKER_SPLITS_KEY] = wrapper
        return publish_metadata(
            store,
            session,
            doc,
            corrections,
            mutation_id,
            request_digest,
            "speaker_split",
        )


def split_value(doc) -> dict:
    """Return the immutable validated split feature value for this document."""
    wrapper = doc.feature_metadata.get(HUMAN_SPEAKER_SPLITS_KEY, {})
    value = wrapper.get("value", {}) if isinstance(wrapper, dict) else {}
    return value if isinstance(value, dict) else {}


def project_speaker_parts(doc, fields: list[dict]) -> list[dict]:
    """Project saved ranges as derived transcript children with parent ancestry."""
    value = split_value(doc)
    splits = value.get("splits", {})
    result = []
    for entry in fields:
        split = splits.get(entry["entry_id"])
        if (
            entry["entry_type"] != "transcript"
            or entry["is_deleted"]
            or entry.get("is_modified")
            or not isinstance(split, dict)
            or entry.get("source_digest") != split.get("source_digest")
            or entry.get("text") != entry.get("original_text")
        ):
            if entry["entry_type"] == "transcript" and not entry["is_deleted"]:
                result.append(entry)
            continue
        original = entry["original_text"]
        for index, part in enumerate(split["parts"], start=1):
            text = original[part["start"] : part["end"]]
            if not text.strip():
                continue
            child = dict(entry)
            child.update(
                entry_id=f"{entry['entry_id']}~human-{index}",
                parent_entry_id=entry["entry_id"],
                parent_source_digest=entry["source_digest"],
                source_start=part["start"],
                source_end=part["end"],
                text=text,
                original_text=text,
                speaker=part["speaker"],
                is_modified=False,
                is_deleted=False,
            )
            child.pop("words", None)
            result.append(child)
    return result


def _path_signature(path: Path):
    """Return a replacement-sensitive file identity, or ``None`` if unreadable."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ("missing",)
    except OSError:
        return None
    identity = (
        stat.S_IFMT(info.st_mode),
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    if not stat.S_ISLNK(info.st_mode):
        return identity
    try:
        target = path.stat()
    except FileNotFoundError:
        return (*identity, ("missing-target",))
    except OSError:
        return None
    return (
        *identity,
        (
            stat.S_IFMT(target.st_mode),
            target.st_dev,
            target.st_ino,
            target.st_size,
            target.st_mtime_ns,
            target.st_ctime_ns,
        ),
    )


def _session_document_signature(session_dir: Path):
    """Detect source or sidecar replacement before reusing a run-local read."""
    from .recording_document import RECORDING_DOCUMENT_FILENAME

    source = _path_signature(session_dir / "transcript.jsonl")
    sidecar = _path_signature(session_dir / RECORDING_DOCUMENT_FILENAME)
    if source is None or sidecar is None:
        return None
    return source, sidecar


class MixedClusterExclusionCache:
    """Cache one recording's exclusions while its source and sidecar stay put.

    The cache is explicitly owned by a collection/admission run. File identity
    is checked on every lookup, so a source or document edit invalidates the
    parsed projection immediately and a later run starts with an empty cache.
    """

    def __init__(self) -> None:
        self._documents: dict[Path, tuple[tuple, frozenset[tuple] | None]] = {}
        self.unverifiable_sessions: set[Path] = set()

    def exclusions_for(self, session_dir: Path) -> frozenset[tuple] | None:
        """Return current source-bound exclusions; ``None`` means fail closed."""
        key = session_dir.absolute()
        for _attempt in range(2):
            signature = _session_document_signature(session_dir)
            if signature is None:
                return None
            cached = self._documents.get(key)
            if cached is not None and cached[0] == signature:
                return cached[1]
            exclusions = _load_current_mixed_exclusions(session_dir)
            after_signature = _session_document_signature(session_dir)
            if after_signature is None:
                return None
            if after_signature == signature:
                self._documents[key] = (signature, exclusions)
                return exclusions
        return None


def _load_current_mixed_exclusions(session_dir: Path) -> frozenset[tuple] | None:
    """Read the validated current exclusion set; unreadable state fails closed."""
    try:
        from .recording_document_projection import project_recording_document
        from .recording_document_store import RecordingDocumentStore

        document = RecordingDocumentStore(session_dir.parent).load_document(
            session_dir.name
        )
        if (
            document.is_read_only
            or document.has_conflict
            or not document.correction_state_available
            or document.document_version > 4
        ):
            return None
        projection = project_recording_document(document)
        return frozenset(
            (
                row["run_id"],
                row["segment_id"],
                row["source"],
                row["cluster_label"],
            )
            for row in projection.get("mixed_exclusions", [])
            if row.get("recording_id") == session_dir.name
            and row.get("source_sha256") == projection.get("source_prefix")
        )
    except Exception as exc:
        log.warning(
            "Could not verify speaker cluster admission in %s: %s",
            session_dir.name,
            type(exc).__name__,
        )
        return None


def cluster_is_mixed_excluded(
    session_dir: Path,
    run_id: str | None,
    segment_id: int | str,
    source: str,
    cluster_label: str,
    *,
    cache: MixedClusterExclusionCache | None = None,
) -> bool:
    """Check the exact current source scope before voiceprint admission."""
    if not (session_dir / "transcript.jsonl").exists():
        return False
    exclusion_cache = cache or MixedClusterExclusionCache()
    exclusions = exclusion_cache.exclusions_for(session_dir)
    if exclusions is None:
        exclusion_cache.unverifiable_sessions.add(session_dir.absolute())
        return True
    return (
        run_id,
        str(segment_id),
        source,
        cluster_label,
    ) in exclusions
