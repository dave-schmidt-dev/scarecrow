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


class NativeImportContentError(NativeImportError):
    """Terminal invalid package content that is safe to acknowledge once quarantined."""

    disposition = "content-invalid"


class NativeImportRetryableIOError(NativeImportError):
    """Retryable storage failure that must not advance transport state."""

    disposition = "retryable-io"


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
CANONICAL_EVENTS_NAME = "iphone_events.jsonl"
LEGACY_TRANSCRIPT_NAME = "transcript.jsonl"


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
        raise NativeImportContentError(
            f"events line {number} metadata is not an object"
        )

    values: dict[str, object] = dict(event)
    if isinstance(metadata, dict):
        values.update(metadata)
    for key in _TIMING_METADATA_KEYS:
        value = values.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
            raise NativeImportContentError(f"events line {number} has invalid {key}")
    start = values.get("range_start_ms")
    end = values.get("range_end_ms")
    if isinstance(start, str) and isinstance(end, str) and int(start) > int(end):
        raise NativeImportContentError(
            f"events line {number} has an invalid millisecond range"
        )
    for key in _SOURCE_ID_KEYS:
        value = values.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise NativeImportContentError(
                f"events line {number} has invalid annotation source ID"
            )
        normalized = value.strip()
        if not normalized or len(normalized) > 128:
            raise NativeImportContentError(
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
        try:
            self._validate_identity(package)
        except NativeImportContentError as exc:
            # The session identity is checked before it is ever interpolated
            # into a directory name. Unsafe identities cannot be quarantined
            # on disk, but are still a terminal disposition for the caller.
            if self._SAFE_ID.fullmatch(package.session_id):
                return self._quarantine(package, str(exc))
            return ImportResult(TerminalDisposition.QUARANTINED, None, str(exc))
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
                    except FileNotFoundError:
                        exact_replay = False
                    except OSError:
                        raise
                    except (json.JSONDecodeError, AttributeError):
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
            except FileNotFoundError:
                exact_replay = False
            except OSError:
                raise
            except (json.JSONDecodeError, AttributeError):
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
                canonical_events = stage / CANONICAL_EVENTS_NAME
                self._copy_and_verify(
                    package.events_path,
                    canonical_events,
                    package.events_sha256,
                    package.events_bytes,
                )
                events = self._validate_jsonl(canonical_events)
                self._write_legacy_projection(
                    stage / LEGACY_TRANSCRIPT_NAME, events, destination.name
                )
            else:
                canonical_events = stage / CANONICAL_EVENTS_NAME
                with canonical_events.open("wb") as handle:
                    handle.flush()
                    os.fsync(handle.fileno())
                self._write_legacy_projection(
                    stage / LEGACY_TRANSCRIPT_NAME, [], destination.name
                )

            receipt = {
                "audio_byte_count": package.audio_bytes,
                "audio_sha256": package.audio_sha256,
                "event_counts": self._event_counts(stage / CANONICAL_EVENTS_NAME),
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
        except NativeImportContentError as exc:
            if stage.exists():
                return self._quarantine_stage(package, stage, str(exc))
            return self._quarantine(package, str(exc))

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
        canonical_events = destination / CANONICAL_EVENTS_NAME
        if package.events_path is None:
            return canonical_events.stat().st_size == 0
        assert package.events_bytes is not None
        assert package.events_sha256 is not None
        return (
            canonical_events.stat().st_size == package.events_bytes
            and _sha256(canonical_events) == package.events_sha256
        )

    def _validate_identity(self, package: PhonePackage) -> None:
        if not self._SAFE_ID.fullmatch(package.session_id):
            raise NativeImportContentError("unsafe phone session identity")
        if not re.fullmatch(r"[0-9a-f]{64}", package.manifest_digest):
            raise NativeImportContentError("invalid manifest digest")
        if package.events_path is None != (package.events_sha256 is None):
            raise NativeImportContentError(
                "events path and digest must appear together"
            )
        if package.events_path is None != (package.events_bytes is None):
            raise NativeImportContentError(
                "events path and byte count must appear together"
            )

    @staticmethod
    def _copy_and_verify(source: Path, target: Path, digest: str, size: int) -> None:
        if size <= 0 or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise NativeImportContentError("asset identity is invalid")
        with source.open("rb") as src, target.open("wb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        actual_size = target.stat().st_size
        actual_digest = _sha256(target)
        if actual_size != size or actual_digest != digest:
            raise NativeImportContentError("staged asset does not match its manifest")

    @staticmethod
    def _validate_jsonl(path: Path) -> list[dict[str, object]]:
        """Validate canonical source bytes without re-encoding them."""
        events: list[dict[str, object]] = []
        annotation_rows: dict[str, bytes] = {}
        with path.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                try:
                    value = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise NativeImportContentError(
                        f"events line {number} is not JSON"
                    ) from exc
                if not isinstance(value, dict):
                    raise NativeImportContentError(
                        f"events line {number} is not an object"
                    )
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
                    raise NativeImportContentError(
                        f"events line {number} is not canonical JSON"
                    )
                if kind in {"note", "context", "task"}:
                    metadata = value.get("metadata")
                    source = (
                        metadata.get("annotation_source_id")
                        if isinstance(metadata, dict)
                        else None
                    )
                    identity = source if isinstance(source, str) else value.get("id")
                    if (
                        not isinstance(identity, str)
                        or not identity.strip()
                        or len(identity.strip()) > 128
                    ):
                        raise NativeImportContentError(
                            f"events line {number} has invalid annotation source ID"
                        )
                    stable_id = identity.strip()
                    text = value.get("text")
                    if not isinstance(text, str) or not text.strip():
                        raise NativeImportContentError(
                            f"events line {number} has invalid annotation text"
                        )
                    tag = value.get("tag")
                    expected_tag = {
                        "note": "NOTE",
                        "context": "CONTEXT",
                        "task": "TASK",
                    }[kind]
                    if tag is not None and tag != expected_tag:
                        raise NativeImportContentError(
                            f"events line {number} has invalid annotation tag"
                        )
                    prior = annotation_rows.get(stable_id)
                    if prior is not None:
                        if prior != actual:
                            raise NativeImportContentError(
                                f"events line {number} conflicts with annotation "
                                f"{stable_id}"
                            )
                        continue
                    annotation_rows[stable_id] = actual
                events.append(value)
        return events

    @staticmethod
    def _write_legacy_projection(
        path: Path, events: Iterable[dict[str, object]], session_dir: str
    ) -> None:
        """Materialize a deterministic legacy view without touching source bytes."""
        projected: list[dict[str, object]] = []
        max_elapsed = 0
        word_count = 0

        def elapsed(event: dict[str, object]) -> int:
            metadata = event.get("metadata")
            values = metadata if isinstance(metadata, dict) else {}
            raw = values.get("range_start_ms", values.get("capture_offset_ms", 0))
            return int(raw) // 1000 if isinstance(raw, str) and raw.isdecimal() else 0

        def timestamp(event: dict[str, object]) -> str:
            value = event.get("timestamp")
            return value if isinstance(value, str) else "1970-01-01T00:00:00Z"

        def end_elapsed(event: dict[str, object], start: int) -> int:
            metadata = event.get("metadata")
            values = metadata if isinstance(metadata, dict) else {}
            raw = values.get("range_end_ms")
            return (
                max(start, int(raw) // 1000)
                if isinstance(raw, str) and raw.isdecimal()
                else start
            )

        for event in events:
            kind = _known_event_kind(event.get("kind", event.get("type")))
            at = elapsed(event)
            max_elapsed = max(max_elapsed, end_elapsed(event, at))
            when = timestamp(event)
            text = event.get("text")
            if kind == "lifecycle":
                lifecycle = event.get("lifecycle_event")
                if lifecycle == "recording_started":
                    projected.append(
                        {
                            "type": "session_start",
                            "schema_version": 1,
                            "timestamp": when,
                            "session_dir": session_dir,
                        }
                    )
                elif lifecycle == "recording_stopped":
                    projected.append({"type": "session_end", "timestamp": when})
                elif lifecycle == "transcript_coverage_gap":
                    metadata = event.get("metadata")
                    values = metadata if isinstance(metadata, dict) else {}
                    start = values.get("range_start_ms", "unknown")
                    end = values.get("range_end_ms", "unknown")
                    projected.append(
                        {
                            "type": "note",
                            "tag": "NOTE",
                            "elapsed": at,
                            "timestamp": when,
                            "text": (
                                "Transcript coverage unavailable from "
                                f"{start}ms to {end}ms."
                            ),
                        }
                    )
                continue
            if kind == "transcript_segment" and isinstance(text, str) and text.strip():
                text = text.strip()
                word_count += len(text.split())
                projected.append(
                    {
                        "type": "transcript",
                        "elapsed": at,
                        "timestamp": when,
                        "text": text,
                        "source": "mic",
                    }
                )
            elif (
                kind in {"note", "context", "task"}
                and isinstance(text, str)
                and text.strip()
            ):
                text = text.strip()
                metadata = event.get("metadata")
                values = metadata if isinstance(metadata, dict) else {}
                if kind == "context" and values.get("key") == "recording_name":
                    slug = re.sub(
                        r"-+",
                        "-",
                        re.sub(r"[^a-z0-9-]", "", text.lower().replace(" ", "-")),
                    ).strip("-")[:60]
                    if slug:
                        projected.append(
                            {
                                "type": "session_renamed",
                                "timestamp": when,
                                "name": text,
                                "slug": slug,
                                "session_dir": session_dir,
                            }
                        )
                    continue
                tag = {"note": "NOTE", "context": "CONTEXT", "task": "TASK"}[kind]
                annotation_id = values.get("annotation_source_id", event.get("id"))
                annotation = (
                    annotation_id.strip() if isinstance(annotation_id, str) else ""
                )
                row: dict[str, object] = {
                    "type": "note",
                    "tag": tag,
                    "elapsed": at,
                    "timestamp": when,
                    "text": text,
                }
                if annotation:
                    row["annotation_id"] = annotation[:128]
                projected.append(row)
            elif kind == "speaker_hint":
                name = event.get("speaker_name")
                if (
                    isinstance(name, str)
                    and name.strip()
                    and all(c not in name for c in "\n\r:")
                ):
                    projected.append(
                        {
                            "type": "note",
                            "tag": "NOTE",
                            "elapsed": at,
                            "timestamp": when,
                            "text": f"Phone speaker hint: {name.strip()}",
                        }
                    )
        projected.append(
            {
                "type": "session_metrics",
                "elapsed": max_elapsed,
                "timestamp": "1970-01-01T00:00:00Z",
                "word_count": word_count,
            }
        )
        with path.open("wb") as handle:
            for row in projected:
                handle.write(_canonical_event_json(row) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())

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
