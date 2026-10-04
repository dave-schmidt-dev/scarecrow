"""Wire protocol constants, frame encode/decode, and handshake version check."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TypeVar

from scarecrow.runtime_protocol import (
    RUNTIME_PROTOCOL,
    RUNTIME_VERSION,
    VOICE_CLIP_COMMANDS,
)

BRIDGE_PROTOCOL = "scarecrow.native.bridge"
BRIDGE_VERSION = RUNTIME_VERSION
MAX_FRAME_BYTES = 256 * 1024
DEFAULT_HANDSHAKE_TIMEOUT = 10.0
DEFAULT_CLIENT_IDLE_TIMEOUT = 30.0
DEFAULT_OUTBOUND_CAPACITY = 256
DEFAULT_RESTART_LIMIT = 3
DEFAULT_RESTART_WINDOW = 60.0
SHUTDOWN_WAIT_TIMEOUT = 1.0
WRITER_JOIN_TIMEOUT = 1.0
METER_SERVICE_INTERVAL = 16

T = TypeVar("T")


class BridgeProtocolError(ValueError):
    """A malformed or incompatible bridge frame."""


def _process_is_alive(pid: int) -> bool:
    """Return whether a specific owner process still exists."""
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def encode_frame(
    message: Mapping[str, object], *, max_bytes: int = MAX_FRAME_BYTES
) -> bytes:
    """Encode one compact, bounded JSON frame."""
    try:
        encoded = (
            json.dumps(
                message, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            ).encode("utf-8")
            + b"\n"
        )
    except (TypeError, ValueError) as exc:
        raise BridgeProtocolError(f"frame is not JSON serializable: {exc}") from exc
    if message.get("command") in VOICE_CLIP_COMMANDS:
        max_bytes = min(max_bytes, MAX_FRAME_BYTES - 1)
    if len(encoded) > max_bytes:
        raise BridgeProtocolError(f"frame exceeds {max_bytes} bytes")
    return encoded


def decode_frame(
    line: bytes | str, *, max_bytes: int = MAX_FRAME_BYTES
) -> dict[str, object]:
    """Decode one newline-delimited JSON object and reject trailing data."""
    raw = line.encode("utf-8") if isinstance(line, str) else line
    if len(raw) > max_bytes:
        raise BridgeProtocolError(f"frame exceeds {max_bytes} bytes")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BridgeProtocolError(f"invalid JSON frame: {exc}") from exc
    if not isinstance(value, dict):
        raise BridgeProtocolError("frame must be a JSON object")
    if value.get("command") in VOICE_CLIP_COMMANDS and len(raw) >= MAX_FRAME_BYTES:
        raise BridgeProtocolError("voice clip frame must be strictly below limit")
    return value


def default_socket_path(base_dir: Path | None = None) -> Path:
    """Return the private discovery endpoint used by the launcher."""
    configured = os.environ.get("SCARECROW_BRIDGE_SOCKET")
    if configured:
        return Path(configured).expanduser()
    runtime_dir = os.environ.get("SCARECROW_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir).expanduser() / "native-bridge.sock"
    return (base_dir or Path.cwd()) / ".runtime" / "native-bridge.sock"


def _version_from_hello(message: Mapping[str, object]) -> int:
    protocol = message.get("protocol", message.get("name"))
    if protocol not in {BRIDGE_PROTOCOL, RUNTIME_PROTOCOL, None}:
        raise BridgeProtocolError(f"unsupported protocol: {protocol!r}")
    versions = message.get("versions")
    if versions is None:
        versions = [
            message.get("version", message.get("protocol_version", BRIDGE_VERSION))
        ]
    if not isinstance(versions, list):
        raise BridgeProtocolError("hello versions must be an array")
    candidates = [
        value
        for value in versions
        if isinstance(value, int) and not isinstance(value, bool)
    ]
    if BRIDGE_VERSION not in candidates:
        raise BridgeProtocolError(
            f"no mutually supported protocol version: {candidates!r}"
        )
    return BRIDGE_VERSION
