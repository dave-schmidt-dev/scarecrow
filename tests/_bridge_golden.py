"""Golden bridge frames shared by the Python suite and the regeneration script.

Each ``tests/fixtures/bridge/*.json`` file holds request envelopes exactly as
``ScarecrowBridgeFrameParser`` encodes them in Swift, and the replies a real
``NativeBridgeServer`` + ``RuntimeCoordinator`` returned for them. The Swift
suite asserts its encoders produce those requests and decodes those replies;
this module replays the requests through the real Python worker. Neither side
fakes the other, so an envelope or reply drift fails both suites (the
2026-10-17 envelope leak passed both because each faked its peer).

Ownership: requests are Swift-owned and only change with a Swift encoder
change; replies are Python-owned and are rewritten by
``scripts/regenerate_bridge_golden_frames.py``.

Normalization is limited to values the worker generates per run:

* ``recording_document_epoch``: requests carry :data:`GOLDEN_EPOCH`, which is
  swapped for the negotiated epoch on the way out; the ``hello_ack`` epoch is
  swapped back.
* The live session directory (``session_id``) becomes :data:`SESSION_DIR`.
* A journal-allocated ``live_speaker_op`` ``op_id`` becomes :data:`OP_ID`.
* The wall-clock ``timestamp`` of a recording document mutation receipt, and of
  the history and receipt rows in a ``recording_document`` page, becomes
  :data:`GOLDEN_TIMESTAMP` (a number, because the Mac decodes it as a date).
* ``history_metadata.retained_bytes`` of a page with retained history becomes
  :data:`GOLDEN_RETAINED_BYTES`: it is the serialized size of those timestamps,
  so it varies with their digits.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psutil

from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.native_bridge import NativeBridgeServer, encode_frame
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.primitives import NullCaptureOwner
from scarecrow.runtime_protocol import RuntimeState
from tests._native_bridge_support import bridge_socket_path, recv_frame, recv_until

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "bridge"
# scripts/check_sensitive_content.py admits a tests/fixtures JSON file only
# with an exact-byte synthetic provenance entry.
PROVENANCE = ROOT / "scripts" / "fixtures" / "audio-provenance.json"
HELLO = "hello"
GOLDEN_EPOCH = "0123456789abcdef0123456789abcdef"
SESSION_DIR = "<session_dir>"
OP_ID = "<op_id>"
GOLDEN_TIMESTAMP = 1700000000.0
GOLDEN_RETAINED_BYTES = 4096
DOCUMENT_COMMANDS = frozenset(
    {"recording_document", "recording_edit", "recording_undo"}
)
_HEX32 = re.compile(r"^[0-9a-f]{32}$")

# Every golden fixture. ``hello`` is the handshake each scenario opens with,
# so its exchange is checked on every connection; each file names the runtime
# ``scenario`` its requests run against.
FIXTURES = (
    HELLO,
    "capture_snapshot",
    "capture_preferences_update",
    "recording_report_templates",
    "recording_trash_status",
    "recording_document_read",
    "recording_edit",
    "recording_undo",
    "live_speaker_op_participant_metadata",
    "component_status",
)

# The live recording's Participants note and roster, as the recorder writes
# them before the Mac asks for participant metadata.
LIVE_NOTE = 'mic:"Alice" sys:"Bob"'
LIVE_ROSTER_OP_ID = "00000000000000000000000000000001"

# The finished recording the ``document`` scenario seeds: a synthetic two-speaker
# transcript the document store accepts (no audio, summary or sidecar yet).
DOCUMENT_ID = "golden_recording"
DOCUMENT_LINES = (
    ("mic", "Alice", 1.0, "Welcome to the review."),
    ("sys", "Bob", 4.0, "Thanks, glad to join."),
    ("mic", "Alice", 7.5, "First item is the budget."),
    ("sys", "Bob", 11.0, "Budget looks fine to me."),
)


def fixture_path(name: str) -> Path:
    return FIXTURE_DIR / f"{name}.json"


def load_fixture(name: str) -> dict:
    return json.loads(fixture_path(name).read_text(encoding="utf-8"))


def dump_fixture(fixture: dict) -> str:
    """The one on-disk form, so regeneration diffs stay reviewable."""
    return json.dumps(fixture, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def provenance_key(name: str) -> str:
    return fixture_path(name).relative_to(ROOT).as_posix()


def provenance_entry(name: str, text: str) -> dict[str, str]:
    """The synthetic provenance entry for a golden fixture's exact bytes."""
    return {
        "kind": "synthetic",
        "label": "BRIDGE_GOLDEN_FRAME",
        "source": "swift_encoder_envelopes_and_synthetic_worker_replies",
        "generator": "scripts/regenerate_bridge_golden_frames.py",
        "description": (
            "Bridge request envelopes as the Mac encoders write them and replies "
            "from a real worker over a hermetic scratch root with an invented "
            "Alice/Bob roster; no captured audio, transcript or user data."
        ),
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def canonical(value: object) -> str:
    """Compare as canonical JSON: ``{"ok": True} == {"ok": 1}`` in Python."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class _LiveCaptureOwner(NullCaptureOwner):
    """The production null owner, pointed at one active live session."""

    session_started_at = 1000.0

    def __init__(self, session_dir: Path, **kwargs) -> None:
        super().__init__(**kwargs)
        self.session_id = str(session_dir)


def _live_session(root: Path) -> Path:
    session = root / "golden_live"
    session.mkdir()
    lines = [
        {"type": "note", "tag": "SPEAKERS", "text": LIVE_NOTE, "elapsed": 0.0},
        {"type": "transcript", "text": "hello", "elapsed": 1.0, "source": "mic"},
    ]
    session.joinpath("transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    roster = {
        "op": "roster",
        "op_id": LIVE_ROSTER_OP_ID,
        "ts": 1000.0,
        "members": [
            {"id": "ls:1", "name": "Alice", "home": "mic"},
            {"id": "ls:2", "name": "Bob", "home": "sys"},
        ],
    }
    session.joinpath("speaker_ops.jsonl").write_text(
        json.dumps(roster) + "\n", encoding="utf-8"
    )
    session.joinpath(".active").write_text(
        json.dumps({"pid": os.getpid(), "create_time": psutil.Process().create_time()}),
        encoding="utf-8",
    )
    return session


def _document_recording(root: Path) -> Path:
    session = root / DOCUMENT_ID
    session.mkdir()
    lines = [
        {
            "type": "transcript",
            "source": source,
            "speaker": speaker,
            "elapsed": elapsed,
            "text": text,
        }
        for source, speaker, elapsed, text in DOCUMENT_LINES
    ]
    session.joinpath("transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    return session


def _runtime(scenario: str, root: Path) -> tuple[RuntimeCoordinator, Path | None]:
    store = CapturePreferencesStore(root / "capture_preferences.json")
    if scenario == "live":
        session = _live_session(root)
        runtime = RuntimeCoordinator(
            capture=_LiveCaptureOwner(session, preferences_store=store),
            recordings_root=root,
        )
        runtime._state = RuntimeState.RECORDING
        return runtime, session
    if scenario not in {"capture", "archive", "document"}:
        raise ValueError(f"unknown golden scenario: {scenario}")
    if scenario == "document":
        _document_recording(root)
    owner = NullCaptureOwner(preferences_store=store)
    return RuntimeCoordinator(capture=owner, recordings_root=root), None


class GoldenConnection:
    """One handshaken socket to a real worker, normalizing per-run values."""

    def __init__(self, client: socket.socket, epoch: str, session: Path | None):
        self._client = client
        self._epoch = epoch
        self._session = session

    def exchange(self, request: dict) -> dict:
        frame = json.loads(json.dumps(request))
        if "recording_document_epoch" in frame:
            if frame["recording_document_epoch"] != GOLDEN_EPOCH:
                raise AssertionError("golden requests carry GOLDEN_EPOCH")
            frame["recording_document_epoch"] = self._epoch
        request_id = frame["request_id"]
        self._client.sendall(encode_frame(frame))
        reply = recv_until(
            self._client,
            lambda f: f.get("type") == "response" and f.get("request_id") == request_id,
        )
        return self.normalize(reply)

    def normalize(self, reply: dict) -> dict:
        text = json.dumps(reply)
        if self._session is not None:
            for path in {str(self._session.resolve()), str(self._session)}:
                text = text.replace(json.dumps(path)[1:-1], SESSION_DIR)
        value = json.loads(text)
        payload = value.get("payload")
        if (
            value.get("command") == "live_speaker_op"
            and isinstance(payload, dict)
            and payload.get("op_id") is not None
        ):
            if not _HEX32.match(str(payload["op_id"])):
                raise AssertionError(f"unexpected op_id: {payload['op_id']!r}")
            payload["op_id"] = OP_ID
        if value.get("command") in DOCUMENT_COMMANDS and isinstance(payload, dict):
            _pin_timestamps(payload)
        return value


def _pin_timestamps(payload: dict) -> None:
    """Replace the per-run ``time.time()`` stamps of a document reply."""
    holders = [payload]
    for key in ("history", "receipts"):
        rows = payload.get(key)
        if isinstance(rows, list):
            holders.extend(row for row in rows if isinstance(row, dict))
    for holder in holders:
        if "timestamp" not in holder:
            continue
        stamp = holder["timestamp"]
        if isinstance(stamp, bool) or not isinstance(stamp, float) or stamp <= 0:
            raise AssertionError(f"unexpected document timestamp: {stamp!r}")
        holder["timestamp"] = GOLDEN_TIMESTAMP
    metadata = payload.get("history_metadata")
    if isinstance(metadata, dict) and metadata.get("retained_count"):
        # Every retained history row serializes its timestamp, so the size varies.
        metadata["retained_bytes"] = GOLDEN_RETAINED_BYTES


@contextmanager
def golden_connection(
    scenario: str, root: Path
) -> Iterator[tuple[GoldenConnection, dict]]:
    """Start a real worker for ``scenario`` and send the golden hello.

    Yields the connection and the normalized ``hello_ack``. AF_UNIX paths are
    length-limited, so the socket lives directly under ``/tmp``.
    """
    root.mkdir(parents=True, exist_ok=True)
    runtime, session = _runtime(scenario, root)
    path = bridge_socket_path(f"scarecrow-golden-{os.getpid()}-{time.time_ns()}.sock")
    server = NativeBridgeServer(
        path, runtime=runtime, handshake_timeout=2.0, idle_timeout=10.0
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(10.0)
    try:
        client.connect(str(path))
        client.sendall(encode_frame(load_fixture(HELLO)["exchanges"][0]["request"]))
        ack = recv_frame(client)
        epoch = ack.get("recording_document_epoch")
        if not isinstance(epoch, str) or not _HEX32.match(epoch):
            raise AssertionError(f"hello_ack without a negotiated epoch: {ack!r}")
        ack["recording_document_epoch"] = GOLDEN_EPOCH
        yield GoldenConnection(client, epoch, session), ack
    finally:
        client.close()
        server.close()
        thread.join(timeout=2.0)
        path.unlink(missing_ok=True)
        runtime.shutdown()


def replay(name: str, root: Path) -> list[dict]:
    """Send fixture ``name``'s requests through a fresh worker; return replies."""
    fixture = load_fixture(name)
    with golden_connection(fixture["scenario"], root) as (connection, ack):
        if name == HELLO:
            return [ack]
        return [connection.exchange(item["request"]) for item in fixture["exchanges"]]
