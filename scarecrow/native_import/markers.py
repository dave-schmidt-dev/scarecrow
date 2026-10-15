"""
The .active marker lifecycle for NativeImportStore: processing completion, decision
resolution, and archive.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from scarecrow.session import PHASE_AWAITING_DECISION

from .models import NativeImportContentError, NativeImportError, _atomic_json


class _MarkerMixin:
    """
    The .active marker lifecycle for NativeImportStore: processing completion, decision
    resolution, and archive.
    """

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


# Retain receipt bytes without reminting import time, counts, or identity.
_RECEIPT_LIMIT = 16 * 1024
_RELEASED_TRASH_STATES = frozenset({"current", "cancelled", "failed", "restored"})


def _phone_address(root, address):
    import re

    if not isinstance(address, str) or not re.fullmatch(
        r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,199}", address
    ):
        raise NativeImportError("invalid phone recording address")
    directory = Path(root) / address
    import stat

    try:
        info = directory.lstat()
    except OSError as exc:
        raise NativeImportError("phone recording directory is unavailable") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise NativeImportError("phone recording directory is unsafe")
    return directory


def _phone_regular(path, *, limit=None, expected_size=None, expected_digest=None):
    """Read bounded proof bytes or verify exact assets without following links."""
    import hashlib
    import stat

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size < 0:
            raise NativeImportError("phone proof is not a regular file")
        if expected_size is not None and (
            type(expected_size) is not int
            or expected_size < 0
            or before.st_size != expected_size
        ):
            raise NativeImportError("phone proof byte count mismatch")
        bound = limit if limit is not None else before.st_size
        if before.st_size > bound:
            raise NativeImportError("phone proof exceeds bound")
        digest = hashlib.sha256()
        chunks = []
        count = 0
        while True:
            data = os.read(fd, min(256 * 1024, bound - count + 1))
            if not data:
                break
            count += len(data)
            if count > bound:
                raise NativeImportError("phone proof grew during validation")
            digest.update(data)
            if limit is not None:
                chunks.append(data)
        after = os.fstat(fd)
        current = Path(path).lstat()
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if any(getattr(before, key) != getattr(after, key) for key in fields) or (
            current.st_dev,
            current.st_ino,
        ) != (before.st_dev, before.st_ino):
            raise NativeImportError("phone proof changed during validation")
        if expected_digest is not None and digest.hexdigest() != expected_digest:
            raise NativeImportError("phone proof digest mismatch")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _phone_receipt(raw):
    import re

    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or type(value.get("v")) is not int
        or value["v"] != 1
        or value.get("status") != "imported"
    ):
        raise NativeImportError("phone receipt is not a committed import")
    if not isinstance(value.get("session_id"), str) or not re.fullmatch(
        r"[A-Za-z0-9._-]{1,200}", value["session_id"]
    ):
        raise NativeImportError("phone receipt session is invalid")
    for field in ("manifest_digest", "audio_sha256"):
        if not isinstance(value.get(field), str) or not re.fullmatch(
            r"[0-9a-f]{64}", value[field]
        ):
            raise NativeImportError("phone receipt digest is invalid")
    if type(value.get("audio_byte_count")) is not int or value["audio_byte_count"] <= 0:
        raise NativeImportError("phone receipt audio count is invalid")
    digest, count = value.get("events_sha256"), value.get("events_byte_count")
    if (digest is None) != (count is None) or (
        digest is not None
        and (
            not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or type(count) is not int
            or count < 0
        )
    ):
        raise NativeImportError("phone receipt event identity is invalid")
    return value


def _phone_index(root, address, receipt):
    index = json.loads(
        _phone_regular(Path(root) / ".native-import-index.json", limit=4 * 1024 * 1024)
    )
    entry = index.get(receipt["session_id"]) if isinstance(index, dict) else None
    if not isinstance(entry, dict) or entry.get("directory") != address:
        raise NativeImportError("phone receipt is not in its committed identity index")
    for key, legacy, expected in (
        ("audio_sha256", "audioSHA256", receipt["audio_sha256"]),
        ("audio_bytes", "audioBytes", receipt["audio_byte_count"]),
        ("manifest_digest", "manifestDigest", receipt["manifest_digest"]),
        ("events_sha256", "eventsSHA256", receipt.get("events_sha256")),
        ("events_bytes", "eventsBytes", receipt.get("events_byte_count")),
    ):
        value = entry.get(key, entry.get(legacy))
        if value != expected or (
            expected is not None and type(value) is not type(expected)
        ):
            raise NativeImportError("phone index identity differs from receipt")


def _phone_assets(directory, receipt):
    import hashlib

    _phone_regular(
        directory / "audio.wav",
        expected_size=receipt["audio_byte_count"],
        expected_digest=receipt["audio_sha256"],
    )
    _phone_regular(
        directory / "iphone_events.jsonl",
        expected_size=receipt.get("events_byte_count") or 0,
        expected_digest=receipt.get("events_sha256") or hashlib.sha256(b"").hexdigest(),
    )


def prepare_trash_tombstone(root, address, intent_id, source_digest):
    """Retain exact original receipt under the caller's exclusive root/store lease."""
    import base64
    import hashlib

    directory = _phone_address(root, address)
    if (directory / ".active").exists() or (directory / ".active").is_symlink():
        raise NativeImportError("active or pending import protects this recording")
    raw = _phone_regular(directory / "phone_import.json", limit=_RECEIPT_LIMIT)
    receipt = _phone_receipt(raw)
    _phone_index(root, address, receipt)
    _phone_assets(directory, receipt)
    return {
        "schema": 1,
        "address": address,
        "intent_id": intent_id,
        "source_digest": source_digest,
        "receipt_data": base64.b64encode(raw).decode("ascii"),
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
    }


