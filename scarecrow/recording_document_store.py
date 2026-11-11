"""Durable additive recording documents, anchored edits, locks and search."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import stat
import threading
import time
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path

from .recording_document import (
    MAX_HISTORY_BYTES,
    DocumentCapacityError,
    DocumentConflictError,
    DocumentCorruptError,
    DocumentReadOnlyError,
    DocumentSourceConflictError,
    DocumentUnsupportedVersionError,
    DocumentValidationError,
    HistoryEntry,
    MutationReceipt,
    RecordingDocument,
    RecordingDocumentError,
    RecordingEntry,
    RecordingSearchPage,
    RecordingSearchResult,
    _read_file_safe,
    _write_sidecar_atomic,
    compute_digest,
    decode_search_cursor,
    encode_search_cursor,
    parse_sidecar_data,
    validate_session_address,
)
from .recording_document_history import (
    build_history_payload,
    history_envelope,
    state_at,
    validate_machine,
)
from .recording_document_io import ImportVerificationCache
from .recording_document_mutations import (
    RecordingMutationsMixin,
)
from .recording_document_projection import (
    METADATA_KEYS,
    ROSTER_NAMES_KEY,
    SUMMARY_KEY,
    VOICE_KEY,
    apply_projection,
)
from .recording_summary_selection import select_summary_version
from .recording_voice_assignments import assign_voice, load_base_evidence, read_voices
from .session.active_marker import session_awaits_decision, session_is_live
from .session_layout import (
    RECORDING_DOCUMENT,
    RECORDING_DOCUMENT_LOCK,
    RECORDING_DOCUMENT_PREVIOUS,
    state_dir,
)

__all__ = [
    "RecordingDocumentStore",
    "validate_session_address",
]


class RecordingDocumentStore(RecordingMutationsMixin):
    """Python-owned store for additive, revisioned recording documents."""

    def __init__(
        self,
        recordings_root: Path | str | None = None,
        recordings_dir: Path | str | None = None,
        *,
        history_byte_budget: int = MAX_HISTORY_BYTES,
    ) -> None:
        target = recordings_root if recordings_root is not None else recordings_dir
        if target is None:
            from scarecrow.config import DEFAULT_RECORDINGS_DIR

            target = DEFAULT_RECORDINGS_DIR
        self.recordings_root = Path(target).expanduser().resolve()
        from .session.rename_handoff import RecordingFence

        self.trash_fence = RecordingFence(self.recordings_root)
        self._commit_lock = threading.Lock()
        self._closed = threading.Event()
        self._publication_lock = threading.Lock()
        self._import_cache = ImportVerificationCache()
        if (
            type(history_byte_budget) is not int
            or not 2 <= history_byte_budget <= MAX_HISTORY_BYTES
        ):
            raise DocumentValidationError("invalid history byte budget")
        self.history_byte_budget = history_byte_budget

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
            self.trash_fence.check(session_dir.name)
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
        *,
        acknowledge_nonundoable: bool = False,
    ) -> None:
        """Persist edit and undo revisions through the same atomic commit seam."""
        payload = build_history_payload(
            doc,
            history,
            receipt,
            corrections,
            max_bytes=self.history_byte_budget,
            acknowledge_nonundoable=acknowledge_nonundoable,
        )
        payload["session_id"] = session_dir.name
        self._commit(session_dir, payload)

    def update_participants(self, recording_id: str, metadata: dict, **guards):
        """Persist guarded organization metadata through the canonical history."""
        from .recording_document_participants import update_participants

        return update_participants(self, recording_id, metadata, **guards)

    def update_machine_state(self, address: str, state: dict[str, object]) -> int:
        """Update bounded producer state without a human operation or undo slot."""
        session_dir = self.validate_address(address)
        with self._lock_session(session_dir):
            doc = self.load_document(address)
            if doc.is_read_only or doc.has_conflict:
                raise DocumentReadOnlyError(
                    "machine state requires an editable document"
                )
            machine = {"revision": doc.machine_revision + 1, "state": state}
            validate_machine(machine)
            current = state_at(
                doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
            )
            payload = build_history_payload(
                doc, None, None, current, max_bytes=self.history_byte_budget
            )
            payload["machine"] = machine
            self._commit(session_dir, payload)
            return machine["revision"]

    def validate_address(self, address: str) -> Path:
        """Validate and resolve a recording catalog address."""
        self.trash_fence.check(address)
        return validate_session_address(self.recordings_root, address)

    def session_lock(self, address: str):
        """Cross-process lock for the recording at ``address`` (handoff rebind)."""
        return self._lock_session(self.validate_address(address))

    @contextlib.contextmanager
    def _lock_session(
        self, session_dir: Path, timeout: float = 10.0, *, _trash_owner=False
    ) -> Generator[None, None, None]:
        """Advisory file lock per recording directory across processes."""
        permit = None if _trash_owner else self.trash_fence.acquire(session_dir.name)
        lock_file = RECORDING_DOCUMENT_LOCK.at(session_dir)
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(lock_file, flags, 0o600)
        except BaseException:
            if permit is not None:
                permit.release()
            raise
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
            if permit is not None:
                permit.release()

    def load_document(
        self, address: str, *, _resolve_summary: bool = True
    ) -> RecordingDocument:
        """Load the revisioned document under a root-scoped read permit."""
        with self.trash_fence.admission(address):
            return self._load_document(address, _resolve_summary=_resolve_summary)

    def _load_document(self, address: str, *, _resolve_summary=True):
        """Project source and corrections while the caller retains admission."""
        session_dir = self.validate_address(address)
        from .recording_document_io import load_source_entries

        source_sha256, entries = load_source_entries(session_dir)

        summary_text = None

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

        sidecar_path = RECORDING_DOCUMENT.at(session_dir)
        revision = 0
        history: list[HistoryEntry] = []
        receipts: list[MutationReceipt] = []
        retained_corrections: dict[str, dict[str, object]] = {}
        history_metadata = {}
        corrections = {}
        from .recording_document_io import (
            has_retained_upgrade,
            read_previous_generation,
            read_sidecar_or_recovery,
        )

        present = (
            sidecar_path.exists()
            or sidecar_path.is_symlink()
            or has_retained_upgrade(session_dir)
        )
        if present or (
            RECORDING_DOCUMENT_PREVIOUS.at(session_dir).exists()
            and read_previous_generation(session_dir) is not None
        ):
            try:
                raw_sidecar = read_sidecar_or_recovery(session_dir) if present else None
                if raw_sidecar is None:
                    raise (
                        DocumentValidationError("sidecar disappeared during read")
                        if present
                        else DocumentCorruptError("recording_document.json is missing")
                    )
                (
                    revision,
                    sidecar_source_sha256,
                    corrections,
                    history,
                    receipts,
                ) = parse_sidecar_data(raw_sidecar, session_dir.name)
                history_metadata = history_envelope(raw_sidecar)
            except DocumentCorruptError as exc:
                # Show the last good generation read-only; never promote it.
                raw_sidecar = read_previous_generation(session_dir)
                if raw_sidecar is None:
                    raise
                (
                    revision,
                    sidecar_source_sha256,
                    corrections,
                    history,
                    receipts,
                ) = parse_sidecar_data(raw_sidecar, session_dir.name)
                history_metadata = history_envelope(raw_sidecar)
                is_read_only = True
                conflict_reason = (
                    f"correction-state-recovered: {exc}; showing the previous "
                    "saved generation read-only"
                    + (f"; {conflict_reason}" if conflict_reason else "")
                )
            except DocumentUnsupportedVersionError as exc:
                revision, sidecar_source_sha256 = exc.revision, exc.source_sha256
                corrections = {}
                is_read_only = True
                conflict_reason = (
                    f"correction-state-unavailable: {exc}; history incomplete"
                    + (f"; {conflict_reason}" if conflict_reason else "")
                )

            if sidecar_source_sha256 != source_sha256:
                has_conflict = True
                conflict_reason = (
                    f"{conflict_reason}; source hash mismatch"
                    if conflict_reason
                    else "reprocessed transcript source hash mismatch"
                )
                is_read_only = True

            receipts = [replace(r, session_id=address) for r in receipts]
            entries_by_id = {e.entry_id: i for i, e in enumerate(entries)}
            for key, corr in corrections.items():
                if key in METADATA_KEYS or corr.get("is_sidecar_addition"):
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
                if corr_id in METADATA_KEYS:
                    continue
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
                    run_id=existing.run_id,
                    segment_id=existing.segment_id,
                    cluster_label=existing.cluster_label,
                    membership_proven=existing.membership_proven,
                    annotation_id=existing.annotation_id,
                    tag=existing.tag,
                    is_modified=True,
                    is_deleted=bool(corr.get("is_deleted", False)),
                    is_sidecar_addition=existing.is_sidecar_addition,
                )

        doc = RecordingDocument(
            session_id=session_dir.name,
            source_sha256=source_sha256,
            revision=revision,
            document_version=history_metadata.get("version", 2),
            entries=entries,
            history=history,
            receipts=receipts,
            has_conflict=has_conflict,
            conflict_reason=conflict_reason,
            summary_text=summary_text,
            is_read_only=is_read_only,
            retained_corrections=retained_corrections,
            base_revision=history_metadata.get("base_revision", 0),
            history_checkpoint=history_metadata.get("history_checkpoint", {}),
            horizon_shortened=history_metadata.get("horizon_shortened", False),
            machine_revision=history_metadata.get("machine", {}).get("revision", 0),
            machine_state=history_metadata.get("machine", {}).get("state", {}),
        )
        if doc.correction_state_available and not doc.has_conflict:
            from .recording_document_io import load_display_evidence

            doc.voice_base = load_base_evidence(session_dir)
            doc.voice_evidence = load_display_evidence(session_dir)
            voice = corrections.get(VOICE_KEY, {}).get("value", {})
            doc.voice_assignments = voice.get("assignments", {})
            doc.entry_voice_overrides = voice.get("entries", {})
            doc.roster_names = corrections.get(ROSTER_NAMES_KEY, {}).get("value", {})
            for decision in [
                *doc.voice_assignments.values(),
                *doc.entry_voice_overrides.values(),
                *([doc.roster_names] if doc.roster_names else []),
            ]:
                if (
                    decision.get("recording_id") != doc.session_id
                    or decision.get("source_sha256") != doc.source_sha256
                ):
                    raise DocumentSourceConflictError("foreign voice assignment origin")
            doc.summary_selection = corrections.get(SUMMARY_KEY, {}).get("value", {})
            from .recording_document_participants import load_participants

            doc.participant_metadata = load_participants(doc, session_dir, corrections)
            if doc.participant_metadata:
                doc.document_version = max(doc.document_version, 3)
            from .recording_document_metadata import feature_metadata

            doc.feature_metadata = feature_metadata(corrections)
            from .recording_document_split_metadata import (
                HUMAN_SPEAKER_SPLITS_KEY,
                validate_split_metadata,
            )

            split_wrapper = doc.feature_metadata.get(HUMAN_SPEAKER_SPLITS_KEY)
            if split_wrapper:
                validate_split_metadata(split_wrapper["value"], doc)
            apply_projection(doc)
        from .recording_selected_summary import resolve_selected_summary

        if _resolve_summary:
            resolve_selected_summary(session_dir, doc)
        return doc

    def recording_voice_read(self, recording_id: str) -> dict:
        """Read the canonical versioned voice mapping."""
        return read_voices(self, recording_id)

    def recording_voice_assign(self, recording_id: str, **kwargs) -> MutationReceipt:
        """Persist a guarded human decision in bounded history."""
        return assign_voice(self, recording_id, **kwargs)

    def save_speaker_splits(self, recording_id: str, **kwargs) -> MutationReceipt:
        """Save guarded Unicode source ranges and mixed-cluster exclusions."""
        from .recording_speaker_splits import save_speaker_splits

        return save_speaker_splits(self, recording_id, **kwargs)

    def exclude_mixed_speaker_cluster(
        self, recording_id: str, **kwargs
    ) -> MutationReceipt:
        """Persist one guarded mixed-cluster exclusion without speaker ranges."""
        from .recording_speaker_splits import save_mixed_cluster_exclusion

        return save_mixed_cluster_exclusion(self, recording_id, **kwargs)

    def snapshot_for_job(self, recording_id: str, expected_revision: int):
        """Freeze a canonical guarded job input under the recording lock."""
        from .recording_effective_snapshot import effective_snapshot

        return effective_snapshot(self, recording_id, expected_revision)

    def save_human_draft(self, recording_id: str, **guards) -> dict:
        """Persist one bounded debounce without adding an Undo/history entry."""
        from .recording_human_drafts import save_draft

        return save_draft(self, recording_id, **guards)

    def finish_human_draft(self, recording_id: str, **guards) -> dict:
        """Seal/cancel/reconcile the original durable editing transaction."""
        from .recording_human_drafts import finish_draft

        return finish_draft(self, recording_id, **guards)

    def select_summary_version(
        self,
        recording_id: str,
        version_id: str,
        expected_revision: int,
        mutation_id: str,
        expected_source_sha256: str | None = None,
    ) -> MutationReceipt:
        """Select contained verified immutable metadata without inference."""
        return select_summary_version(
            self,
            recording_id,
            version_id,
            expected_revision,
            mutation_id,
            expected_source_sha256,
        )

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

            if doc.has_conflict or not doc.correction_state_available:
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
                        document_version=doc.document_version,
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


TRASH_SOURCE_EXCLUDED = frozenset(
    {
        ".scarecrow-trash-action.json",
        *RECORDING_DOCUMENT_LOCK.relative_names(),
        ".active.claim.lock",
    }
)

MAX_SOURCE_BYTES = 16 * 1024**3
MAX_SOURCE_SECONDS = 15.0
MAX_SOURCE_ENTRIES = 8192
MAX_SOURCE_FILES = 4096
MAX_SOURCE_DEPTH = 8


def source_identity(directory: Path) -> tuple[str, str]:
    """Hash exact bounded regular-file manifest, excluding token and lock files.

    SHA256 compact sorted-key JSON [{path,size,sha256},...], sorted POSIX path.
    Limits: 16 GiB, 15 seconds, 8192 entries, 4096 files, eight directory levels.
    Exhaustion refuses admission; it never produces an approximate digest.
    """
    if not directory.is_absolute() or any(
        p.is_symlink() for p in (directory, *directory.parents)
    ):
        raise DocumentValidationError("Trash source must not traverse symlinks")
    state_dir(directory)  # a mid-migration layout raises: no trustworthy manifest
    started, total, entries = time.monotonic(), 0, 0
    manifest, directories_seen, files_seen = [], {}, {}

    def stamp(path):
        item = path.lstat()
        return item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_mode

    for current, directories, files in os.walk(directory, followlinks=False):
        current = Path(current)
        if len(current.relative_to(directory).parts) > MAX_SOURCE_DEPTH:
            raise DocumentValidationError("Trash source depth exceeds bound")
        directories_seen[current] = stamp(current)
        if not stat.S_ISDIR(directories_seen[current][4]):
            raise DocumentValidationError("Trash source is not a regular directory")
        for name in directories + files:
            entries += 1
            if (
                entries > MAX_SOURCE_ENTRIES
                or time.monotonic() - started > MAX_SOURCE_SECONDS
            ):
                raise DocumentValidationError("Trash source entry/time bound exceeded")
            path = current / name
            if path.is_symlink():
                raise DocumentValidationError("Trash source contains symlink")
        for name in files:
            path = current / name
            relative = path.relative_to(directory).as_posix()
            if relative in TRASH_SOURCE_EXCLUDED:
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or not before.st_mode & 0o444:
                    raise DocumentValidationError("Trash source contains special file")
                digest = hashlib.sha256()
                while chunk := os.read(fd, 1024 * 1024):
                    total += len(chunk)
                    if (
                        total > MAX_SOURCE_BYTES
                        or time.monotonic() - started > MAX_SOURCE_SECONDS
                    ):
                        raise DocumentValidationError(
                            "Trash source byte/time bound exceeded"
                        )
                    digest.update(chunk)
                after = os.fstat(fd)
                expected = (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                    before.st_mode,
                )
                actual = (
                    after.st_dev,
                    after.st_ino,
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_mode,
                )
                if expected != actual or stamp(path) != actual:
                    raise DocumentConflictError("Trash source changed while hashing")
                files_seen[path] = actual
                manifest.append(
                    {
                        "path": relative,
                        "size": after.st_size,
                        "sha256": digest.hexdigest(),
                    }
                )
                if len(manifest) > MAX_SOURCE_FILES:
                    raise DocumentValidationError("Trash source manifest exceeds bound")
            finally:
                os.close(fd)
    if not directories_seen or any(
        stamp(path) != value
        for path, value in (*directories_seen.items(), *files_seen.items())
    ):
        raise DocumentConflictError("Trash source tree changed while hashing")
    manifest.sort(key=lambda item: item["path"])
    if not any(item["path"] == "transcript.jsonl" for item in manifest):
        raise DocumentValidationError("Trash source transcript missing")
    info = directories_seen[directory]
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest(), f"{info[0]}:{info[1]}"


def trash_location(value):
    from urllib.parse import unquote, urlsplit

    raw = str(value)
    parsed = urlsplit(raw)
    if parsed.scheme:
        if (
            parsed.scheme != "file"
            or parsed.netloc not in {"", "localhost"}
            or parsed.query
            or parsed.fragment
        ):
            raise DocumentValidationError("invalid local recovery URL")
        raw = unquote(parsed.path)
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise DocumentValidationError("explicit absolute local location required")
    return path
