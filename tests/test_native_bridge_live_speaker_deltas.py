"""Incremental ``live_speakers`` frames rebuild exactly the full snapshots.

The client side here mirrors the Mac's ``ScarecrowLiveSpeakerDeltaChain``;
``tests/fixtures/live_speaker_deltas.json`` holds one written sequence that
the Swift test replays against the same expected payloads.
"""

from __future__ import annotations

import json
import random
import socket
import threading
import time
from pathlib import Path

import pytest

from scarecrow.native_bridge import BRIDGE_PROTOCOL, _SocketWriter, encode_frame
from scarecrow.native_bridge import live_speaker_deltas as deltas
from scarecrow.runtime_protocol import EventName

FIXTURE = Path(__file__).parent / "fixtures" / "live_speaker_deltas.json"
FULL = EventName.LIVE_SPEAKERS.value
DELTA = EventName.LIVE_SPEAKERS_DELTA.value


class _Chain:
    """The client's apply rules: exact session and base revision, else drop."""

    def __init__(self) -> None:
        self.base: dict | None = None
        self.revision = 0

    def receive(self, frame: dict) -> dict | None:
        payload = frame["payload"]
        if frame["event"] == FULL:
            self.base, self.revision = payload, 0
            return payload
        base = self.base
        if (
            base is None
            or payload["session_id"] != base.get("session_id")
            or payload["base_revision"] != self.revision
        ):
            self.base = None
            return None
        self.base = deltas.apply(base, payload)
        self.revision = payload["revision"]
        return self.base


class _Socket:
    """Records written frames; ``gate`` can hold the first write."""

    def __init__(self, gate: threading.Event | None = None) -> None:
        self.frames: list[bytes] = []
        self.gate = gate
        self.started = threading.Event()
        self.done = threading.Event()

    def sendall(self, frame: bytes) -> None:
        self.started.set()
        if self.gate is not None and not self.gate.wait(5.0):
            raise OSError("test socket was not released")
        self.frames.append(frame)
        if json.loads(frame).get("event") == "end":
            self.done.set()


def _payloads(seed: int, steps: int, entries: int = 0) -> list[dict]:
    """Snapshot payloads whose fields change, appear and disappear at random."""
    rng = random.Random(seed)
    session = "/rec/one"
    assignments = {f"line_{i}": f"ls:{i % 3 + 1}" for i in range(entries)}
    names = {"ls:1": "Speaker 1", "ls:2": "Speaker 2", "ls:3": "Speaker 3"}
    optional: dict[str, object] = {}
    out = []
    for step in range(steps):
        roll = rng.random()
        if step and step == steps // 2:
            session = "/rec/two"
            assignments = {}
        elif roll < 0.45:
            assignments[f"line_{len(assignments) + step}"] = f"ls:{rng.randrange(1, 4)}"
        elif roll < 0.55 and assignments:
            assignments.pop(rng.choice(sorted(assignments)))
        elif roll < 0.62 and assignments:
            assignments[rng.choice(sorted(assignments))] = "ls:2"
        elif roll < 0.67:
            names[f"ls:{rng.randrange(1, 4)}"] = rng.choice(["Alice", "Bob", "Zoë"])
        else:
            key = rng.choice(
                [
                    "splits",
                    "excluded",
                    "roster",
                    "roster_prior",
                    "participant_metadata",
                    "truncated",
                ]
            )
            if key in optional:
                del optional[key]
            else:
                optional[key] = {
                    "splits": {"line_1": [2, 5]},
                    "excluded": ["line_0"],
                    "roster": [{"id": "r1", "name": "Alice"}],
                    "roster_prior": {"mic": "r1"},
                    "participant_metadata": {"r1": {"title": "Host"}},
                    "truncated": True,
                }[key]
        out.append(
            {
                "session_id": session,
                "speakers": [
                    {
                        "id": k,
                        "name": v,
                        "human": not v.startswith("Speaker"),
                        "color_index": int(k[-1]),
                    }
                    for k, v in sorted(names.items())
                ],
                "assignments": dict(assignments),
                "notices": step % 4,
                **optional,
            }
        )
    return out


