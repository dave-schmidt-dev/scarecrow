"""Shared helpers and fixtures for the test_native_bridge_* test modules."""

from __future__ import annotations

import atexit
import functools
import shutil
import socket
from pathlib import Path

from scarecrow.native_bridge import (
    decode_frame,
)
from tests.helpers import short_socket_dir


@functools.cache
def _private_socket_dir() -> Path:
    """One private directory per test process, short enough for AF_UNIX paths.

    The bridge refuses a socket directory it does not own, so tests cannot
    bind directly in the shared ``/tmp``. Socket names here carry a pid and a
    nanosecond stamp, hence the wider name budget.
    """
    directory = short_socket_dir(prefix="scb-", name_budget=56)
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    return directory


def bridge_socket_path(name: str) -> Path:
    """Return a socket path inside this process's private test directory."""
    return _private_socket_dir() / name


class _BridgeCapture:
    """Protocol-only capture fake; production bridge uses the real owner."""

    def start(self, _payload):
        return "test-session"

    def pause(self):
        return None

    def resume(self):
        return None

    def stop(self):
        return "closed"

    def discard(self):
        return "discarded"


def recv_frame(sock: socket.socket) -> dict:
    data = bytearray()
    while not data.endswith(b"\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise AssertionError("bridge closed before response")
        data.extend(chunk)
    return decode_frame(bytes(data))


def recv_until(sock: socket.socket, predicate) -> dict:
    """Read through asynchronous events until the requested frame arrives."""
    while True:
        frame = recv_frame(sock)
        if predicate(frame):
            return frame
