"""Durable additive recording documents, anchored edits, locks and search."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import stat
import threading
import time
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path

from .annotations import project_annotations
from .recording_document import (
    DOCUMENT_VERSION,
    MAX_DOCUMENT_BYTES,
    MAX_HISTORY_ENTRIES,
    MAX_MUTATION_RECEIPTS,
    RECORDING_DOCUMENT_FILENAME,
    RECORDING_DOCUMENT_LOCK_FILENAME,
    DocumentAction,
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentNotFoundError,
    DocumentReadOnlyError,
    DocumentSourceConflictError,
    DocumentValidationError,
    HistoryEntry,
    MutationReceipt,
    RecordingDocument,
    RecordingDocumentError,
    RecordingEntry,
    RecordingEntryEdit,
    RecordingSearchPage,
    RecordingSearchResult,
    _read_file_safe,
    _write_sidecar_atomic,
    compute_digest,
    compute_entry_digest,
    decode_search_cursor,
    encode_search_cursor,
    parse_sidecar_data,
    validate_fields,
    validate_session_address,
)
from .recording_document_io import ImportVerificationCache
from .recording_document_mutations import build_corrections, require_guards
from .session.active_marker import session_awaits_decision, session_is_live

__all__ = [
    "RecordingDocumentStore",
    "validate_session_address",
]


class RecordingDocumentStore:
    """Python-owned store for additive, revisioned recording documents."""

    def __init__(
        self,
        recordings_root: Path | str | None = None,
        recordings_dir: Path | str | None = None,
    ) -> None:
        target = recordings_root if recordings_root is not None else recordings_dir
        if target is None:
            from scarecrow.config import DEFAULT_RECORDINGS_DIR

            target = DEFAULT_RECORDINGS_DIR
        self.recordings_root = Path(target).expanduser().resolve()
        self._commit_lock = threading.Lock()
        self._closed = threading.Event()
        self._publication_lock = threading.Lock()
        self._import_cache = ImportVerificationCache()

    def close(self) -> bool:
        """Fence publication; False means an already publishing outcome is unknown."""
        acquired = self._publication_lock.acquire(timeout=0.1)
        self._closed.set()
        if acquired:
            self._publication_lock.release()
        return acquired

    @contextlib.contextmanager
    def _publish(self):
        with self._publication_lock:
            if self._closed.is_set():
                raise DocumentReadOnlyError("archive shutdown fenced publication")
            yield

    def _commit(self, session_dir: Path, data: dict[str, object]) -> None:
        with self._commit_lock:
            if self._closed.is_set():
                raise DocumentReadOnlyError("archive store is shutting down")
            current = compute_digest(_read_file_safe(session_dir / "transcript.jsonl"))
            if current != data["source_sha256"]:
                raise DocumentSourceConflictError("source changed before commit")
            parse_sidecar_data(json.dumps(data).encode("utf-8"))
            _write_sidecar_atomic(session_dir, data, self._publish)

    def _persist_revision(
        self,
        session_dir: Path,
        doc: RecordingDocument,
        history: HistoryEntry,
        receipt: MutationReceipt,
        corrections: dict[str, dict[str, object]],
    ) -> None:
        """Persist edit and undo revisions through the same atomic commit seam."""
        self._commit(
            session_dir,
            {
                "version": DOCUMENT_VERSION,
                "session_id": session_dir.name,
                "source_sha256": doc.source_sha256,
                "revision": receipt.revision,
                "corrections": corrections,
                "history": [
                    *[h.to_storage_dict() for h in doc.history],
                    history.to_storage_dict(),
                ],
                "receipts": [
                    *[r.to_dict() for r in doc.receipts][-MAX_MUTATION_RECEIPTS + 1 :],
                    receipt.to_dict(),
                ],
            },
        )

    def validate_address(self, address: str) -> Path:
        """Validate and resolve a recording catalog address."""
        return validate_session_address(self.recordings_root, address)

    @contextlib.contextmanager
    def _lock_session(
        self, session_dir: Path, timeout: float = 10.0
    ) -> Generator[None, None, None]:
        """Advisory file lock per recording directory across processes."""
        lock_file = session_dir / RECORDING_DOCUMENT_LOCK_FILENAME
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(lock_file, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise DocumentValidationError("document lock must be a regular file")
            deadline = time.monotonic() + max(0.1, timeout)
            locked = False
            while time.monotonic() < deadline:
                if self._closed.is_set():
                    raise DocumentReadOnlyError("archive store is shutting down")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except (BlockingIOError, OSError):
                    time.sleep(0.05)
            if not locked:
                raise DocumentCapacityError(
                    "timed out waiting for session document lock"
                )
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)

    def load_document(self, address: str) -> RecordingDocument:
        """Load the revisioned document and apply anchored corrections."""
        session_dir = self.validate_address(address)
        transcript_path = session_dir / "transcript.jsonl"
        if not transcript_path.exists():
            raise DocumentNotFoundError(
                f"transcript.jsonl missing in {session_dir.name}"
            )

        try:
            transcript_bytes = _read_file_safe(
                transcript_path, max_bytes=MAX_DOCUMENT_BYTES
            )
        except FileNotFoundError as exc:
            raise DocumentNotFoundError(
                f"transcript.jsonl missing in {session_dir.name}"
            ) from exc
        except OSError as exc:
            raise DocumentCorruptError(
                f"could not read transcript.jsonl: {exc}"
            ) from exc

        source_sha256 = compute_digest(transcript_bytes)
        try:
            raw_lines = transcript_bytes.decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise DocumentCorruptError("transcript is not valid UTF-8") from exc

        parsed_events: list[tuple[int, str, dict[str, object]]] = []
        for idx, line in enumerate(raw_lines):
            line_str = line.strip()
            if not line_str:
                continue
            try:
                event = json.loads(line_str)
            except json.JSONDecodeError as exc:
                raise DocumentCorruptError(
                    f"malformed jsonl record in transcript.jsonl at line {idx}"
                ) from exc
            if not isinstance(event, dict):
                raise DocumentCorruptError(
                    f"invalid jsonl record type (expected object) at line {idx}"
                )
            parsed_events.append((idx, line_str, event))

        raw_event_dicts: list[dict[str, object]] = []
        for idx, _line_str, ev in parsed_events:
            ev_copy = dict(ev)
            ev_copy["_raw_line_index"] = idx
            ev_copy["_raw_digest"] = compute_entry_digest(ev)
            raw_event_dicts.append(ev_copy)

        projected = project_annotations(raw_event_dicts)

        entries: list[RecordingEntry] = []
        for ev in projected:
            event_type = str(ev.get("type", ""))
            if event_type not in {"transcript", "note"}:
                continue
            idx = int(ev.get("_raw_line_index", 0))
            digest = str(ev.get("_raw_digest", compute_entry_digest(ev)))
            validate_fields(
                ev,
                {"text": str},
                {
                    "source": str,
                    "elapsed": float,
                    "timestamp": str,
                    "speaker": str,
                    "annotation_id": str,
                    "tag": str,
                },
            )
            text = ev["text"]
            ann_id = (
                str(ev["annotation_id"])
                if ev.get("annotation_id") is not None
                else None
            )
            entry_id = f"note_{ann_id}" if ann_id else f"line_{idx}"
            default_src = "mic" if event_type == "transcript" else "note"
            entries.append(
                RecordingEntry(
                    entry_id=entry_id,
                    line_index=idx,
                    source_digest=digest,
                    entry_type=event_type,
                    source=str(ev.get("source", default_src)),
                    elapsed=float(ev.get("elapsed", 0.0)),
                    timestamp=str(ev.get("timestamp", "")),
                    text=text,
                    original_text=text,
                    speaker=(
                        str(ev["speaker"]) if ev.get("speaker") is not None else None
                    ),
                    annotation_id=ann_id,
                    tag=str(ev["tag"]) if ev.get("tag") is not None else None,
                )
            )

        summary_text: str | None = None
        summary_path = session_dir / "summary.md"
        if summary_path.exists():
            try:
                summary_bytes = _read_file_safe(
                    summary_path, max_bytes=MAX_DOCUMENT_BYTES
                )
                summary_text = summary_bytes.decode("utf-8")
            except Exception as exc:
                raise DocumentCorruptError(f"could not read summary.md: {exc}") from exc

        is_read_only = False
        conflict_reason: str | None = None
        has_conflict = False

        if (session_dir / ".active").exists():
            is_read_only = True
            if session_is_live(session_dir):
                conflict_reason = "recording is currently active"
            elif session_awaits_decision(session_dir):
                conflict_reason = "recording awaits post-processing decision"
            else:
                conflict_reason = "recording has active or interrupted marker"

        # Imported artifacts remain read-only unless the durable receipt/index and
        # every immutable asset identity can be verified away from capture.
        if (session_dir / "iphone_events.jsonl").exists() or (
            session_dir / "phone_import.json"
        ).exists():
            try:
                from .recording_document import verify_import_provenance

                verify_import_provenance(
                    self.recordings_root, session_dir, self._import_cache
                )
            except (OSError, ValueError, RecordingDocumentError) as exc:
                is_read_only = True
                conflict_reason = f"unverified imported recording: {exc}"

        sidecar_path = session_dir / RECORDING_DOCUMENT_FILENAME
        if (session_dir / "corrections.json").exists() and not sidecar_path.exists():
            raise DocumentReadOnlyError("legacy correction sidecar requires migration")
        revision = 0
        history: list[HistoryEntry] = []
        receipts: list[MutationReceipt] = []
        retained_corrections: dict[str, dict[str, object]] = {}

        if sidecar_path.exists() or sidecar_path.is_symlink():
            raw_sidecar = _read_file_safe(sidecar_path, max_bytes=MAX_DOCUMENT_BYTES)
            (
                revision,
                sidecar_source_sha256,
                corrections,
                history,
                receipts,
            ) = parse_sidecar_data(raw_sidecar, session_dir.name)

            if sidecar_source_sha256 != source_sha256:
                has_conflict = True
                conflict_reason = "reprocessed transcript source hash mismatch"
                is_read_only = True

            receipts = [replace(r, session_id=address) for r in receipts]
            entries_by_id = {e.entry_id: i for i, e in enumerate(entries)}
            for key, corr in corrections.items():
                if corr.get("is_sidecar_addition"):
                    continue
                entry = next((e for e in entries if e.entry_id == key), None)
                if (
                    entry is None
                    or corr["line_index"] != entry.line_index
                    or corr["source_digest"] != entry.source_digest
                ):
                    has_conflict = is_read_only = True
                    conflict_reason = "saved correction anchor mismatch"
            retained_corrections = corrections if has_conflict else {}

            for corr_id, corr in ({} if has_conflict else corrections).items():
                is_addition = bool(corr.get("is_sidecar_addition", False))
                if is_addition:
                    new_entry = RecordingEntry(
                        entry_id=corr_id,
                        line_index=-1,
                        source_digest="",
                        entry_type=str(corr.get("entry_type", "note")),
                        source=str(corr.get("source", "sidecar")),
                        elapsed=float(corr.get("elapsed", 0.0)),
                        timestamp=str(corr.get("timestamp", "")),
                        text=str(corr.get("text", "")),
                        original_text=str(corr.get("original_text", "")),
                        speaker=(
                            str(corr["speaker"])
                            if corr.get("speaker") is not None
                            else None
                        ),
                        annotation_id=(
                            str(corr["annotation_id"])
                            if corr.get("annotation_id") is not None
                            else None
                        ),
                        tag=str(corr["tag"]) if corr.get("tag") is not None else None,
                        is_modified=True,
                        is_deleted=bool(corr.get("is_deleted", False)),
                        is_sidecar_addition=True,
                    )
                    entries.append(new_entry)
                    entries_by_id[corr_id] = len(entries) - 1
                    continue

                existing_idx = entries_by_id[corr_id]
                existing = entries[existing_idx]
                entries[existing_idx] = RecordingEntry(
                    entry_id=existing.entry_id,
                    line_index=existing.line_index,
                    source_digest=existing.source_digest,
                    entry_type=existing.entry_type,
                    source=existing.source,
                    elapsed=existing.elapsed,
                    timestamp=existing.timestamp,
                    text=str(corr.get("text", existing.original_text)),
                    original_text=existing.original_text,
                    speaker=existing.speaker,
                    annotation_id=existing.annotation_id,
                    tag=existing.tag,
                    is_modified=True,
                    is_deleted=bool(corr.get("is_deleted", False)),
                    is_sidecar_addition=existing.is_sidecar_addition,
                )

        return RecordingDocument(
            session_id=session_dir.name,
            source_sha256=source_sha256,
            revision=revision,
            entries=entries,
            history=history,
            receipts=receipts,
            has_conflict=has_conflict,
            conflict_reason=conflict_reason,
            summary_text=summary_text,
            is_read_only=is_read_only,
            retained_corrections=retained_corrections,
        )

    def apply_edits(
        self,
        address: str,
        *,
        edits: list[dict[str, object] | RecordingEntryEdit],
        mutation_id: str,
        expected_revision: int | None = None,
        expected_source_sha256: str | None = None,
    ) -> MutationReceipt:
        """Apply human corrections additively to the document sidecar."""
        if not mutation_id or not isinstance(mutation_id, str):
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
            if len(doc.history) >= MAX_HISTORY_ENTRIES:
                raise DocumentCapacityError("maximum history capacity reached")

            if not isinstance(edits, list) or not edits or len(edits) > 256:
                raise DocumentValidationError("edits must be a nonempty bounded list")
            entries_by_id = {e.entry_id: e for e in doc.entries}
            sidecar_path = session_dir / RECORDING_DOCUMENT_FILENAME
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
            )

            self._persist_revision(
                session_dir, doc, new_history_entry, new_receipt, new_corrections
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
    ) -> MutationReceipt:
        """Undo to a prior revision by recording an additive reversal."""
        if not mutation_id or not isinstance(mutation_id, str):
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
            require_guards(doc, expected_revision, expected_source_sha256)
            if len(doc.history) >= MAX_HISTORY_ENTRIES:
                raise DocumentCapacityError("maximum history capacity reached")
            if doc.revision == 0 or not doc.history:
                raise DocumentValidationError("no revisions available to undo")

            if target_revision is None:
                target_rev = doc.revision - 1
            else:
                target_rev = target_revision

            if (
                type(target_rev) is not int
                or target_rev < 0
                or target_rev >= doc.revision
            ):
                raise DocumentValidationError(
                    f"invalid target undo revision: {target_rev}"
                )

            # Reconstruct exact snapshot at target_rev
            target_snapshot: dict[str, dict[str, object]] = {}
            if target_rev > 0:
                for hist in doc.history:
                    if hist.revision == target_rev:
                        target_snapshot = dict(hist.details.get("snapshot", {}))
                        break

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
            )

            self._persist_revision(
                session_dir, doc, new_history_entry, new_receipt, target_snapshot
            )
            return new_receipt

    def search(
        self,
        query: str,
        *,
        cursor: str | None = None,
        batch_size: int = 10,
        cancellation_token: threading.Event | None = None,
        max_scan_per_call: int = 50,
    ) -> RecordingSearchPage:
        """Bounded corrected-text recording search with opaque cursors."""
        if not isinstance(query, str) or not query.strip():
            return RecordingSearchPage(
                results=[],
                next_cursor=None,
                has_more=False,
                incomplete=False,
            )
        if (
            type(batch_size) is not int
            or not 1 <= batch_size <= 100
            or type(max_scan_per_call) is not int
            or not 1 <= max_scan_per_call <= 100
        ):
            raise DocumentValidationError(f"invalid batch_size: {batch_size}")

        clean_query = query.strip().lower()

        try:
            candidates = sorted(
                p.name
                for p in self.recordings_root.iterdir()
                if p.is_dir()
                and not p.name.startswith(".")
                and not (p / ".discarded").exists()
            )
        except OSError:
            return RecordingSearchPage(
                results=[],
                next_cursor=None,
                has_more=False,
                incomplete=True,
            )

        binding = compute_digest(json.dumps([clean_query, candidates, batch_size]))
        start_index = decode_search_cursor(cursor, binding)
        if start_index > len(candidates):
            raise DocumentValidationError(
                f"cursor offset out of bounds: {start_index} > {len(candidates)}"
            )

        results: list[RecordingSearchResult] = []
        is_incomplete = False
        scanned_count = 0
        idx = start_index

        while idx < len(candidates):
            if cancellation_token is not None and cancellation_token.is_set():
                is_incomplete = True
                break
            if scanned_count >= max_scan_per_call:
                is_incomplete = True
                break

            name = candidates[idx]
            session_path = self.recordings_root / name
            scanned_count += 1
            idx += 1

            if session_path.is_symlink() or (session_path / ".discarded").exists():
                continue

            try:
                doc = self.load_document(name)
            except Exception:
                is_incomplete = True
                continue

            if doc.has_conflict:
                is_incomplete = True
                continue
            if doc.is_read_only:
                continue
            # Search only canonical corrected entries.
            matches: list[str] = []
            for entry in doc.entries:
                if entry.is_deleted:
                    continue
                if clean_query in entry.text.lower():
                    matches.append(entry.text)

            if matches:
                sample = matches[0]
                q_pos = sample.lower().find(clean_query)
                start_char = max(0, q_pos - 30)
                end_char = min(len(sample), q_pos + len(clean_query) + 50)
                snippet = sample[start_char:end_char].strip()
                if start_char > 0:
                    snippet = f"...{snippet}"
                if end_char < len(sample):
                    snippet = f"{snippet}..."

                results.append(
                    RecordingSearchResult(
                        address=name,
                        snippet=snippet,
                        match_count=len(matches),
                        revision=doc.revision,
                    )
                )

            if len(results) >= batch_size:
                break

        has_more = idx < len(candidates)
        next_cursor = encode_search_cursor(idx, binding) if has_more else None

        return RecordingSearchPage(
            results=results,
            next_cursor=next_cursor,
            has_more=has_more,
            incomplete=is_incomplete,
        )
