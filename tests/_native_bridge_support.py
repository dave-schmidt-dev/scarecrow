"""Shared helpers and fixtures for the test_native_bridge_* test modules."""

from __future__ import annotations

import socket

from scarecrow.native_bridge import (
    decode_frame,
)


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
