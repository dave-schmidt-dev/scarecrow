"""Connection-level guards: peer credentials and inbound frame nesting depth."""

from __future__ import annotations

import os
import re
import socket
import struct
import sys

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