def retained_trash_receipt(address, intent_id, source_digest, retained):
    """Decode a bounded retained proof without synthesizing a replacement receipt."""
    import base64
    import hashlib

    if (
        not isinstance(retained, dict)
        or type(retained.get("schema")) is not int
        or retained["schema"] != 1
        or (
            retained.get("address"),
            retained.get("intent_id"),
            retained.get("source_digest"),
        )
        != (address, intent_id, source_digest)
    ):
        raise NativeImportError("retained phone receipt context changed")
    encoded = retained.get("receipt_data")
    if not isinstance(encoded, str) or len(encoded) > (_RECEIPT_LIMIT + 2) // 3 * 4:
        raise NativeImportError("retained phone receipt exceeds bound")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise NativeImportError("retained phone receipt encoding is invalid") from exc
    if len(raw) > _RECEIPT_LIMIT or hashlib.sha256(raw).hexdigest() != retained.get(
        "receipt_sha256"
    ):
        raise NativeImportError("retained phone receipt changed")
    _phone_receipt(raw)
    return raw


def restore_trash_tombstone(root, address, intent_id, source_digest, retained_receipt):
    """Verify original assets and receipt before releasing visibility."""
    raw = retained_trash_receipt(address, intent_id, source_digest, retained_receipt)
    directory = _phone_address(root, address)
    if _phone_regular(directory / "phone_import.json", limit=_RECEIPT_LIMIT) != raw:
        raise NativeImportError("restored phone receipt differs from original")
    receipt = _phone_receipt(raw)
    _phone_index(root, address, receipt)
    _phone_assets(directory, receipt)


def tombstoned_import_receipt(root, address, package):
    """Receipt-only replay never obtains a current permit or restores visibility."""
    from scarecrow.session.rename_handoff import RecordingFence

    record = RecordingFence(root).read(address)
    if record is None or record.get("state") in _RELEASED_TRASH_STATES:
        return None
    raw = retained_trash_receipt(
        address,
        record.get("intent_id"),
        record.get("source_digest"),
        record.get("phone_receipt"),
    )
    receipt = _phone_receipt(raw)
    expected = (
        package.session_id,
        package.manifest_digest,
        package.audio_sha256,
        package.audio_bytes,
        package.events_sha256,
        package.events_bytes,
    )
    actual = tuple(
        receipt.get(key)
        for key in (
            "session_id",
            "manifest_digest",
            "audio_sha256",
            "audio_byte_count",
            "events_sha256",
            "events_byte_count",
        )
    )
    if actual != expected:
        raise NativeImportContentError(
            "received package conflicts with retained phone receipt"
        )
    _phone_regular(
        package.audio_path,
        expected_size=package.audio_bytes,
        expected_digest=package.audio_sha256,
    )
    if package.events_path is not None:
        _phone_regular(
            package.events_path,
            expected_size=package.events_bytes,
            expected_digest=package.events_sha256,
        )
    return raw
