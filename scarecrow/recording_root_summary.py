"""The owned root ``summary.md`` copy of a hidden recording's selected summary.

In a hidden-layout recording the root holds only capture audio, the
transcript and a copy of the selected summary as ``summary.md``. This module
is that copy's only writer: :func:`publish_root_summary` reconciles it with
the recording document's selected summary version.

Ownership record: the ``root_summary.json`` state file is a JSON object
``{"schema": 1, "hashes": ["<64 hex SHA-256>", ...]}`` listing the SHA-256 of
every byte string the publisher has written or is about to write. A root
``summary.md`` whose hash is not in that record -- a legacy original or an
owner-edited file -- is never replaced or removed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import stat
import uuid
from pathlib import Path

from .atomic_io import atomic_write_bytes, fsync_directory, full_fsync
from .session_layout import ROOT_SUMMARY, state_dir

logger = logging.getLogger(__name__)

_ROOT_SUMMARY_NAME = "summary.md"
_STAGED_SUFFIX = ".staged"
_STAGED_NAME = re.compile(r"\.summary\.md\.[0-9a-f]{32}\.staged")
_RECORD_SCHEMA = 1
_MAX_RECORDED_HASHES = 64
_MAX_RECORD_BYTES = 64 * 1024
_MAX_COPY_BYTES = 10 * 1024 * 1024  # matches the document's summary ceiling
_HEX = frozenset("0123456789abcdef")


def _read_bounded(path: Path, limit: int) -> bytes | None:
    """Return a regular file's bytes when it fits ``limit``, else ``None``."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        raw = os.read(fd, limit + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return raw if len(raw) <= limit else None


def _read_record(record_path: Path) -> list[str]:
    """Return the hashes in the ownership record; unreadable proves nothing."""
    raw = _read_bounded(Path(record_path), _MAX_RECORD_BYTES)
    if raw is None:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    hashes = value.get("hashes") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or value.get("schema") != _RECORD_SCHEMA
        or not isinstance(hashes, list)
        or len(hashes) > _MAX_RECORDED_HASHES
        or any(
            not isinstance(item, str)
            or len(item) != 64
            or any(c not in _HEX for c in item)
            for item in hashes
        )
    ):
        return []
    return list(dict.fromkeys(hashes))


def _write_record(recording: Path, hashes: list[str]) -> None:
    """Atomically and durably replace the ownership record."""
    payload = (
        json.dumps({"schema": _RECORD_SCHEMA, "hashes": hashes}, sort_keys=True) + "\n"
    ).encode("utf-8")
    atomic_write_bytes(ROOT_SUMMARY.at(recording), payload, mode=0o600)


def _remove_record(recording: Path) -> None:
    """Remove the ownership record once no copy is owned any more."""
    path = ROOT_SUMMARY.at(recording)
    if os.path.lexists(path):
        os.unlink(path)
        fsync_directory(path.parent)


def _digest(path: Path) -> str | None:
    """Return the SHA-256 of a regular bounded file, else ``None``."""
    raw = _read_bounded(path, _MAX_COPY_BYTES)
    return None if raw is None else hashlib.sha256(raw).hexdigest()


def is_owned_copy(summary_path: Path, record_path: Path) -> bool:
    """Say whether ``summary_path`` is a publisher-owned copy; never raises.

    For callers that cannot resolve the layout (for example a migration
    holding a recording mid-move) and so pass both paths explicitly.

    Args:
        summary_path: A root ``summary.md`` file.
        record_path: The ``root_summary.json`` ownership record.

    Returns:
        ``True`` only when both are readable and the file's SHA-256 is in the
        record; ``False`` on any read error or mismatch.
    """
    try:
        digest = _digest(Path(summary_path))
        return digest is not None and digest in _read_record(Path(record_path))
    except Exception:
        return False


def _selected_bytes(recording: Path) -> bytes | None:
    """Return the verified selected summary bytes, or ``None`` without one."""
    from .recording_document_store import RecordingDocumentStore
    from .recording_selected_summary import resolve_selected_summary

    store = RecordingDocumentStore(recording.parent)
    doc = store.load_document(recording.name, _resolve_summary=False)
    if not doc.summary_selection:
        return None
    resolve_selected_summary(recording, doc)
    return doc.summary_text.encode("utf-8")


