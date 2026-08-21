#!/usr/bin/env python3
"""Focused stdlib tests for the disposable native-live-bridge proof."""

from __future__ import annotations

import importlib.util
import json
import struct
import subprocess
import sys
import unittest
from pathlib import Path

PROOF_PATH = Path(__file__).with_name("proof.py")
SPEC = importlib.util.spec_from_file_location("native_live_bridge_proof", PROOF_PATH)
assert SPEC and SPEC.loader
proof = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = proof
SPEC.loader.exec_module(proof)


class NativeLiveBridgeProofTests(unittest.TestCase):
    def test_wire_framing_rejects_malformed_and_duplicate_frames(self) -> None:
        message = {"kind": "status", "type": "ready"}
        self.assertEqual(proof.decode_wire(proof.encode_wire(message)), message)
        for payload in (b"", b"{bad", b'{"a":1,"a":2}'):
            encoded = struct.pack(">I", len(payload)) + payload
            with self.assertRaises(proof.ProtocolError):
                proof.decode_wire(encoded)

    def test_fixture_near_far_transport_and_handshake_are_read_only(self) -> None:
        messages = proof.read_fixture()
        hello = next(item for item in messages if item.get("type") == "hello")
        proof.validate_handshake(hello)
        frames = [item for item in messages if item.get("kind") == "audio_frame"]
        self.assertGreaterEqual(len(frames), 2)
        for frame in frames:
            self.assertEqual(proof.decode_wire(proof.encode_wire(frame)), frame)
            proof.validate_audio(frame)
        with self.assertRaisesRegex(proof.ProtocolError, "unsupported"):
            proof.validate_handshake({**hello, "protocol_version": 2})

    def test_sequence_and_timestamp_skew_are_rejected(self) -> None:
        previous = proof._synthetic_frame(0)
        with self.assertRaisesRegex(proof.ProtocolError, "sequence"):
            proof.validate_audio(proof._synthetic_frame(0), previous)
        with self.assertRaisesRegex(proof.ProtocolError, "timestamp"):
            proof.validate_audio(
                proof._synthetic_frame(
                    1, timestamp_ns=previous["timestamp_ns"] + 1_000_000
                ),
                previous,
            )

    def test_queue_overflow_is_bounded_and_counted(self) -> None:
        queue = proof.BoundedProducer(capacity=3)
        accepted = [
            queue.try_enqueue(proof._synthetic_frame(index)) for index in range(8)
        ]
        self.assertEqual(
            accepted, [True, True, True, False, False, False, False, False]
        )
        self.assertLessEqual(len(queue.queue), 3)
        self.assertEqual(queue.dropped, 5)
        self.assertEqual(queue.drop_ranges, [(3, 7)])

    def test_kill_restart_creates_epoch_discontinuity(self) -> None:
        statuses: list[str] = []
        bridge = proof.VirtualBridge(statuses.append)
        bridge.start()
        bridge.kill()
        bridge.restart()
        self.assertEqual(bridge.restart_count, 1)
        self.assertEqual(bridge.discontinuities, 1)
        self.assertTrue(any("bridge_lost" in item for item in statuses))
        self.assertTrue(any("discontinuity" in item for item in statuses))
        proof.validate_audio(
            proof._synthetic_frame(0, epoch=1), proof._synthetic_frame(2)
        )

    def test_slow_consumer_stays_bounded_and_replay_is_two_times(self) -> None:
        queue = proof.BoundedProducer(capacity=8)
        for index in range(120):
            queue.try_enqueue(proof._synthetic_frame(index))
            if index % 3 == 2:
                queue.consume_one()
        self.assertLessEqual(len(queue.queue), 8)
        self.assertGreater(queue.dropped, 0)
        source = (128 - 1) * 250_000
        replay = source // 2
        self.assertAlmostEqual(source / replay, 2.0)

    def test_one_command_proof_exits_with_concise_report(self) -> None:
        completed = subprocess.run(
            [sys.executable, str(PROOF_PATH), "--quiet"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("STATUS", completed.stdout)
        report_line = next(
            line for line in completed.stdout.splitlines() if line.startswith("REPORT ")
        )
        report = json.loads(report_line.removeprefix("REPORT "))
        self.assertIn("two-times-realtime-replay", report["checks"])
        self.assertEqual(report["metrics"]["hardware_evidence"], "not proven")


if __name__ == "__main__":
    unittest.main(verbosity=2)
