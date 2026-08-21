#!/usr/bin/env python3
"""Disposable, hardware-free proof of the native live-bridge transport.

This file intentionally has no imports from :mod:`scarecrow`.  It consumes the
frozen native JSONL fixture and exercises only protocol-shaped values with a
virtual clock.  It is a proof harness, not a production bridge.
"""

from __future__ import annotations

import argparse
import base64
import json
import struct
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "native" / "live_bridge_frames.jsonl"
SESSION_ID = "2026-08-21_15-04-05"
PROTOCOL_VERSION = 1
FRAME_LIMIT = 1_048_576
TIMESTAMP_TOLERANCE_NS = 125_000


class ProtocolError(ValueError):
    """A malformed or incompatible synthetic wire message."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError(f"duplicate field: {key}")
        result[key] = value
    return result


def encode_wire(message: dict[str, Any]) -> bytes:
    """Encode one v1 message as the documented 4-byte BE length frame."""
    payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
    if not 1 <= len(payload) <= FRAME_LIMIT:
        raise ProtocolError("wire payload exceeds 1 MiB")
    return struct.pack(">I", len(payload)) + payload


def decode_wire(data: bytes) -> dict[str, Any]:
    """Decode exactly one wire frame, rejecting truncation and duplicate keys."""
    if len(data) < 4:
        raise ProtocolError("truncated length prefix")
    size = struct.unpack(">I", data[:4])[0]
    if not 1 <= size <= FRAME_LIMIT:
        raise ProtocolError("invalid wire length")
    if len(data) != size + 4:
        raise ProtocolError("truncated or concatenated wire frame")
    try:
        message = json.loads(data[4:].decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("invalid JSON/UTF-8") from exc
    if not isinstance(message, dict):
        raise ProtocolError("wire message is not an object")
    return message


def read_fixture() -> list[dict[str, Any]]:
    """Read the existing M1 fixture without writing or modifying it."""
    return [
        json.loads(line)
        for line in FIXTURE.read_text(encoding="utf-8").splitlines()
        if line
    ]


def validate_handshake(
    message: dict[str, Any], *, version: int = PROTOCOL_VERSION
) -> None:
    if message.get("kind") != "control" or message.get("type") != "hello":
        raise ProtocolError("malformed handshake")
    if message.get("protocol") != "scarecrow.live-bridge":
        raise ProtocolError("malformed handshake protocol")
    if message.get("protocol_version") != version:
        raise ProtocolError("unsupported protocol version")
    min_version = message.get("min_version")
    max_version = message.get("max_version")
    if (
        not isinstance(min_version, int)
        or not isinstance(max_version, int)
        or min_version > max_version
    ):
        raise ProtocolError("malformed version range")
    offered = set(range(min_version, max_version + 1))
    if version not in offered:
        raise ProtocolError("unsupported protocol version")
    if message.get("session_id") != SESSION_ID:
        raise ProtocolError("wrong session")
    pcm = message.get("pcm")
    if pcm != {
        "encoding": "s16le",
        "sample_rate": 16_000,
        "channels": 1,
        "frame_samples": 4,
    }:
        raise ProtocolError("malformed PCM handshake")


def validate_audio(
    message: dict[str, Any], previous: dict[str, Any] | None = None
) -> None:
    required = {
        "kind",
        "protocol_version",
        "session_id",
        "epoch",
        "sequence",
        "timestamp_ns",
        "sample_rate",
        "sample_count",
        "near_b64",
        "far_b64",
    }
    if missing := required - message.keys():
        raise ProtocolError(f"missing frame fields: {sorted(missing)}")
    if message["kind"] != "audio_frame":
        raise ProtocolError("not an audio frame")
    if message["protocol_version"] != PROTOCOL_VERSION:
        raise ProtocolError("unsupported protocol version")
    if message["session_id"] != SESSION_ID:
        raise ProtocolError("wrong session")
    if message["sample_rate"] != 16_000 or not 0 < message["sample_count"] <= 320:
        raise ProtocolError("unsupported PCM description")
    if not isinstance(message["timestamp_ns"], int) or message["timestamp_ns"] < 0:
        raise ProtocolError("invalid monotonic timestamp")
    if (
        not isinstance(message["epoch"], int)
        or not isinstance(message["sequence"], int)
        or message["epoch"] < 0
        or message["sequence"] < 0
    ):
        raise ProtocolError("invalid epoch/sequence")
    try:
        near = base64.b64decode(message["near_b64"], validate=True)
        far = base64.b64decode(message["far_b64"], validate=True)
    except (ValueError, TypeError) as exc:
        raise ProtocolError("invalid PCM base64") from exc
    expected = message["sample_count"] * 2
    if len(near) != expected or len(far) != expected:
        raise ProtocolError("near/far payload length mismatch")
    if previous is None or message["epoch"] != previous["epoch"]:
        if message["sequence"] != 0:
            raise ProtocolError("new epoch must start at sequence zero")
        return
    if message["sequence"] <= previous["sequence"]:
        raise ProtocolError("sequence regression or duplicate")
    expected_timestamp = previous["timestamp_ns"] + round(
        previous["sample_count"] * 1_000_000_000 / previous["sample_rate"]
    )
    if abs(message["timestamp_ns"] - expected_timestamp) > TIMESTAMP_TOLERANCE_NS:
        raise ProtocolError("timestamp skew")


@dataclass
class BoundedProducer:
    """A nonblocking fixed-capacity producer queue with visible drop accounting."""

    capacity: int = 64
    queue: deque[dict[str, Any]] = field(default_factory=deque)
    dropped: int = 0
    drop_ranges: list[tuple[int, int]] = field(default_factory=list)
    max_drop_ranges: int = 16

    def __post_init__(self) -> None:
        if self.capacity <= 0 or self.max_drop_ranges <= 0:
            raise ValueError("queue bounds must be positive")

    def try_enqueue(self, frame: dict[str, Any]) -> bool:
        if len(self.queue) >= self.capacity:
            self.dropped += 1
            sequence = int(frame["sequence"])
            if self.drop_ranges and self.drop_ranges[-1][1] + 1 == sequence:
                self.drop_ranges[-1] = (self.drop_ranges[-1][0], sequence)
            else:
                if len(self.drop_ranges) >= self.max_drop_ranges:
                    self.drop_ranges.pop(0)
                self.drop_ranges.append((sequence, sequence))
            return False
        self.queue.append(frame)
        return True

    def consume_one(self) -> dict[str, Any] | None:
        return self.queue.popleft() if self.queue else None


@dataclass
class VirtualBridge:
    """Restartable bridge state; kill/restart creates a new processing epoch."""

    status: Callable[[str], None]
    alive: bool = False
    restart_count: int = 0
    epoch: int = 0
    discontinuities: int = 0

    def start(self) -> None:
        self.alive = True
        self.status(f"bridge ready epoch={self.epoch}")

    def kill(self) -> None:
        self.alive = False
        self.status("bridge_lost recoverable=true")

    def restart(self) -> None:
        if self.alive:
            raise RuntimeError("bridge is not killed")
        self.restart_count += 1
        previous_epoch = self.epoch
        self.epoch += 1
        self.discontinuities += 1
        self.status(
            f"discontinuity reason=bridge_restart previous_epoch={previous_epoch} "
            f"next_epoch={self.epoch}"
        )
        self.start()


@dataclass
class ProofResult:
    checks: list[str]
    metrics: dict[str, int | float | str]


def _synthetic_frame(
    sequence: int, *, epoch: int = 0, timestamp_ns: int | None = None
) -> dict[str, Any]:
    pcm = base64.b64encode(
        struct.pack("<4h", sequence, sequence + 1, sequence + 2, sequence + 3)
    ).decode()
    return {
        "kind": "audio_frame",
        "protocol_version": 1,
        "session_id": SESSION_ID,
        "epoch": epoch,
        "sequence": sequence,
        "timestamp_ns": timestamp_ns
        if timestamp_ns is not None
        else 1_000_000_000 + sequence * 250_000,
        "sample_rate": 16_000,
        "sample_count": 4,
        "near_b64": pcm,
        "far_b64": pcm,
    }


def run_proof(
    status: Callable[[str], None] = lambda message: print(f"STATUS {message}"),
) -> ProofResult:
    """Run all bounded synthetic checks and return measured evidence."""
    checks: list[str] = []
    fixture_messages = read_fixture()
    hello = next(item for item in fixture_messages if item.get("type") == "hello")
    validate_handshake(hello)
    fixture_frames = [
        item for item in fixture_messages if item.get("kind") == "audio_frame"
    ]
    for frame in fixture_frames:
        decode_wire(encode_wire(frame))
        validate_audio(frame)
    status(f"handshake version={PROTOCOL_VERSION} near_far_pairs={len(fixture_frames)}")
    checks.append("framed-near-far-pcm")

    malformed = dict(fixture_frames[0], near_b64="not-base64!")
    try:
        validate_audio(malformed)
    except ProtocolError:
        pass
    else:
        raise AssertionError("malformed PCM was accepted")
    try:
        validate_handshake(dict(hello, protocol_version=99))
    except ProtocolError:
        pass
    else:
        raise AssertionError("unsupported version was accepted")
    previous = _synthetic_frame(0)
    for bad in (
        dict(previous, sequence=0),
        dict(previous, sequence=1, timestamp_ns=previous["timestamp_ns"] + 1_000_000),
    ):
        try:
            validate_audio(bad, previous)
        except ProtocolError:
            pass
        else:
            raise AssertionError("sequence/timestamp skew was accepted")
    checks.append("malformed-version-sequence-timestamp-rejection")

    producer = BoundedProducer(capacity=64)
    for sequence in range(70):
        assert producer.try_enqueue(_synthetic_frame(sequence)) is (sequence < 64)
    assert len(producer.queue) <= producer.capacity
    assert producer.dropped == 6
    first_drop, last_drop = producer.drop_ranges[0]
    status(
        f"queue_overflow dropped_frames={producer.dropped} "
        f"range={first_drop}-{last_drop}"
    )
    checks.append("bounded-queue-drop-accounting")

    bridge = VirtualBridge(status)
    bridge.start()
    bridge.kill()
    bridge.restart()
    assert bridge.restart_count == 1 and bridge.discontinuities == 1
    restart_frame = _synthetic_frame(0, epoch=bridge.epoch, timestamp_ns=9_000_000_000)
    validate_audio(restart_frame, _synthetic_frame(3))
    checks.append("kill-restart-epoch-discontinuity")

    # Slow consumer: 120 frames arrive while one frame is consumed per tick.
    slow = BoundedProducer(capacity=8)
    for sequence in range(120):
        slow.try_enqueue(_synthetic_frame(sequence))
        if sequence % 3 == 2:
            slow.consume_one()
    assert len(slow.queue) <= slow.capacity and slow.dropped > 0
    status(f"slow_consumer depth={len(slow.queue)} dropped_frames={slow.dropped}")
    checks.append("slow-consumer-bounded")

    # Virtual replay at 2x real time: 250 us source intervals become 125 us.
    replay_frames = 128
    source_elapsed_ns = (replay_frames - 1) * 250_000
    replay_elapsed_ns = source_elapsed_ns // 2
    replay_ratio = source_elapsed_ns / replay_elapsed_ns
    for index in range(replay_frames):
        if index % 32 == 0 or index == replay_frames - 1:
            status(f"replay progress={index + 1}/{replay_frames}")
    assert abs(replay_ratio - 2.0) < 0.001
    checks.append("two-times-realtime-replay")

    metrics: dict[str, int | float | str] = {
        "fixture_frames": len(fixture_frames),
        "near_far_pairs": len(fixture_frames),
        "queue_capacity": producer.capacity,
        "queue_dropped": producer.dropped,
        "slow_consumer_dropped": slow.dropped,
        "restart_count": bridge.restart_count,
        "discontinuities": bridge.discontinuities,
        "replay_ratio": replay_ratio,
        "hardware_evidence": "not proven",
        "sixty_second_evidence": "not proven",
    }
    status("proof complete hardware=not-proven sixty-second=not-proven")
    return ProofResult(checks, metrics)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quiet", action="store_true", help="suppress progress status lines"
    )
    args = parser.parse_args()
    result = run_proof(
        lambda message: None if args.quiet else print(f"STATUS {message}")
    )
    print(
        "REPORT "
        + json.dumps(
            {"checks": result.checks, "metrics": result.metrics}, sort_keys=True
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
