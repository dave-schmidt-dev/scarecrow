"""Versioned bidirectional Unix-socket bridge for the headless runtime.

The bridge is deliberately a local control plane.  It accepts JSON objects
terminated by newlines, validates a single protocol version, forwards typed
commands to :mod:`scarecrow.native_runtime`, and returns responses plus
bounded live events.  It never reads a terminal, opens an editor, or owns a
second audio writer.
"""

from __future__ import annotations

import argparse  # noqa: F401
import contextlib  # noqa: F401
import json  # noqa: F401
import logging
import logging.handlers  # noqa: F401
import math  # noqa: F401
import os  # noqa: F401
import socket  # noqa: F401
import subprocess  # noqa: F401
import sys  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
from collections.abc import Callable, Mapping, Sequence  # noqa: F401
from pathlib import Path  # noqa: F401
from queue import Empty, Full, Queue  # noqa: F401
from types import TracebackType  # noqa: F401
from typing import Any, TypeVar  # noqa: F401

from scarecrow.decision_runtime import DurableDecisionAdapter  # noqa: F401
from scarecrow.native_runtime import (  # noqa: F401
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.runtime_protocol import (
    RUNTIME_PROTOCOL,  # noqa: F401
    RUNTIME_VERSION,  # noqa: F401
    CommandName,  # noqa: F401
    EventName,  # noqa: F401
    RuntimeEvent,  # noqa: F401
)

from .framing import BRIDGE_PROTOCOL as BRIDGE_PROTOCOL
from .framing import BRIDGE_VERSION as BRIDGE_VERSION
from .framing import DEFAULT_CLIENT_IDLE_TIMEOUT as DEFAULT_CLIENT_IDLE_TIMEOUT
from .framing import DEFAULT_HANDSHAKE_TIMEOUT as DEFAULT_HANDSHAKE_TIMEOUT
from .framing import DEFAULT_OUTBOUND_CAPACITY as DEFAULT_OUTBOUND_CAPACITY
from .framing import DEFAULT_RESTART_LIMIT as DEFAULT_RESTART_LIMIT
from .framing import DEFAULT_RESTART_WINDOW as DEFAULT_RESTART_WINDOW
from .framing import MAX_FRAME_BYTES as MAX_FRAME_BYTES
from .framing import METER_SERVICE_INTERVAL as METER_SERVICE_INTERVAL
from .framing import SHUTDOWN_WAIT_TIMEOUT as SHUTDOWN_WAIT_TIMEOUT
from .framing import WRITER_JOIN_TIMEOUT as WRITER_JOIN_TIMEOUT
from .framing import BridgeProtocolError as BridgeProtocolError
from .framing import T as T
from .framing import _process_is_alive as _process_is_alive
from .framing import _version_from_hello as _version_from_hello
from .framing import decode_frame as decode_frame
from .framing import default_socket_path as default_socket_path
from .framing import encode_frame as encode_frame
from .logging_setup import _bridge_log_path as _bridge_log_path
from .logging_setup import _configure_bridge_logging as _configure_bridge_logging
from .logging_setup import _debug_requested as _debug_requested
from .logging_setup import log as log
from .server import NativeBridgeServer as NativeBridgeServer
from .supervisor import BridgeSupervisor as BridgeSupervisor
from .supervisor import _worker_command as _worker_command
from .supervisor import main as main
from .writer import _SocketWriter as _SocketWriter

__all__ = [
    "BRIDGE_PROTOCOL",
    "BRIDGE_VERSION",
    "DEFAULT_CLIENT_IDLE_TIMEOUT",
    "DEFAULT_HANDSHAKE_TIMEOUT",
    "DEFAULT_OUTBOUND_CAPACITY",
    "DEFAULT_RESTART_LIMIT",
    "DEFAULT_RESTART_WINDOW",
    "MAX_FRAME_BYTES",
    "METER_SERVICE_INTERVAL",
    "SHUTDOWN_WAIT_TIMEOUT",
    "WRITER_JOIN_TIMEOUT",
    "BridgeProtocolError",
    "BridgeSupervisor",
    "NativeBridgeServer",
    "T",
    "_SocketWriter",
    "_bridge_log_path",
    "_configure_bridge_logging",
    "_debug_requested",
    "_process_is_alive",
    "_version_from_hello",
    "_worker_command",
    "decode_frame",
    "default_socket_path",
    "encode_frame",
    "log",
    "main",
]
