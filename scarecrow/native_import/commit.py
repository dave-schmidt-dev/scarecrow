"""
Concurrency-safe identity-index lookup, receipt comparison, and quarantine for
NativeImportStore, plus the process/thread lock the root commit path serializes on.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path

from .models import (
    CANONICAL_EVENTS_NAME,
    ImportResult,
    NativeImportError,
    PhonePackage,
    TerminalDisposition,
    _atomic_json,
    _sha256,
)

_IMPORT_THREAD_LOCK = threading.Lock()


class _CommitMixin:
    """
    Concurrency-safe identity-index lookup, receipt comparison, and quarantine for
    NativeImportStore, plus the process/thread lock the root commit path serializes on.
    """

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
