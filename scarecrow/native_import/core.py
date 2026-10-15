"""
NativeImportStore: lifecycle plus the most-called import path
(import_package/_import_package_locked), composed from its mixins.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from .commit import _CommitMixin
from .markers import _MarkerMixin, tombstoned_import_receipt
from .models import (
    CANONICAL_EVENTS_NAME,
    LEGACY_TRANSCRIPT_NAME,
    ImportResult,
    NativeImportContentError,
    PhonePackage,
    TerminalDisposition,
    _atomic_json,
    _fsync_directory,
)
from .projection import _ProjectionMixin
from .validation import _ValidationMixin


class NativeImportStore(_ValidationMixin, _CommitMixin, _ProjectionMixin, _MarkerMixin):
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
        from scarecrow.session.rename_handoff import RecordingFence

        # Determine the canonical address before taking the root permit: the
        # shared order is root permit, import lock, then store publication.
        for _ in range(3):
            address = self._package_address(package, self._read_index())
            try:
                receipt = tombstoned_import_receipt(
                    self.recordings_dir, address, package
                )
            except NativeImportContentError as exc:
                return self._quarantine(package, str(exc))
            if receipt is not None:
                return ImportResult(
                    TerminalDisposition.DUPLICATE, None, receipt_data=receipt
                )
            with (
                RecordingFence(self.recordings_dir).acquire(address) as permit,
                self._root_lock(),
            ):
                if self._package_address(package, self._read_index()) != address:
                    continue
                permit.check_current()
                return self._import_package_locked(package, permit)
        raise NativeImportContentError("phone import address changed during admission")

    @staticmethod
    def _package_address(package, index):
        prior = index.get(package.session_id)
        if isinstance(prior, dict):
            return str(prior.get("directory", ""))
        return package.created_at.astimezone().strftime("%Y-%m-%d_%H-%M-%S_phone")

    def _import_package_locked(self, package: PhonePackage, permit) -> ImportResult:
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
                        permit.check_current()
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
                permit.check_current()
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
            permit.check_current()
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
