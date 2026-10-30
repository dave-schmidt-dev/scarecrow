"""Source-bound saved split choices for post-stop speaker review."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .recording_document_store import RecordingDocumentStore

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SplitReviewContext:
    """Revision-bound transcript candidates for one reviewed cluster."""

    store: RecordingDocumentStore | None
    revision: int | None
    source_sha256: str | None
    run_id: str | None
    segment_id: str
    source: str
    cluster_label: str
    candidates: list[dict]


def prepare_split_review_context(
    session_dir: Path,
    segment: int,
    source: str,
    cluster_label: str,
    store: RecordingDocumentStore | None = None,
) -> SplitReviewContext:
    """Load bounded immutable transcript entries for this exact diarization run."""
    candidates: list[dict] = []
    revision = None
    source_sha256 = None
    run_id = None
    try:
        from .recording_document_store import RecordingDocumentStore as Store
        from .recording_speaker_splits import word_tokens
        from .speaker_bootstrap.sidecars import _load_emb_sidecar

        store = store or Store(session_dir.parent)
        embedding_sidecar = _load_emb_sidecar(session_dir, source, segment)
        run_id = (
            embedding_sidecar.get("run_id")
            if isinstance(embedding_sidecar, dict)
            else None
        )
        current_doc = store.load_document(session_dir.name)
        revision = current_doc.revision
        source_sha256 = current_doc.source_sha256
        if (
            current_doc.is_read_only
            or current_doc.has_conflict
            or not current_doc.correction_state_available
            or current_doc.document_version > 4
        ):
            return SplitReviewContext(
                store,
                revision,
                source_sha256,
                run_id,
                str(segment),
                source,
                cluster_label,
                candidates,
            )
        if isinstance(run_id, str) and run_id:
            candidate_bytes = 0
            for entry in current_doc.entries:
                if not (
                    entry.entry_type == "transcript"
                    and not entry.is_deleted
                    and not entry.is_modified
                    and entry.text == entry.original_text
                    and entry.membership_proven
                    and entry.run_id == run_id
                    and entry.segment_id == str(segment)
                    and entry.source == source
                    and entry.cluster_label == cluster_label
                ):
                    continue
                text_bytes = len(entry.original_text.encode("utf-8"))
                candidate_size = text_bytes * 2 + 512
                if (
                    text_bytes == 0
                    or text_bytes > 4096
                    or candidate_bytes + candidate_size > 24 * 1024
                    or len(candidates) >= 32
                ):
                    continue
                candidates.append(
                    {
                        "entry_id": entry.entry_id,
                        "source_digest": entry.source_digest,
                        "text": entry.original_text,
                        "words": word_tokens(entry.original_text),
                    }
                )
                candidate_bytes += candidate_size
    except Exception as exc:
        log.warning(
            "Could not prepare source-bound speaker split for %s: %s",
            session_dir.name,
            type(exc).__name__,
        )
    return SplitReviewContext(
        store,
        revision,
        source_sha256,
        run_id,
        str(segment),
        source,
        cluster_label,
        candidates,
    )


def decode_two_people_value(value: object) -> dict | None:
    """Return only the guarded structured split answer; ordinary names stay strings."""
    if isinstance(value, dict):
        decoded = value
    elif isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError):
            return None
    else:
        return None
    if (
        not isinstance(decoded, dict)
        or set(decoded)
        != {"action", "expected_revision", "expected_source_sha256", "items"}
        or decoded.get("action") != "two_people"
        or type(decoded.get("expected_revision")) is not int
        or not isinstance(decoded.get("expected_source_sha256"), str)
        or not isinstance(decoded.get("items"), list)
    ):
        return None
    return decoded


def is_two_people_attempt(value: object) -> bool:
    """Recognize structured attempts even when their payload is malformed."""
    return (isinstance(value, dict) and value.get("action") == "two_people") or (
        isinstance(value, str) and value.lstrip().startswith("{")
    )


def persist_two_people_decision(
    session_dir: Path,
    context: SplitReviewContext,
    value: dict,
) -> bool:
    """Validate source membership and persist a guarded saved split receipt."""
    store = context.store
    if (
        store is None
        or context.revision is None
        or context.source_sha256 is None
        or context.run_id is None
        or not context.candidates
        or value.get("expected_revision") != context.revision
        or value.get("expected_source_sha256") != context.source_sha256
    ):
        log.info(
            "Rejected stale or unbound two-person decision for %s", session_dir.name
        )
        return False
    candidate_by_id = {row["entry_id"]: row for row in context.candidates}
    items = value["items"]
    items_are_bound = bool(items)
    for item in items:
        if not isinstance(item, dict):
            items_are_bound = False
            break
        entry_id = item.get("entry_id")
        if (
            not isinstance(entry_id, str)
            or entry_id not in candidate_by_id
            or item.get("expected_digest") != candidate_by_id[entry_id]["source_digest"]
        ):
            items_are_bound = False
            break
    if not items_are_bound:
        log.info("Rejected unbound two-person source ranges for %s", session_dir.name)
        return False
    names = []
    from .mic_speaker_defaults import canonical_speaker_name

    for item in items:
        speakers = item.get("speakers")
        if (
            not isinstance(speakers, list)
            or not speakers
            or any(
                not isinstance(name, str) or canonical_speaker_name(name) is None
                for name in speakers
            )
        ):
            log.info(
                "Rejected incomplete two-person assignment for %s", session_dir.name
            )
            return False
        names.extend(canonical_speaker_name(name) for name in speakers)
    if any(name is None for name in names):
        log.info(
            "Rejected invalid speaker name in two-person decision for %s",
            session_dir.name,
        )
        return False
    if len(set(names)) != 2:
        log.info("Rejected non-two-person decision for %s", session_dir.name)
        return False

    from .recording_document import compute_entry_digest

    try:
        store.save_speaker_splits(
            session_dir.name,
            items=items,
            expected_revision=context.revision,
            expected_source_sha256=context.source_sha256,
            mutation_id="speaker-split-"
            + compute_entry_digest(
                {
                    "recording_id": session_dir.name,
                    "expected_revision": context.revision,
                    "source_sha256": context.source_sha256,
                    "items": items,
                }
            ),
        )
        return True
    except Exception as exc:
        log.warning(
            "Could not persist mixed-cluster exclusion for %s: %s",
            session_dir.name,
            type(exc).__name__,
        )
        return False


def persist_mixed_cluster_exclusion(
    session_dir: Path, context: SplitReviewContext
) -> bool:
    """Keep failed two-person attempts out of every later enrollment path."""
    if (
        context.store is None
        or context.revision is None
        or context.source_sha256 is None
        or context.run_id is None
    ):
        return False
    from .recording_document import compute_entry_digest

    intent = {
        "action": "speaker_split_exclusion",
        "recording_id": session_dir.name,
        "run_id": context.run_id,
        "segment_id": context.segment_id,
        "source": context.source,
        "cluster_label": context.cluster_label,
        "expected_revision": context.revision,
        "source_sha256": context.source_sha256,
    }
    try:
        context.store.exclude_mixed_speaker_cluster(
            session_dir.name,
            run_id=context.run_id,
            segment_id=context.segment_id,
            source=context.source,
            cluster_label=context.cluster_label,
            expected_revision=context.revision,
            expected_source_sha256=context.source_sha256,
            mutation_id="speaker-exclusion-" + compute_entry_digest(intent),
        )
        return True
    except Exception as exc:
        log.warning(
            "Could not persist mixed-cluster exclusion for %s: %s",
            session_dir.name,
            type(exc).__name__,
        )
        return False