def _message(sequence: int, payload: dict, event: str = FULL) -> dict:
    return {
        "protocol": BRIDGE_PROTOCOL,
        "version": 1,
        "type": "event",
        "sequence": sequence,
        "event": event,
        "state": "recording",
        "timestamp": 1000.0 + sequence,
        "payload": payload,
    }


def _write(payloads, *, opted_in=True, gate=None, capacity=4096, interleave=False):
    """Send every payload through a real writer; return the written frames."""
    sock = _Socket(gate)
    writer = _SocketWriter(sock, capacity=capacity)  # type: ignore[arg-type]
    if opted_in:
        writer.live_speaker_deltas = deltas.DeltaEncoder()
    writer.start()
    try:
        for i, payload in enumerate(payloads):
            if interleave and i % 3 == 0:
                writer.send(
                    _message(i, {"text": "x"}, "transcript"), event_name="transcript"
                )
            assert writer.send(_message(i, payload), event_name=FULL)
            if i == 0 and gate is not None:
                assert sock.started.wait(5.0)  # the first write now blocks
        if gate is not None:
            gate.set()
        writer.send(_message(len(payloads), {}, "end"), event_name="end")
        assert sock.done.wait(5.0)
    finally:
        writer.close()
    return [json.loads(f) for f in sock.frames], sock.frames


def _live(frames):
    return [f for f in frames if f["event"] in (FULL, DELTA)]


@pytest.mark.parametrize("seed", range(6))
def test_every_rebuilt_frame_equals_its_full_snapshot(seed):
    payloads = _payloads(seed, 160, entries=seed * 40)
    frames, _ = _write(payloads, interleave=seed % 2 == 0)
    chain = _Chain()
    rebuilt = [chain.receive(frame) for frame in _live(frames)]
    assert rebuilt == payloads
    kinds = [frame["event"] for frame in _live(frames)]
    assert kinds.count(DELTA) > kinds.count(FULL) * 4
    assert max(f["payload"].get("revision", 0) for f in frames) < deltas.FULL_EVERY


def test_frames_the_queue_evicts_never_break_the_chain():
    payloads = _payloads(7, 120, entries=50)
    frames, _ = _write(payloads, gate=threading.Event(), capacity=8)
    live = _live(frames)
    assert len(live) < len(payloads)  # the bounded queue dropped some
    chain = _Chain()
    rebuilt = [chain.receive(frame) for frame in live]
    assert None not in rebuilt
    remaining = iter(payloads)
    assert all(any(p == r for p in remaining) for r in rebuilt)  # in order
    assert rebuilt[-1] == payloads[-1]


def test_a_lost_delta_is_refused_until_the_next_full_frame():
    payloads = _payloads(3, 3 * deltas.FULL_EVERY, entries=20)[: 2 * deltas.FULL_EVERY]
    frames = _live(_write(payloads)[0])
    lost = next(i for i, f in enumerate(frames) if f["event"] == DELTA)
    chain = _Chain()
    results = [chain.receive(f) for i, f in enumerate(frames) if i != lost]
    healed = next(i for i, f in enumerate(frames) if i > lost and f["event"] == FULL)
    kept = [i for i in range(len(frames)) if i != lost]
    for index, result in zip(kept, results, strict=True):
        if lost < index < healed:
            assert result is None
        else:
            assert result == payloads[index]


def test_without_the_capability_frames_are_byte_identical_to_today():
    payloads = _payloads(11, 40, entries=30)
    _, raw = _write(payloads, opted_in=False)
    expected = [encode_frame(_message(i, p)) for i, p in enumerate(payloads)]
    assert raw[: len(payloads)] == expected


def test_a_delta_costs_the_same_at_300_1200_and_2400_entries():
    sizes = {}
    for entries in (300, 1_200, 2_400):
        base = _payloads(1, 1, entries=entries)[0]
        grown = {**base, "assignments": {**base["assignments"], "line_new": "ls:1"}}
        encoder = deltas.DeltaEncoder()
        full = encode_frame(_message(1, base))
        assert encoder.encode(full) == full
        sizes[entries] = len(encoder.encode(encode_frame(_message(2, grown))))
        assert sizes[entries] < len(full) // 10
    assert sizes[300] == sizes[1_200] == sizes[2_400]


