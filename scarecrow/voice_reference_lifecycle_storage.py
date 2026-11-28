"""Crash-safe private storage and ordered locks for reference lifecycle work."""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import stat
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes, fsync_directory

STATE_FILENAME = "voice_reference_lifecycle.json"
JOURNAL_FILENAME = "voice_reference_lifecycle.transaction.json"
LOCK_FILENAME = "voice_reference_lifecycle.lock"
MAX_STATE_BYTES = 16 * 1024 * 1024
MAX_JOURNAL_BYTES = 64 * 1024 * 1024
_TARGET_LIMITS = {
    "known_speakers.json": 16 * 1024 * 1024,
    "voice_references.json": 16 * 1024 * 1024,
    "speaker_identities.json": 4 * 1024 * 1024,
    STATE_FILENAME: MAX_STATE_BYTES,
}
_TARGET_ORDER = tuple(_TARGET_LIMITS)
_thread_state = threading.local()
_lock_map_guard = threading.Lock()
_root_locks: dict[Path, threading.RLock] = {}


class LifecycleStorageError(RuntimeError):
    """A journal or lifecycle sidecar is unsafe or cannot be recovered."""


def _root_lock(root: Path) -> threading.RLock:
    with _lock_map_guard:
        return _root_locks.setdefault(root, threading.RLock())


def _depths() -> dict[Path, int]:
    depths = getattr(_thread_state, "depths", None)
    if depths is None:
        depths = {}
        _thread_state.depths = depths
    return depths


def _open_lock(path: Path) -> int:
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise LifecycleStorageError("lifecycle lock is not a regular file")
    os.fchmod(fd, 0o600)
    return fd


@contextlib.contextmanager
def canonical_source_locks(root: Path | str) -> Iterator[None]:
    """Acquire existing canonical source locks in their established order."""
    from scarecrow.speaker_library.primitives import _library_lock

    root = Path(root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        stack.enter_context(_library_lock(root / "known_speakers.json"))
        for name in ("voice_references.json.lock", "speaker_identities.json.lock"):
            fd = _open_lock(root / name)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except BaseException:
                os.close(fd)
                raise

            @contextlib.contextmanager
            def held(lock_fd: int = fd) -> Iterator[None]:
                try:
                    yield
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)

            stack.enter_context(held())
        yield


