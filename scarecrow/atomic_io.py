"""Durable atomic file writes shared by every sidecar, journal and settings store.

A write is staged in a temporary file in the target's own directory, flushed to
stable storage, renamed over the target with ``os.replace`` and committed by
syncing the directory. Readers see either the old bytes or the new bytes, never
a torn file, and the new bytes survive power loss once the call returns.

On macOS ``fsync`` only hands data to the drive, which may still hold it in a
volatile cache; ``F_FULLFSYNC`` asks the drive to flush that cache too.
:func:`full_fsync` issues both, so the portable ``fsync`` error surface is kept
and macOS gains the cache flush. Filesystems that reject ``F_FULLFSYNC`` (some
network and FUSE mounts) keep the plain ``fsync`` guarantee.

Temporary names are hidden and end in ``.tmp`` (``.<name>.<hex>.tmp``) so the
directory scanners that skip in-progress files keep ignoring them.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import stat
import sys
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX hosts
    fcntl = None  # type: ignore[assignment]

StrPath = str | os.PathLike[str]


def full_fsync(fd: int) -> None:
    """Flush ``fd`` to stable storage, including the macOS drive cache."""
    os.fsync(fd)
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is None:
        return
    with contextlib.suppress(OSError):
        fcntl.fcntl(fd, full)


def fsync_directory(path: StrPath | None = None, *, dir_fd: int | None = None) -> None:
    """Commit directory entries (create, rename, unlink) in ``path`` or ``dir_fd``."""
    if dir_fd is not None:
        full_fsync(dir_fd)
        return
    if path is None:
        raise TypeError("fsync_directory needs a path or dir_fd")
    # No O_NOFOLLOW: syncing writes nothing, and a symlinked parent resolves to
    # the same directory the entry was created in. Refusing it would only break
    # symlinked recording roots (ATOMIC-IO-JOURNALS decision).
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        full_fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(
    path: StrPath,
    data: bytes,
    *,
    mode: int | None = None,
    dir_fd: int | None = None,
    publish: Callable[[], AbstractContextManager[object]] | None = None,
) -> None:
    """Atomically and durably replace ``path`` with ``data``.

    Args:
        path: Target file. With ``dir_fd`` it must be a bare name inside that
            directory, and every open is relative to the pinned descriptor.
        data: The complete new contents.
        mode: Permission bits for the result. ``None`` keeps the bits of an
            existing regular target, and otherwise uses the ``open()`` default
            (``0o666`` less the umask).
        dir_fd: Optional open directory descriptor the write is confined to.
        publish: Optional context-manager factory held around the rename only,
            for callers that fence publication.

    The temporary file is created exclusively without following symlinks and is
    removed on any failure before the rename. If the directory sync fails after
    the rename, the error propagates and the new bytes are already visible.
    """
    if dir_fd is None:
        target = Path(path)
        directory: str | Path = target.parent
        name = target.name
        temporary: str | Path = directory / f".{name}.{uuid.uuid4().hex}.tmp"
        destination: str | Path = target
    else:
        name = os.fspath(path)
        if not name or "/" in name:
            raise ValueError("dir_fd writes take a bare file name")
        temporary = f".{name}.{uuid.uuid4().hex}.tmp"
        destination = name
    if mode is None:
        try:
            existing = os.stat(destination, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and stat.S_ISREG(existing.st_mode):
            mode = stat.S_IMODE(existing.st_mode)
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o666 if mode is None else 0o600,
        dir_fd=dir_fd,
    )
    replaced = False
    try:
        with os.fdopen(fd, "wb") as handle:
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            full_fsync(handle.fileno())
        with publish() if publish is not None else contextlib.nullcontext():
            if dir_fd is None:
                os.replace(temporary, destination)
            else:
                os.replace(temporary, destination, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
    finally:
        if not replaced:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=dir_fd)
    if dir_fd is None:
        fsync_directory(directory)
    else:
        fsync_directory(dir_fd=dir_fd)


def atomic_write_text(
    path: StrPath,
    text: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
    dir_fd: int | None = None,
) -> None:
    """Atomically and durably replace ``path`` with encoded ``text``."""
    atomic_write_bytes(path, text.encode(encoding), mode=mode, dir_fd=dir_fd)


def commit_temp(temporary: StrPath, path: StrPath) -> None:
    """Durably publish a sibling temp file another writer produced (e.g. audio).

    The caller owns ``temporary`` and removes it if this raises before the rename.
    """
    fd = os.open(temporary, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        full_fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)
    fsync_directory(Path(path).parent)


def rename_noreplace(source: StrPath, target: StrPath) -> None:
    """Rename atomically, failing if ``target`` exists (even an empty directory).

    Plain ``os.rename`` silently replaces an empty target directory on macOS.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(os.fsencode(source), os.fsencode(target), 4)
    elif sys.platform.startswith("linux"):
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        result = rename(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    else:
        raise RuntimeError("exclusive_publication_unsupported")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, "exclusive_publication_failed")