def _stage(
    recording: Path, root: Path, data: bytes, new_digest: str, hashes: list[str]
) -> None:
    """Write the copy: record its hash before the rename, drop older after.

    The bytes are staged inside the state directory (same filesystem as the
    root) so the recording root never holds a transient file and a stale
    staging file is never mistaken for owner content. The staged file is
    removed on any failure before the rename.
    """
    state = ROOT_SUMMARY.at(recording).parent
    temporary = state / f".{_ROOT_SUMMARY_NAME}.{uuid.uuid4().hex}{_STAGED_SUFFIX}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            full_fsync(handle.fileno())
        _write_record(recording, list(dict.fromkeys([*hashes, new_digest])))
        os.replace(temporary, root)
    finally:
        if os.path.lexists(temporary):
            with contextlib.suppress(OSError):
                os.unlink(temporary)
    fsync_directory(recording)
    fsync_directory(state)
    _write_record(recording, [new_digest])


def _remove_owned_copy(recording: Path, root: Path, hashes: list[str]) -> bool:
    """Remove a copy the record owns, then the record; spare other files."""
    if os.path.lexists(root):
        if _digest(root) in hashes:
            os.unlink(root)
            fsync_directory(recording)
        else:
            logger.info(
                "%s keeps an unowned root summary; no copy removed", recording.name
            )
    _remove_record(recording)
    return True


def _sweep_stale_staging(recording: Path) -> None:
    """Remove staging files a crash left in the state directory.

    Only this module creates that exact name shape there; nothing at the
    recording root is ever swept.
    """
    state = ROOT_SUMMARY.at(recording).parent
    with contextlib.suppress(OSError):
        for name in os.listdir(state):
            if _STAGED_NAME.fullmatch(name):
                with contextlib.suppress(OSError):
                    os.unlink(state / name)


def _publish(recording: Path) -> bool:
    """Reconcile the owned copy for a settled hidden recording."""
    _sweep_stale_staging(recording)
    hashes = _read_record(ROOT_SUMMARY.at(recording))
    data = _selected_bytes(recording)
    root = recording / _ROOT_SUMMARY_NAME
    if data is None:
        return _remove_owned_copy(recording, root, hashes)
    new_digest = hashlib.sha256(data).hexdigest()
    if os.path.lexists(root):
        current = _digest(root)
        if current is None or current not in hashes:
            logger.info(
                "%s keeps an unowned root summary; selected summary not copied",
                recording.name,
            )
            return False
        if current == new_digest:
            if hashes != [new_digest]:
                _write_record(recording, [new_digest])
            return True
    _stage(recording, root, data, new_digest, hashes)
    return True


def reconcile_root_summary(recording: Path) -> bool:
    """Reconcile the owned root copy and let any failure propagate.

    For a caller that must tell "nothing to publish" from "could not
    publish" (the layout migration keeps its marker until this succeeds).

    Args:
        recording: The recording directory.

    Returns:
        ``True`` when the reconcile ran to completion; ``False`` for a flat
        recording or an unowned root file, both of which are left untouched.

    Raises:
        Exception: Whatever stopped the reconcile (I/O, a corrupt document).
    """
    recording = Path(recording)
    if state_dir(recording) == recording:
        return False
    return _publish(recording)


def publish_root_summary(recording: Path) -> bool:
    """Reconcile the owned root ``summary.md`` copy; never raises.

    Acts only for a hidden-layout recording: a flat recording keeps whatever
    root ``summary.md`` it has, owned by nobody. With a selected summary the
    copy is (re)written from the verified selected version; without one any
    owned copy is removed. A root file whose hash is not in the ownership
    record is left untouched. Safe to call any number of times.

    Args:
        recording: The recording directory.

    Returns:
        ``True`` when the reconcile ran to completion, ``False`` for a flat
        recording, an unowned root file, or any error.
    """
    try:
        return reconcile_root_summary(recording)
    except Exception as exc:
        logger.warning(
            "root summary publish failed for %s: %s",
            recording.name,
            type(exc).__name__,
        )
        return False


def legacy_root_summary(recording: Path) -> Path | None:
    """Return the root ``summary.md`` when it is a legacy original, else ``None``.

    An owned copy is publisher-managed content, not a legacy original, so
    readers of legacy originals must not depend on it. A flat recording has
    no ownership record, so the answer is exactly what the historical join
    found.

    Args:
        recording: The recording directory.

    Returns:
        The root ``summary.md`` path when it exists and is not an owned
        copy, else ``None``.

    Raises:
        LayoutInTransitionError: The recording's state directory is
            mid-migration.
    """
    recording = Path(recording)
    root = recording / _ROOT_SUMMARY_NAME
    if not (root.exists() or root.is_symlink()):
        return None
    directory = state_dir(recording)
    if directory == recording:
        return root
    return None if is_owned_copy(root, ROOT_SUMMARY.at(recording)) else root
