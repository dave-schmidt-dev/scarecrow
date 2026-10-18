"""Connection-level guards: peer credentials and inbound frame nesting depth."""

from __future__ import annotations

import os
import re
import socket
import stat
import struct
import sys
from pathlib import Path

from .framing import BridgeProtocolError

# Real frames nest under ten levels; this leaves wide margin while staying far
# below the interpreter recursion limit the stdlib JSON decoder relies on.
MAX_FRAME_DEPTH = 64

# macOS <sys/un.h>: SOL_LOCAL level, LOCAL_PEERPID option, struct xucred.
_SOL_LOCAL = 0
_LOCAL_PEERPID = 0x002
_XUCRED_SIZE = 76
_XUCRED_VERSION = 0

# An unterminated string consumes the rest of the frame, keeping the scan
# linear; the decoder rejects such a frame anyway.
_BRACKETS = re.compile(rb'"(?:[^"\\]|\\.)*"?|[\[\]{}]', re.DOTALL)


def read_peer_credentials(conn: socket.socket) -> tuple[int, int]:
    """Return the connected Unix-socket peer's ``(uid, pid)`` from the kernel.

    Raises:
        OSError: The platform cannot report both values for this socket.
    """
    if sys.platform == "darwin":
        raw = conn.getsockopt(_SOL_LOCAL, socket.LOCAL_PEERCRED, _XUCRED_SIZE)
        version, uid = struct.unpack_from("=II", raw)
        if version != _XUCRED_VERSION:
            raise OSError("unsupported peer credential version")
        (pid,) = struct.unpack("=i", conn.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID, 4))
        return uid, pid
    pid, uid, _gid = struct.unpack(
        "=iII", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    )
    return uid, pid


def peer_rejection(
    credentials: tuple[int, int], *, expected_pid: int | None
) -> str | None:
    """Return why a peer is refused, or ``None`` when it may handshake.

    The peer must run as this process's effective user and, when the launching
    app named itself, must be that exact process.
    """
    uid, pid = credentials
    if uid != os.geteuid():
        return "peer_uid_mismatch"
    if expected_pid is not None and pid != expected_pid:
        return "peer_pid_mismatch"
    return None


def require_bounded_depth(raw: bytes, *, limit: int = MAX_FRAME_DEPTH) -> None:
    """Reject a frame nested deeper than ``limit`` before it reaches the decoder.

    Brackets inside JSON strings do not count. The common case, a frame with
    fewer brackets than the limit, skips the string-aware scan entirely.
    """
    if raw.count(b"[") + raw.count(b"{") <= limit:
        return
    depth = 0
    for match in _BRACKETS.finditer(raw):
        token = match.group()
        if token in (b"[", b"{"):
            depth += 1
            if depth > limit:
                raise BridgeProtocolError(f"frame nesting exceeds {limit} levels")
        elif token in (b"]", b"}"):
            depth -= 1


def open_private_directory(directory: Path) -> int:
    """Open the socket directory as an fd and make sure it is private.

    The final component must be a real directory (not a symlink) owned by this
    user; it is tightened to 0700 through the fd, never by pathname. The caller
    closes the returned fd.

    Raises:
        PermissionError: The directory is a symlink, foreign, or stays open.
    """
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise PermissionError("bridge socket directory is not a real dir") from exc
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise PermissionError("bridge socket directory is not owned by this user")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
            if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
                raise PermissionError("bridge socket directory is not owner-only")
    except BaseException:
        os.close(fd)
        raise
    return fd


def secure_bound_socket(dir_fd: int, directory: Path, name: str) -> None:
    """Verify a just-bound socket landed in ``dir_fd`` and make it 0600.

    ``bind`` resolves a pathname, so this confirms the pathname still names the
    validated directory and that the entry is this user's socket, then chmods
    and re-checks the same inode relative to the directory fd.

    Raises:
        PermissionError: The directory was swapped or the entry is not ours.
    """
    held = os.fstat(dir_fd)
    resolved = os.stat(directory)
    if (resolved.st_dev, resolved.st_ino) != (held.st_dev, held.st_ino):
        raise PermissionError("bridge socket directory changed during bind")
    before = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.geteuid():
        raise PermissionError("bridge endpoint is not this user's socket")
    os.chmod(name, 0o600, dir_fd=dir_fd, follow_symlinks=False)
    after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if (
        (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
        or not stat.S_ISSOCK(after.st_mode)
        or stat.S_IMODE(after.st_mode) != 0o600
    ):
        raise PermissionError("bridge socket is not owner-only")
