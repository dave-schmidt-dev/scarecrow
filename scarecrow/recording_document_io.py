"""Contained artifact I/O and bounded process-local import integrity proofs."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import threading
import uuid
from collections import OrderedDict
from pathlib import Path

from .recording_document import (
    MAX_DOCUMENT_BYTES,
    RECORDING_DOCUMENT_FILENAME,
    DocumentCapacityError,
    DocumentValidationError,
)


def _read_file_safe(path: Path, max_bytes: int = MAX_DOCUMENT_BYTES) -> bytes:
    """Read a regular file without following symlinks and bounded by max_bytes."""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            raise
        raise DocumentValidationError(f"invalid regular artifact: {path.name}") from exc
    finally:
        os.close(directory)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise DocumentValidationError(f"expected regular file: {path.name}")
        if st.st_size > max_bytes:
            raise DocumentCapacityError(
                f"file exceeds maximum allowed size ({st.st_size} > {max_bytes}): "
                f"{path.name}"
            )
        with os.fdopen(fd, "rb", closefd=False) as f:
            content = f.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise DocumentCapacityError(f"file grew beyond size limit: {path.name}")
        if _identity(os.fstat(fd)) != _identity(st):
            raise DocumentValidationError("artifact changed during read")
        return content
    finally:
        os.close(fd)


def _write_sidecar_atomic(
    session_dir: Path, payload: dict[str, object], publish=None
) -> None:
    """Persist exclusive owner-only bytes atomically through a no-follow dir fd."""
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise DocumentCapacityError("resulting document exceeds maximum byte budget")
    directory = os.open(session_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = f".{RECORDING_DOCUMENT_FILENAME}.{uuid.uuid4().hex}.tmp"
    try:
        try:
            existing = os.stat(
                RECORDING_DOCUMENT_FILENAME, dir_fd=directory, follow_symlinks=False
            )
            if not stat.S_ISREG(existing.st_mode):
                raise DocumentValidationError("sidecar must be a regular file")
        except FileNotFoundError:
            pass
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        with publish() if publish else contextlib.nullcontext():
            os.replace(
                temporary,
                RECORDING_DOCUMENT_FILENAME,
                src_dir_fd=directory,
                dst_dir_fd=directory,
            )
        os.fsync(directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)
        os.close(directory)


def _identity(info: os.stat_result) -> tuple[int, ...]:
    """Include change time to detect edits with restored modification times."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class ImportVerificationCache:
    """Bound successful proofs to freshly checked dependency identities."""

    def __init__(self, capacity: int = 64) -> None:
        self.capacity = capacity
        self.proofs: OrderedDict[str, tuple] = OrderedDict()
        self.lock = threading.Lock()


def _dependency(path: Path, limit: int) -> tuple[bytes, tuple]:
    before = path.stat(follow_symlinks=False)
    content = _read_file_safe(path, limit)
    after = path.stat(follow_symlinks=False)
    if _identity(before) != _identity(after):
        raise DocumentValidationError("import dependency changed during read")
    return content, (*_identity(after), hashlib.sha256(content).hexdigest())


def verify_import_provenance(
    root: Path, session: Path, cache: ImportVerificationCache | None = None
) -> None:
    """Verify current receipt/source/index and reuse only exact verified asset proofs.

    No proof is persisted. Every lookup reopens regular assets without following
    links, checks all dependency bytes and metadata, and fences reads with fstat.
    A changed dependency or failed verification invalidates the previous proof.
    """
    cache = cache if cache is not None else ImportVerificationCache()
    address = str(session)
    with cache.lock:
        descriptors: list[tuple[int, Path, tuple[int, ...]]] = []
        directory = None
        try:
            directory = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            receipt_bytes, receipt_identity = _dependency(
                session / "phone_import.json", 1024**2
            )
            index_bytes, index_identity = _dependency(
                root / ".native-import-index.json", MAX_DOCUMENT_BYTES
            )
            _, source_identity = _dependency(
                session / "transcript.jsonl", MAX_DOCUMENT_BYTES
            )
            receipt, index = json.loads(receipt_bytes), json.loads(index_bytes)
            if (
                not isinstance(receipt, dict)
                or receipt.get("v") != 1
                or receipt.get("status") != "imported"
                or not isinstance(receipt.get("session_id"), str)
            ):
                raise DocumentValidationError("invalid import receipt")
            prior = (
                index.get(receipt.get("session_id"))
                if isinstance(index, dict)
                else None
            )
            if not isinstance(prior, dict) or prior.get("directory") != session.name:
                raise DocumentValidationError("import identity index mismatch")
            if (
                not receipt.get("manifest_digest")
                or prior.get("manifest_digest") != receipt["manifest_digest"]
            ):
                raise DocumentValidationError("import manifest identity mismatch")
            assets = []
            for filename, prefix in (
                ("audio.wav", "audio"),
                ("iphone_events.jsonl", "events"),
            ):
                size, digest = (
                    receipt.get(f"{prefix}_byte_count"),
                    receipt.get(f"{prefix}_sha256"),
                )
                if prefix == "events" and size is None and digest is None:
                    size, digest = 0, hashlib.sha256(b"").hexdigest()
                else:
                    if type(size) is not int or not 0 <= size <= 2 * 1024**3:
                        raise DocumentValidationError("invalid import asset size")
                    if not isinstance(digest, str) or len(digest) != 64:
                        raise DocumentValidationError("invalid import asset hash")
                    if (
                        prior.get(f"{prefix}_bytes") != size
                        or prior.get(f"{prefix}_sha256") != digest
                    ):
                        raise DocumentValidationError("import index asset mismatch")
                path = session / filename
                fd = os.open(
                    filename,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
                info = os.fstat(fd)
                identity = _identity(info)
                descriptors.append((fd, path, identity))
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    raise DocumentValidationError("import asset changed")
                assets.append((filename, size, digest, identity))
            proof = (receipt_identity, index_identity, source_identity, tuple(assets))
            hit = cache.proofs.get(address) == proof
            cache.proofs.pop(address, None)
            if not hit:
                for (fd, _, _), (_, size, expected, _) in zip(
                    descriptors, assets, strict=True
                ):
                    digest, consumed = hashlib.sha256(), 0
                    while chunk := os.read(fd, min(1024**2, size - consumed + 1)):
                        consumed += len(chunk)
                        if consumed > size:
                            raise DocumentValidationError("import asset grew")
                        digest.update(chunk)
                    if consumed != size or digest.hexdigest() != expected:
                        raise DocumentValidationError("import asset digest mismatch")
            for fd, path, identity in descriptors:
                if (
                    _identity(os.fstat(fd)) != identity
                    or _identity(path.stat(follow_symlinks=False)) != identity
                ):
                    raise DocumentValidationError(
                        "import asset changed during verification"
                    )
            for path, identity, limit in (
                (session / "phone_import.json", receipt_identity, 1024**2),
                (
                    root / ".native-import-index.json",
                    index_identity,
                    MAX_DOCUMENT_BYTES,
                ),
                (session / "transcript.jsonl", source_identity, MAX_DOCUMENT_BYTES),
            ):
                if _dependency(path, limit)[1] != identity:
                    raise DocumentValidationError("import proof dependency changed")
            cache.proofs[address] = proof
            while len(cache.proofs) > cache.capacity:
                cache.proofs.popitem(last=False)
        except Exception:
            cache.proofs.pop(address, None)
            raise
        finally:
            for fd, _, _ in descriptors:
                os.close(fd)
            if directory is not None:
                os.close(directory)
