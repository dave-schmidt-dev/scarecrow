"""Retained phone-import proofs for recoverable Trash admission and release.

This module verifies and retains the exact committed phone-import receipt so a
durable Trash intent can prove the original recording was not altered between
admission and release. It never mints a replacement receipt.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

from scarecrow.session.active_marker import (
    PHASE_AWAITING_DECISION,
    PHASE_COMPRESS,
    PHASE_DIARIZE,
    PHASE_REVIEW,
    PHASE_SUMMARIZE,
    session_is_live,
)


class TrashTombstoneError(RuntimeError):
    """A Trash tombstone could not be verified without risking data loss."""


# Retain receipt bytes without reminting import time, counts, or identity.
_RECEIPT_LIMIT = 16 * 1024
_ACTIVE_MARKER_LIMIT = 64 * 1024
_PHONE_IMPORT_PHASES = frozenset(
    {PHASE_COMPRESS, PHASE_DIARIZE, PHASE_REVIEW, PHASE_SUMMARIZE}
)


def _validate_inactive_phone_marker(directory):
    """Permit only a stale, ordinary phone-processing marker for Trash."""
    marker_path = directory / ".active"
    if not marker_path.exists() and not marker_path.is_symlink():
        return
    if marker_path.is_symlink():
        raise TrashTombstoneError("phone processing marker is unsafe")
    try:
        marker = json.loads(_phone_regular(marker_path, limit=_ACTIVE_MARKER_LIMIT))
    except (OSError, ValueError) as exc:
        raise TrashTombstoneError("phone processing marker is unreadable") from exc
    if (
        not isinstance(marker, dict)
        or marker.get("owner") != "local-capture"
        or marker.get("origin") != "phone-import"
        or not isinstance(marker.get("phase"), str)
        or not marker["phase"]
        or marker["phase"] not in _PHONE_IMPORT_PHASES
        or marker["phase"] == PHASE_AWAITING_DECISION
        or type(marker.get("pid")) is not int
        or marker["pid"] <= 0
        or marker["pid"] > 2**31 - 1
        or isinstance(marker.get("create_time"), bool)
        or not isinstance(marker.get("create_time"), (int, float))
        or marker["create_time"] >= 1_000_000_000_000
        or not math.isfinite(marker["create_time"])
        or marker["create_time"] <= 0
        or ("import_held" in marker and type(marker["import_held"]) is not bool)
    ):
        raise TrashTombstoneError("phone processing marker is protected")
    if session_is_live(directory):
        raise TrashTombstoneError("live phone processing owner protects this recording")


def _phone_address(root, address):
    import re

    if not isinstance(address, str) or not re.fullmatch(
        r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,199}", address
    ):
        raise TrashTombstoneError("invalid phone recording address")
    directory = Path(root) / address
    import stat

    try:
        info = directory.lstat()
    except OSError as exc:
        raise TrashTombstoneError("phone recording directory is unavailable") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise TrashTombstoneError("phone recording directory is unsafe")
    return directory


def _phone_regular(path, *, limit=None, expected_size=None, expected_digest=None):
    """Read bounded proof bytes or verify exact assets without following links."""
    import hashlib
    import stat

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size < 0:
            raise TrashTombstoneError("phone proof is not a regular file")
        if expected_size is not None and (
            type(expected_size) is not int
            or expected_size < 0
            or before.st_size != expected_size
        ):
            raise TrashTombstoneError("phone proof byte count mismatch")
        bound = limit if limit is not None else before.st_size
        if before.st_size > bound:
            raise TrashTombstoneError("phone proof exceeds bound")
        digest = hashlib.sha256()
        chunks = []
        count = 0
        while True:
            data = os.read(fd, min(256 * 1024, bound - count + 1))
            if not data:
                break
            count += len(data)
            if count > bound:
                raise TrashTombstoneError("phone proof grew during validation")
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
            raise TrashTombstoneError("phone proof changed during validation")
        if expected_digest is not None and digest.hexdigest() != expected_digest:
            raise TrashTombstoneError("phone proof digest mismatch")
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
        raise TrashTombstoneError("phone receipt is not a committed import")
    if not isinstance(value.get("session_id"), str) or not re.fullmatch(
        r"[A-Za-z0-9._-]{1,200}", value["session_id"]
    ):
        raise TrashTombstoneError("phone receipt session is invalid")
    for field in ("manifest_digest", "audio_sha256"):
        if not isinstance(value.get(field), str) or not re.fullmatch(
            r"[0-9a-f]{64}", value[field]
        ):
            raise TrashTombstoneError("phone receipt digest is invalid")
    if type(value.get("audio_byte_count")) is not int or value["audio_byte_count"] <= 0:
        raise TrashTombstoneError("phone receipt audio count is invalid")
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
        raise TrashTombstoneError("phone receipt event identity is invalid")
    return value


def _phone_index(root, address, receipt):
    index = json.loads(
        _phone_regular(Path(root) / ".native-import-index.json", limit=4 * 1024 * 1024)
    )
    entry = index.get(receipt["session_id"]) if isinstance(index, dict) else None
    if not isinstance(entry, dict) or entry.get("directory") != address:
        raise TrashTombstoneError(
            "phone receipt is not in its committed identity index"
        )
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
            raise TrashTombstoneError("phone index identity differs from receipt")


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


def prepare_trash_tombstone(
    root,
    address,
    intent_id,
    source_digest,
    *,
    allow_stale_phone_processing=False,
):
    """Retain the exact original receipt under the caller's exclusive root/store lease.

    Args:
        root: Recording root that owns the phone import directory and index.
        address: Directory name of the committed phone recording.
        intent_id: Durable Trash intent identity.
        source_digest: Verified digest of the original recording source.

    Returns:
        A tombstone dictionary retaining the receipt bytes, their digest, and
        the caller's intent context.

    Raises:
        TrashTombstoneError: If the directory is unsafe, an active import
            protects it, or the receipt, index, or assets cannot be verified.

        The stale phone-processing marker exception is available only to the
        confirmed Trash path. Rename handoff and legacy callers keep the
        original reject-any-marker behavior.
    """
    import base64
    import hashlib

    if type(allow_stale_phone_processing) is not bool:
        raise TrashTombstoneError("invalid stale phone marker policy")
    directory = _phone_address(root, address)
    marker_path = directory / ".active"
    if allow_stale_phone_processing:
        _validate_inactive_phone_marker(directory)
    elif marker_path.exists() or marker_path.is_symlink():
        raise TrashTombstoneError("active or pending import protects this recording")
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
    """Decode a bounded retained proof without synthesizing a replacement receipt.

    Args:
        address: Directory name the receipt was retained for.
        intent_id: Durable Trash intent identity.
        source_digest: Verified digest of the original recording source.
        retained: Retained proof previously returned by
            :func:`prepare_trash_tombstone`.

    Returns:
        The exact original ``phone_import.json`` bytes.

    Raises:
        TrashTombstoneError: If the retained proof is malformed, oversized,
            or bound to a different context.
    """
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
        raise TrashTombstoneError("retained phone receipt context changed")
    encoded = retained.get("receipt_data")
    if not isinstance(encoded, str) or len(encoded) > (_RECEIPT_LIMIT + 2) // 3 * 4:
        raise TrashTombstoneError("retained phone receipt exceeds bound")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise TrashTombstoneError("retained phone receipt encoding is invalid") from exc
    if len(raw) > _RECEIPT_LIMIT or hashlib.sha256(raw).hexdigest() != retained.get(
        "receipt_sha256"
    ):
        raise TrashTombstoneError("retained phone receipt changed")
    _phone_receipt(raw)
    return raw


def restore_trash_tombstone(root, address, intent_id, source_digest, retained_receipt):
    """Verify the original assets and receipt before releasing visibility.

    Args:
        root: Recording root that owns the phone import directory and index.
        address: Directory name of the phone recording being restored.
        intent_id: Durable Trash intent identity.
        source_digest: Verified digest of the original recording source.
        retained_receipt: Retained proof from :func:`prepare_trash_tombstone`.

    Raises:
        TrashTombstoneError: If the retained context changed, the current
            receipt differs from the original, or the index or assets no
            longer match.
    """
    raw = retained_trash_receipt(address, intent_id, source_digest, retained_receipt)
    directory = _phone_address(root, address)
    if _phone_regular(directory / "phone_import.json", limit=_RECEIPT_LIMIT) != raw:
        raise TrashTombstoneError("restored phone receipt differs from original")
    receipt = _phone_receipt(raw)
    _phone_index(root, address, receipt)
    _phone_assets(directory, receipt)