@contextlib.contextmanager
def store_guard(root: Path | str, *, create: bool = False) -> Iterator[Path]:
    """Recover under the global gate, then hold locks through the store access.

    All canonical readers and writers use this gate. Lifecycle transactions
    additionally take the canonical source locks in known speakers, voice
    references, identity metadata order. Re-entry on the same thread skips
    opening duplicate flock descriptors, avoiding self-deadlock.
    """
    path = Path(root).expanduser().resolve()
    if not path.exists() and not create:
        yield path
        return
    path.mkdir(parents=True, exist_ok=True)
    process_lock = _root_lock(path)
    with process_lock:
        depths = _depths()
        if depths.get(path, 0):
            depths[path] += 1
            try:
                yield path
            finally:
                depths[path] -= 1
            return

        fd = _open_lock(path / LOCK_FILENAME)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            _recover_locked(path)
            depths[path] = 1
            try:
                yield path
            finally:
                depths.pop(path, None)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def read_bounded(path: Path, limit: int) -> bytes | None:
    """Read one regular file within its assigned bound; absent means no data."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise LifecycleStorageError("managed voice data has an unsupported file")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise LifecycleStorageError("managed voice data could not be read") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LifecycleStorageError("managed voice data is not a regular file")
        chunks = bytearray()
        while len(chunks) <= limit:
            part = os.read(fd, min(65536, limit + 1 - len(chunks)))
            if not part:
                break
            chunks.extend(part)
        if len(chunks) > limit:
            raise LifecycleStorageError("managed voice data exceeds its size bound")
        return bytes(chunks)
    finally:
        os.close(fd)


def _sha(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _valid_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise LifecycleStorageError("lifecycle journal has duplicate keys")
        result[key] = value
    return result


def _recover_locked(root: Path) -> bool:
    """Replay a targeted redo journal; conflicting newer bytes fail closed."""
    journal_path = root / JOURNAL_FILENAME
    raw = read_bounded(journal_path, MAX_JOURNAL_BYTES)
    if raw is None:
        return False
    try:
        journal = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        if not isinstance(journal, dict) or set(journal) != {"version", "changes"}:
            raise LifecycleStorageError("lifecycle journal shape is unsupported")
        if journal["version"] != 1 or not isinstance(journal["changes"], list):
            raise LifecycleStorageError("lifecycle journal version is unsupported")
        if len(journal["changes"]) > len(_TARGET_ORDER):
            raise LifecycleStorageError("lifecycle journal has too many targets")
        seen: set[str] = set()
        changes = []
        for item in journal["changes"]:
            if not isinstance(item, dict) or set(item) != {
                "name",
                "before_sha256",
                "after_sha256",
                "after_base64",
            }:
                raise LifecycleStorageError("lifecycle journal entry is unsupported")
            name = item["name"]
            if name not in _TARGET_LIMITS or name in seen:
                raise LifecycleStorageError("lifecycle journal target is unsupported")
            seen.add(name)
            before_sha, after_sha = item["before_sha256"], item["after_sha256"]
            if before_sha is not None and not _valid_sha256(before_sha):
                raise LifecycleStorageError("lifecycle journal fingerprint is invalid")
            if not _valid_sha256(after_sha):
                raise LifecycleStorageError("lifecycle journal fingerprint is invalid")
            encoded = item["after_base64"]
            if not isinstance(encoded, str):
                raise LifecycleStorageError("lifecycle journal payload is invalid")
            after = base64.b64decode(encoded, validate=True)
            if len(after) > _TARGET_LIMITS[name] or _sha(after) != after_sha:
                raise LifecycleStorageError("lifecycle journal payload failed checks")
            changes.append((name, before_sha, after_sha, after))
    except LifecycleStorageError:
        raise
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, RecursionError) as exc:
        raise LifecycleStorageError("lifecycle journal is unreadable") from exc

    if not changes or [row[0] for row in changes] != sorted(
        (row[0] for row in changes), key=_TARGET_ORDER.index
    ):
        raise LifecycleStorageError("lifecycle journal target order is invalid")
    pending = []
    for name, before_sha, after_sha, after in changes:
        path = root / name
        current = read_bounded(path, _TARGET_LIMITS[name])
        current_sha = _sha(current)
        if current_sha == after_sha:
            continue
        if current_sha != before_sha:
            raise LifecycleStorageError("lifecycle recovery conflicts with newer data")
        pending.append((path, after))

    # Validate every target before the first replace. A conflict in a late
    # entry must not leave earlier canonical files partially replayed.
    for path, after in pending:
        atomic_write_bytes(path, after, mode=0o600)
    journal_path.unlink()
    fsync_directory(root)
    return True


def apply_targeted_transaction(
    root: Path | str, changes: Mapping[str, bytes | None]
) -> None:
    """Durably redo a bounded set of canonical file replacements.

    Caller must hold :func:`store_guard`. ``None`` means remove the target.
    This journal contains only after-images; bounded per-person undo records
    in the private lifecycle state store before-images for their owner.
    """
    directory = Path(root).expanduser().resolve()
    if not getattr(_thread_state, "depths", {}).get(directory, 0):
        raise LifecycleStorageError("lifecycle transaction requires store guard")
    if not changes:
        return
    if len(changes) > len(_TARGET_ORDER) or set(changes) - set(_TARGET_LIMITS):
        raise LifecycleStorageError("lifecycle transaction target is unsupported")
    entries = []
    total_after = 0
    for name in sorted(changes, key=_TARGET_ORDER.index):
        after = changes[name]
        if after is None:
            raise LifecycleStorageError("canonical files cannot be removed by journal")
        limit = _TARGET_LIMITS[name]
        if not isinstance(after, bytes) or len(after) > limit:
            raise LifecycleStorageError("lifecycle target exceeds its size bound")
        current = read_bounded(directory / name, limit)
        total_after += len(after)
        entries.append(
            {
                "name": name,
                "before_sha256": _sha(current),
                "after_sha256": _sha(after),
                "after_base64": base64.b64encode(after).decode("ascii"),
            }
        )
    journal = json.dumps(
        {"version": 1, "changes": entries}, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    if len(journal) > MAX_JOURNAL_BYTES or total_after > MAX_JOURNAL_BYTES // 2:
        raise LifecycleStorageError("lifecycle transaction exceeds its recovery bound")
    atomic_write_bytes(directory / JOURNAL_FILENAME, journal, mode=0o600)
    _recover_locked(directory)


def read_state(root: Path | str) -> dict:
    """Load the strict private locator, deletion and undo state."""
    directory = Path(root).expanduser().resolve()
    raw = read_bounded(directory / STATE_FILENAME, MAX_STATE_BYTES)
    if raw is None:
        return {
            "version": 1,
            "revision": 0,
            "references": {},
            "deleted_people": {},
            "undo": {},
        }
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise LifecycleStorageError("private lifecycle state is unreadable") from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "revision", "references", "deleted_people", "undo"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or type(value["revision"]) is not int
        or value["revision"] < 0
        or not isinstance(value["references"], dict)
        or not isinstance(value["deleted_people"], dict)
        or (value["undo"] is not None and not isinstance(value["undo"], dict))
    ):
        raise LifecycleStorageError("private lifecycle state has an unsupported shape")
    # Upgrade the earlier single-record representation in memory. The next
    # managed mutation persists the bounded per-person records form.
    if value["undo"] is None:
        value["undo"] = {}
    elif "person_id" in value["undo"]:
        legacy = value["undo"]
        person_id = legacy.get("person_id")
        if not isinstance(person_id, str) or not person_id:
            raise LifecycleStorageError("private undo record has no person identity")
        value["undo"] = {person_id: legacy}
    return value


def serialize_state(state: dict) -> bytes:
    """Validate and serialize private state with owner-only file permissions."""
    raw = json.dumps(
        state, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    if len(raw) > MAX_STATE_BYTES:
        raise LifecycleStorageError("private lifecycle state exceeds its size bound")
    return raw