def fixture_frames() -> dict:
    """The written frames and their full payloads for the Swift chain test."""
    payloads = _payloads(42, 24, entries=4)
    frames = _live(_write(payloads)[0])
    return {
        "description": (
            "live_speakers / live_speakers_delta frames as the bridge writer sent "
            "them, each with the full payload a client must rebuild "
            "(tests/test_native_bridge_live_speaker_deltas.py)."
        ),
        "steps": [
            {"frame": frame, "expected": payload}
            for frame, payload in zip(frames, payloads, strict=True)
        ],
    }


def test_swift_fixture_is_current():
    assert json.loads(FIXTURE.read_text(encoding="utf-8")) == fixture_frames()
    steps = fixture_frames()["steps"]
    events = {step["frame"]["event"] for step in steps}
    assert events == {FULL, DELTA}
    patched = [
        step["frame"]["payload"] for step in steps if step["frame"]["event"] == DELTA
    ]
    assert any(p["patches"] for p in patched) and any(p["removed"] for p in patched)


def _serve(tmp_path, capabilities):
    """A real runtime and bridge over a live session; yield the client and ack."""
    from scarecrow.native_bridge import BRIDGE_VERSION, NativeBridgeServer
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import RuntimeState
    from tests._native_bridge_support import bridge_socket_path, recv_frame
    from tests.test_native_bridge_live_speaker_op import _live_session, _LiveCapture

    session_dir = _live_session(tmp_path)
    runtime = RuntimeCoordinator(
        capture=_LiveCapture(str(session_dir)), recordings_root=tmp_path
    )
    runtime._state = RuntimeState.RECORDING
    path = bridge_socket_path(f"scarecrow-delta-{time.time_ns()}.sock")
    server = NativeBridgeServer(
        path, runtime=runtime, handshake_timeout=1.0, idle_timeout=5.0
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5.0)
    client.connect(str(path))
    hello = {"protocol": BRIDGE_PROTOCOL, "versions": [BRIDGE_VERSION], "type": "hello"}
    if capabilities is not None:
        hello["capabilities"] = capabilities
    client.sendall(encode_frame(hello))
    ack = recv_frame(client)
    return (
        client,
        ack,
        lambda: (
            client.close(),
            server.close(),
            thread.join(1.0),
            path.unlink(missing_ok=True),
        ),
    )


def _exchange(client, request_id, payload):
    """Send one live_speaker_op; return the live speaker events and the reply."""
    from tests._native_bridge_support import recv_frame

    client.sendall(
        encode_frame(
            {
                "protocol": BRIDGE_PROTOCOL,
                "version": 1,
                "type": "command",
                "command": "live_speaker_op",
                "request_id": request_id,
                "payload": payload,
            }
        )
    )
    events = []
    while True:
        frame = recv_frame(client)
        if frame.get("request_id") == request_id:
            return events, frame
        if frame.get("event") in (FULL, DELTA):
            events.append(frame)


OPS = [
    {"op": "snapshot"},
    {"op": "label", "speaker_id": "ls:mic", "name": "Alice"},
    {"op": "label", "speaker_id": "ls:mic", "name": "Alicia"},
    {"op": "snapshot"},
    {"op": "label", "speaker_id": "ls:mic", "name": "Alice"},
]


@pytest.mark.parametrize("opted_in", [True, False])
def test_runtime_events_rebuild_to_the_reply_snapshot(tmp_path, opted_in):
    client, ack, close = _serve(tmp_path, [deltas.CAPABILITY] if opted_in else None)
    try:
        assert ack["type"] == "hello_ack"
        assert (deltas.CAPABILITY in ack["capabilities"]) is opted_in
        chain, kinds = _Chain(), []
        for i, op in enumerate(OPS):
            events, reply = _exchange(client, f"op-{i}", op)
            assert reply["ok"] is True, reply
            assert len(events) == 1
            kinds.append(events[0]["event"])
            expected = {
                k: v
                for k, v in reply["payload"].items()
                if k not in ("op_id", "warnings")
            }
            assert chain.receive(events[0]) == expected
    finally:
        close()
    assert kinds[0] == FULL
    assert (DELTA in kinds) is opted_in
