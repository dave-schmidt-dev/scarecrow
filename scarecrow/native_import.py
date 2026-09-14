"""Crash-safe import of immutable phone recording packages.

CloudKit transport stays in the native Mac process.  This module owns the
local trust boundary: validate staged bytes, make a canonical session visible
with one rename, journal its immutable identity, and retain the supervisor's
``.active`` marker until post-processing and every human decision are done.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import uuid
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from scarecrow.session import PHASE_AWAITING_DECISION

_IMPORT_THREAD_LOCK = threading.Lock()


class NativeImportError(RuntimeError):
    """A phone package could not be committed without risking data loss."""


class ChangeKind(StrEnum):
    """Cloud-zone change classes relevant to the Mac receiver."""

    PACKAGE = "package"
    ACKNOWLEDGEMENT = "acknowledgement"
    DELETION = "deletion"
    UNKNOWN = "unknown"


class TerminalDisposition(StrEnum):
    """Durable outcomes that permit a zone cursor to advance."""

    IMPORTED = "imported"
    DUPLICATE = "duplicate"
    QUARANTINED = "quarantined"
    IGNORED_ACKNOWLEDGEMENT = "ignored-acknowledgement"
    NOTED_DELETION = "noted-deletion"
    IGNORED_UNKNOWN = "ignored-unknown"


@dataclass(frozen=True)
class PhonePackage:
    """Validated identity and closed assets supplied by the native receiver."""

    session_id: str
    manifest_digest: str
    created_at: datetime
    audio_path: Path
    audio_sha256: str
    audio_bytes: int
    events_path: Path | None = None
    events_sha256: str | None = None
    events_bytes: int | None = None


@dataclass(frozen=True)
class ImportResult:
    """Terminal local disposition for one phone package."""

    disposition: TerminalDisposition
    session_dir: Path | None
    reason: str | None = None


@dataclass(frozen=True)
class ZoneChange:
    """Transport-neutral description of one changed or deleted zone record."""

    record_name: str
    record_type: str | None = None
    deleted: bool = False

    @property
    def kind(self) -> ChangeKind:
        if self.deleted:
            return ChangeKind.DELETION
        if self.record_type == "SessionAck":
            return ChangeKind.ACKNOWLEDGEMENT
        if self.record_type in {"SessionManifest", "SessionChunk", "SessionEvents"}:
            return ChangeKind.PACKAGE
        return ChangeKind.UNKNOWN


def _canonical_json(data: object) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")


_KNOWN_EVENT_KINDS = frozenset(
    {"transcript_segment", "note", "context", "task", "speaker_hint", "lifecycle"}
)
_LEGACY_EVENT_KIND_ALIASES = {"transcript": "transcript_segment"}
_TIMING_METADATA_KEYS = frozenset(
    {"range_start_ms", "range_end_ms", "capture_offset_ms", "commit_sequence"}
)
_SOURCE_ID_KEYS = ("annotation_source_id", "source_id", "source")


def _canonical_event_json(data: object) -> bytes:
    """Encode event rows in the Swift-compatible canonical JSON profile."""
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _known_event_kind(value: object) -> str | None:
    """Return a canonical known kind while retaining legacy transcript rows."""
    if not isinstance(value, str):
        return None
    canonical = _LEGACY_EVENT_KIND_ALIASES.get(value, value)
    return canonical if canonical in _KNOWN_EVENT_KINDS else None


def _validate_event_metadata(event: dict[str, object], number: int) -> None:
    """Reject malformed metadata before a known row reaches projection."""
    metadata = event.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise NativeImportError(f"events line {number} metadata is not an object")

    values: dict[str, object] = dict(event)
    if isinstance(metadata, dict):
        values.update(metadata)
    for key in _TIMING_METADATA_KEYS:
        value = values.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
            raise NativeImportError(f"events line {number} has invalid {key}")
    start = values.get("range_start_ms")
    end = values.get("range_end_ms")
    if isinstance(start, str) and isinstance(end, str) and int(start) > int(end):
        raise NativeImportError(
            f"events line {number} has an invalid millisecond range"
        )
    for key in _SOURCE_ID_KEYS:
        value = values.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise NativeImportError(
                f"events line {number} has invalid annotation source ID"
            )
        normalized = value.strip()
        if not normalized or len(normalized) > 128:
            raise NativeImportError(
                f"events line {number} has invalid annotation source ID"
            )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temp.open("wb") as handle:
        handle.write(_canonical_json(value))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class NativeImportStore:
    """Atomic canonical-session store and immutable phone identity index."""

    INDEX_NAME = ".native-import-index.json"
    STAGING_NAME = ".native-import-staging"
    QUARANTINE_NAME = ".native-import-quarantine"
    _SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,200}$")

    def __init__(self, recordings_dir: Path) -> None:
        self.recordings_dir = recordings_dir
        self.index_path = recordings_dir / self.INDEX_NAME
        self.staging_dir = recordings_dir / self.STAGING_NAME
        self.quarantine_dir = recordings_dir / self.QUARANTINE_NAME

    def import_package(self, package: PhonePackage) -> ImportResult:
        """Validate and atomically expose *package*, or quarantine a collision."""
        self._validate_identity(package)
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        with self._root_lock():
            return self._import_package_locked(package)

    def _import_package_locked(self, package: PhonePackage) -> ImportResult:
        """Import while holding the recordings-root process/thread lock."""
        index = self._read_index()
        base_name = package.created_at.astimezone().strftime("%Y-%m-%d_%H-%M-%S_phone")
        destination = self.recordings_dir / base_name
        prior = index.get(package.session_id)
        if prior is not None:
            if self._index_matches(prior, package):
                session_dir = self.recordings_dir / str(prior.get("directory", ""))
                if session_dir.is_dir():
                    try:
                        receipt = json.loads(
                            (session_dir / "phone_import.json").read_text(
                                encoding="utf-8"
                            )
                        )
                        exact_replay = self._receipt_matches(
                            receipt, package, session_dir
                        )
                    except (OSError, json.JSONDecodeError, AttributeError):
                        exact_replay = False
                    if exact_replay:
                        return ImportResult(TerminalDisposition.DUPLICATE, session_dir)
            return self._quarantine(package, "session identity conflicts with index")

        # Repair the independently atomic index if the process died after the
        # directory rename. Exact receipt and asset identities make this a
        # replay, while any mismatch continues to collision quarantine below.
        if destination.is_dir():
            try:
                receipt = json.loads(
                    (destination / "phone_import.json").read_text(encoding="utf-8")
                )
                exact_replay = self._receipt_matches(receipt, package, destination)
            except (OSError, json.JSONDecodeError, AttributeError):
                exact_replay = False
            if exact_replay:
                index[package.session_id] = self._index_entry(package, destination)
                _atomic_json(self.index_path, index)
                return ImportResult(TerminalDisposition.DUPLICATE, destination)

        stage = self.staging_dir / f"{package.session_id}-{uuid.uuid4().hex}"
        stage.mkdir(parents=True)
        try:
            self._copy_and_verify(
                package.audio_path,
                stage / "audio.wav",
                package.audio_sha256,
                package.audio_bytes,
            )
            if package.events_path is not None:
                assert package.events_sha256 is not None
                assert package.events_bytes is not None
                self._copy_and_verify(
                    package.events_path,
                    stage / "transcript.jsonl",
                    package.events_sha256,
                    package.events_bytes,
                )
                self._validate_jsonl(stage / "transcript.jsonl")
            else:
                (stage / "transcript.jsonl").write_text("", encoding="utf-8")

            receipt = {
                "audio_byte_count": package.audio_bytes,
                "audio_sha256": package.audio_sha256,
                "event_counts": self._event_counts(stage / "transcript.jsonl"),
                "imported_at": datetime.now(UTC)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
                "manifest_digest": package.manifest_digest,
                "session_id": package.session_id,
                "status": "imported",
                "v": 1,
            }
            if package.events_bytes is not None:
                receipt["events_byte_count"] = package.events_bytes
            if package.events_sha256 is not None:
                receipt["events_sha256"] = package.events_sha256
            _atomic_json(stage / "phone_import.json", receipt)
            self._write_active_marker(stage, phase="native-import-processing")
            _fsync_directory(stage)

            if destination.exists():
                return self._quarantine_stage(
                    package, stage, "canonical timestamp directory already exists"
                )
            os.replace(stage, destination)
            _fsync_directory(self.recordings_dir)

            index[package.session_id] = self._index_entry(package, destination)
            _atomic_json(self.index_path, index)
            _fsync_directory(self.recordings_dir)
            return ImportResult(TerminalDisposition.IMPORTED, destination)
        except Exception:
            if stage.exists():
                self._quarantine_stage(package, stage, "validation or commit failed")
            raise

    def mark_processing_complete(
        self, session_dir: Path, pending_decisions: Iterable[str]
    ) -> None:
        """Persist processing completion; retain ownership for decisions."""
        pending = sorted(set(pending_decisions))
        # Processing completion is not archival. With no decisions there is
        # no resolution action that could otherwise close ownership, so keep
        # an explicit archive-required state rather than silently releasing.
        self._update_marker(
            session_dir,
            phase=PHASE_AWAITING_DECISION,
            processing_complete=True,
            pending_decisions=pending,
            resolved_decisions=[],
            archive_required=not pending,
        )

    def resolve_decision(self, session_dir: Path, decision_id: str) -> bool:
        """Resolve one durable decision, clearing ownership only after the last."""
        marker = self._read_marker(session_dir)
        if marker.get("owner") != "native-import-supervisor":
            raise NativeImportError("active marker belongs to another owner domain")
        pending = set(marker.get("pending_decisions", []))
        if decision_id not in pending:
            raise NativeImportError(f"unknown pending decision: {decision_id}")
        pending.remove(decision_id)
        resolved = set(marker.get("resolved_decisions", []))
        resolved.add(decision_id)
        if not pending and marker.get("processing_complete") is True:
            (session_dir / ".active").unlink(missing_ok=True)
            return True
        self._update_marker(
            session_dir,
            phase=PHASE_AWAITING_DECISION,
            processing_complete=marker.get("processing_complete") is True,
            pending_decisions=sorted(pending),
            resolved_decisions=sorted(resolved),
        )
        return False

    def archive(self, session_dir: Path) -> None:
        """Explicit user archive is the sole override for unresolved decisions."""
        marker = self._read_marker(session_dir)
        if marker.get("owner") != "native-import-supervisor":
            raise NativeImportError("active marker belongs to another owner domain")
        (session_dir / ".active").unlink(missing_ok=True)

    def _read_index(self) -> dict[str, dict[str, object]]:
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise NativeImportError("native import index is unreadable") from exc
        if not isinstance(raw, dict):
            raise NativeImportError("native import index is not an object")
        return raw

    @contextmanager
    def _root_lock(self) -> Iterable[None]:
        """Serialize index/visibility commits across threads and processes."""
        import fcntl

        lock_path = self.recordings_dir / ".native-import.lock"
        with _IMPORT_THREAD_LOCK, lock_path.open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _index_entry(package: PhonePackage, destination: Path) -> dict[str, object]:
        return {
            "audio_bytes": package.audio_bytes,
            "audio_sha256": package.audio_sha256,
            "directory": destination.name,
            "events_bytes": package.events_bytes,
            "events_sha256": package.events_sha256,
            "manifest_digest": package.manifest_digest,
        }

    @staticmethod
    def _index_matches(prior: dict[str, object], package: PhonePackage) -> bool:
        return (
            prior.get("manifest_digest") == package.manifest_digest
            and prior.get("audio_sha256") == package.audio_sha256
            and prior.get("audio_bytes") == package.audio_bytes
            and prior.get("events_sha256") == package.events_sha256
            and prior.get("events_bytes") == package.events_bytes
        )

    @staticmethod
    def _receipt_matches(
        receipt: dict, package: PhonePackage, destination: Path
    ) -> bool:
        if (
            receipt.get("session_id") != package.session_id
            or receipt.get("manifest_digest") != package.manifest_digest
            or receipt.get("audio_sha256") != package.audio_sha256
            or receipt.get("audio_byte_count") != package.audio_bytes
            or receipt.get("events_sha256") != package.events_sha256
            or receipt.get("events_byte_count") != package.events_bytes
        ):
            return False
        audio = destination / "audio.wav"
        if (
            audio.stat().st_size != package.audio_bytes
            or _sha256(audio) != package.audio_sha256
        ):
            return False
        transcript = destination / "transcript.jsonl"
        if package.events_path is None:
            return transcript.stat().st_size == 0
        assert package.events_bytes is not None
        assert package.events_sha256 is not None
        return (
            transcript.stat().st_size == package.events_bytes
            and _sha256(transcript) == package.events_sha256
        )

    def _validate_identity(self, package: PhonePackage) -> None:
        if not self._SAFE_ID.fullmatch(package.session_id):
            raise NativeImportError("unsafe phone session identity")
        if not re.fullmatch(r"[0-9a-f]{64}", package.manifest_digest):
            raise NativeImportError("invalid manifest digest")
        if package.events_path is None != (package.events_sha256 is None):
            raise NativeImportError("events path and digest must appear together")
        if package.events_path is None != (package.events_bytes is None):
            raise NativeImportError("events path and byte count must appear together")

    @staticmethod
    def _copy_and_verify(source: Path, target: Path, digest: str, size: int) -> None:
        if size <= 0 or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise NativeImportError("asset identity is invalid")
        with source.open("rb") as src, target.open("wb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        actual_size = target.stat().st_size
        actual_digest = _sha256(target)
        if actual_size != size or actual_digest != digest:
            raise NativeImportError("staged asset does not match its manifest")

    @staticmethod
    def _validate_jsonl(path: Path) -> None:
        with path.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                try:
                    value = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise NativeImportError(
                        f"events line {number} is not JSON"
                    ) from exc
                if not isinstance(value, dict):
                    raise NativeImportError(f"events line {number} is not an object")
                kind = _known_event_kind(value.get("kind", value.get("type")))
                # An unknown future kind is syntactically durable input.  Keep
                # it in the immutable transcript but do not project or count it.
                if kind is not None:
                    _validate_event_metadata(value, number)
                canonical = _canonical_event_json(value)
                # Legacy Python rows used ASCII escaping. They remain valid
                # imports while new event rows use raw UTF-8 like Swift.
                legacy_canonical = _canonical_json(value)
                actual = line.rstrip("\n").encode("utf-8")
                if actual not in {canonical, legacy_canonical}:
                    raise NativeImportError(
                        f"events line {number} is not canonical JSON"
                    )

    @staticmethod
    def _event_counts(path: Path) -> dict[str, int]:
        # Match ``ScarecrowEventsAsset.eventCounts`` so Python-authored
        # receipts have the exact shared-domain shape, including zero counts.
        counts: dict[str, int] = {kind: 0 for kind in sorted(_KNOWN_EVENT_KINDS)}
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                event = json.loads(line)
                kind = _known_event_kind(event.get("kind", event.get("type")))
                if kind is not None:
                    counts[kind] += 1
        return counts

    def _quarantine(self, package: PhonePackage, reason: str) -> ImportResult:
        target = self.quarantine_dir / (
            f"{package.session_id}-{package.manifest_digest[:16]}"
        )
        target.mkdir(parents=True, exist_ok=True)
        _atomic_json(
            target / "quarantine.json",
            {"reason": reason, "session_id": package.session_id},
        )
        return ImportResult(TerminalDisposition.QUARANTINED, None, reason)

    def _quarantine_stage(
        self, package: PhonePackage, stage: Path, reason: str
    ) -> ImportResult:
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        target = self.quarantine_dir / (
            f"{package.session_id}-{package.manifest_digest[:16]}"
        )
        if target.exists():
            target = target.with_name(f"{target.name}-{os.getpid()}")
        os.replace(stage, target)
        _atomic_json(
            target / "quarantine.json",
            {"reason": reason, "session_id": package.session_id},
        )
        return ImportResult(TerminalDisposition.QUARANTINED, None, reason)

    @staticmethod
    def _read_marker(session_dir: Path) -> dict:
        try:
            value = json.loads((session_dir / ".active").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise NativeImportError("active marker is unreadable") from exc
        if not isinstance(value, dict):
            raise NativeImportError("active marker is malformed")
        return value

    @staticmethod
    def _write_active_marker(session_dir: Path, *, phase: str) -> None:
        marker = {
            "pid": os.getpid(),
            "start": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "phase": phase,
            "owner": "native-import-supervisor",
        }
        try:
            import psutil

            marker["create_time"] = psutil.Process().create_time()
        except (ImportError, OSError):
            pass
        _atomic_json(session_dir / ".active", marker)

    def _update_marker(self, session_dir: Path, **updates: object) -> None:
        marker = self._read_marker(session_dir)
        if marker.get("owner") != "native-import-supervisor":
            raise NativeImportError("active marker belongs to another owner domain")
        marker.update(updates)
        _atomic_json(session_dir / ".active", marker)


class DurableChangeConsumer:
    """Advance a change token only after every change has a terminal journal."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.dispositions_path = state_dir / "zone-dispositions.json"
        self.token_path = state_dir / "zone-token"

    def consume(
        self,
        changes: Iterable[ZoneChange],
        next_token: bytes,
        import_package: Callable[[ZoneChange], TerminalDisposition],
    ) -> list[TerminalDisposition]:
        """Classify and durably dispose of a complete fetched change page."""
        journal = self._read_journal()
        outcomes: list[TerminalDisposition] = []
        for change in changes:
            if change.kind is ChangeKind.PACKAGE:
                outcome = import_package(change)
                if outcome not in {
                    TerminalDisposition.IMPORTED,
                    TerminalDisposition.DUPLICATE,
                    TerminalDisposition.QUARANTINED,
                }:
                    raise NativeImportError("package lacks a terminal disposition")
            elif change.kind is ChangeKind.ACKNOWLEDGEMENT:
                outcome = TerminalDisposition.IGNORED_ACKNOWLEDGEMENT
            elif change.kind is ChangeKind.DELETION:
                outcome = TerminalDisposition.NOTED_DELETION
            else:
                outcome = TerminalDisposition.IGNORED_UNKNOWN
            journal[change.record_name] = outcome.value
            _atomic_json(self.dispositions_path, journal)
            outcomes.append(outcome)

        self.state_dir.mkdir(parents=True, exist_ok=True)
        temp = self.token_path.with_name(f".{self.token_path.name}.tmp")
        with temp.open("wb") as handle:
            handle.write(next_token)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.token_path)
        _fsync_directory(self.state_dir)
        return outcomes

    def _read_journal(self) -> dict[str, str]:
        try:
            value = json.loads(self.dispositions_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise NativeImportError("zone disposition journal is unreadable") from exc
        if not isinstance(value, dict):
            raise NativeImportError("zone disposition journal is malformed")
        return value


class NativePostProcessingQueue:
    """Run derived work independently while the supervisor retains ownership."""

    def __init__(self, store: NativeImportStore) -> None:
        self.store = store

    def process(
        self,
        session_dir: Path,
        processor: Callable[[Path], Iterable[str]],
    ) -> list[str]:
        """Run *processor* and persist any returned decision IDs.

        The processor is deliberately callback-driven and receives no stdin.
        Failures leave ``.active`` in the processing phase for relaunch.
        """
        decisions = sorted(set(processor(session_dir)))
        self.store.mark_processing_complete(session_dir, decisions)
        return decisions
