"""Executable checks for the frozen native session and bridge contracts.

These checks intentionally validate the wire/on-disk boundary without importing
CoreAudio, sounddevice, Swift, or a bridge runtime.  They are the M1 proof
gate; implementation tests belong to later milestones.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "native"
SESSION_ID = "2026-08-21_15-04-05"


def _read_jsonl(name: str) -> list[dict]:
    path = FIXTURES / name
    records: list[dict] = []
    for line_number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), 1
    ):
        if not line.strip():
            raise AssertionError(f"{path}:{line_number}: blank JSONL line")
        records.append(json.loads(line))
    return records


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate field: {key}")
        result[key] = value
    return result


def _validate_frame(message: dict, *, previous: dict | None = None) -> None:
    """Validate the deterministic v1 audio envelope used by later runtimes."""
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
    missing = required - message.keys()
    if missing:
        raise ValueError(f"missing frame fields: {sorted(missing)}")
    if message["kind"] != "audio_frame":
        raise ValueError("not an audio frame")
    if message["protocol_version"] != 1:
        raise ValueError("unsupported protocol version")
    if message["session_id"] != SESSION_ID:
        raise ValueError("wrong session")
    if message["sample_rate"] != 16000 or message["sample_count"] <= 0:
        raise ValueError("unsupported PCM description")
    if message["sample_count"] > 320:
        raise ValueError("frame exceeds 20 ms")
    if message["epoch"] < 0 or message["sequence"] < 0:
        raise ValueError("negative epoch/sequence")
    if not isinstance(message["timestamp_ns"], int) or message["timestamp_ns"] < 0:
        raise ValueError("invalid monotonic timestamp")
    try:
        near = base64.b64decode(message["near_b64"], validate=True)
        far = base64.b64decode(message["far_b64"], validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid PCM base64") from exc
    expected_bytes = message["sample_count"] * 2
    if len(near) != expected_bytes or len(far) != expected_bytes:
        raise ValueError("near/far payload length mismatch")
    if previous is None or message["epoch"] != previous["epoch"]:
        if message["sequence"] != 0:
            raise ValueError("new epoch must start at sequence zero")
        return
    if message["sequence"] <= previous["sequence"]:
        raise ValueError("sequence regression or duplicate")
    expected_timestamp = previous["timestamp_ns"] + round(
        previous["sample_count"] * 1_000_000_000 / previous["sample_rate"]
    )
    if abs(message["timestamp_ns"] - expected_timestamp) > 125_000:
        raise ValueError("timestamp skew")


class NativeContractTests(TestCase):
    def test_session_start_is_first_and_has_permissions_and_pcm(self) -> None:
        events = _read_jsonl("session_start.jsonl")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["type"], "session_start")
        self.assertEqual(event["schema_version"], 1)
        self.assertEqual(event["session_id"], SESSION_ID)
        self.assertRegex(event["session_id"], r"^\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d$")
        self.assertEqual(
            event["pcm"],
            {"encoding": "s16le", "sample_rate": 16000, "channels": 1},
        )
        self.assertEqual(event["active_phase"], "recording")
        self.assertEqual(event["owner"], "native.session.writer")

    def test_session_metrics_is_terminal_and_complete(self) -> None:
        events = _read_jsonl("session_metrics.jsonl")
        self.assertEqual(len(events), 1)
        metrics = events[-1]
        self.assertEqual(metrics["type"], "session_metrics")
        for field in (
            "terminal",
            "audio_closed",
            "clean_close",
            "elapsed",
            "word_count",
            "near_samples",
            "far_samples",
            "dropped_frames",
            "discontinuities",
        ):
            self.assertIn(field, metrics)
        self.assertTrue(metrics["terminal"])
        self.assertTrue(metrics["audio_closed"])

    def test_bridge_fixture_has_framed_pair_control_status_and_recovery(self) -> None:
        messages = _read_jsonl("live_bridge_frames.jsonl")
        controls = [m for m in messages if m.get("kind") == "control"]
        statuses = [m for m in messages if m.get("kind") == "status"]
        frames = [m for m in messages if m.get("kind") == "audio_frame"]
        self.assertGreaterEqual(len(controls), 4)
        self.assertGreaterEqual(len(statuses), 5)
        self.assertGreaterEqual(len(frames), 2)
        self.assertEqual(controls[0]["type"], "hello")
        self.assertIn("start", {m["type"] for m in controls})
        self.assertIn("shutdown", {m["type"] for m in controls})
        self.assertIn("ready", {m["type"] for m in statuses})
        self.assertIn("segment_boundary", {m["type"] for m in statuses})
        self.assertIn("discontinuity", {m["type"] for m in statuses})
        for frame in frames:
            _validate_frame(frame)
        self.assertTrue(
            any(m.get("aec_reset") and m.get("vad_reset") for m in statuses)
        )

    def test_malformed_frames_are_rejected(self) -> None:
        frame = _read_jsonl("live_bridge_frames.jsonl")[3]
        for field in ("near_b64", "far_b64"):
            malformed = dict(frame)
            malformed[field] = "not-base64!"
            with self.assertRaises(ValueError):
                _validate_frame(malformed)
        malformed = dict(frame)
        malformed["sample_count"] = 5
        with self.assertRaises(ValueError):
            _validate_frame(malformed)

    def test_unsupported_version_and_timestamp_sequence_skew_are_rejected(self) -> None:
        frame = _read_jsonl("live_bridge_frames.jsonl")[3]
        unsupported = dict(frame)
        unsupported["protocol_version"] = 99
        with self.assertRaisesRegex(ValueError, "unsupported"):
            _validate_frame(unsupported)
        regressed = dict(frame)
        regressed["sequence"] = 0
        with self.assertRaisesRegex(ValueError, "sequence"):
            _validate_frame(regressed, previous=frame)
        skewed = dict(frame)
        skewed["sequence"] = 1
        skewed["timestamp_ns"] = frame["timestamp_ns"] + 1_000_000
        with self.assertRaisesRegex(ValueError, "timestamp"):
            _validate_frame(skewed, previous=frame)

    def test_new_epoch_requires_zero_and_does_not_pair_across_discontinuity(
        self,
    ) -> None:
        frame = _read_jsonl("live_bridge_frames.jsonl")[3]
        next_epoch = dict(frame, epoch=1, sequence=0, timestamp_ns=42)
        _validate_frame(next_epoch, previous=frame)
        bad_epoch = dict(next_epoch, sequence=1)
        with self.assertRaisesRegex(ValueError, "sequence zero"):
            _validate_frame(bad_epoch, previous=frame)

    def test_invariant_owner_and_check_map_is_complete(self) -> None:
        invariants = (ROOT / "INVARIANTS.md").read_text(encoding="utf-8")
        docs = (ROOT / "docs/native/session-contract.md").read_text(encoding="utf-8")
        expected = {
            "INV-1": "test_shutdown_order_and_durable_close",
            "INV-2": "test_single_writer_ownership",
            "INV-3": "test_shutdown_order_and_durable_close",
            "INV-4": "test_start_failure_is_transactional",
            "INV-5": "test_active_phase_and_cleanup_protection",
            "INV-6": "test_drop_and_failure_visibility",
            "INV-9": "test_single_tap_and_no_second_rendezvous",
        }
        for invariant, check in expected.items():
            self.assertIn(invariant, invariants)
            self.assertIn(check, invariants)
            self.assertIn(invariant, docs)

    def test_single_writer_ownership(self) -> None:
        docs = (ROOT / "docs/native/session-contract.md").read_text(encoding="utf-8")
        self.assertIn("sole owner and closer", docs)
        self.assertIn("one writer thread/actor per WAV handle", docs)
        self.assertIn("MUST NOT open a session file for writing", docs)

    def test_shutdown_order_and_durable_close(self) -> None:
        docs = (ROOT / "docs/native/session-contract.md").read_text(encoding="utf-8")
        order = [
            "stop accepting new frames",
            "Disable the tap/aggregate callback",
            "Drain the bounded writer queue",
            "durably close each WAV",
            "Send bridge `stop`",
            "append terminal `session_metrics`",
        ]
        positions = [docs.index(text) for text in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("audio callback", docs)
        self.assertIn("never perform disk I/O", docs)

    def test_start_failure_is_transactional(self) -> None:
        docs = (ROOT / "docs/native/session-contract.md").read_text(encoding="utf-8")
        self.assertIn("Start is transactional", docs)
        self.assertIn("close only resources opened by this attempt", docs)
        self.assertIn("preserve already-good sessions", docs)

    def test_active_phase_and_cleanup_protection(self) -> None:
        docs = (ROOT / "docs/native/session-contract.md").read_text(encoding="utf-8")
        self.assertRegex(
            " ".join(docs.split()),
            r"recording.*draining.*closing.*compress.*diarize.*summarize.*review.*complete",
        )
        self.assertIn("live PID protects the directory from cleanup", docs)
        self.assertIn("retained through post-processing", docs)

    def test_drop_and_failure_visibility(self) -> None:
        docs = (ROOT / "docs/native/live-bridge-protocol.md").read_text(
            encoding="utf-8"
        )
        for code in (
            "queue_overflow",
            "writer_failure",
            "bridge_lost",
            "heartbeat_timeout",
        ):
            self.assertIn(code, docs)
        self.assertIn("hide drops/discontinuities", docs)
        self.assertIn("user-visible", docs)

    def test_single_tap_and_no_second_rendezvous(self) -> None:
        session = (ROOT / "docs/native/session-contract.md").read_text(encoding="utf-8")
        bridge = (ROOT / "docs/native/live-bridge-protocol.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("exactly one JSONL writer", session)
        self.assertIn("one aggregate and one Process Tap per session", session)
        self.assertIn("no socket, lock file, watch directory", bridge)
        self.assertIn("must not open a device or create a tap", bridge)

    def test_runner_manifest_includes_focused_file(self) -> None:
        runner = (ROOT / "scripts/run_test_suite.sh").read_text(encoding="utf-8")
        self.assertIn("tests/test_native_contracts.py", runner)

    def test_no_second_filesystem_rendezvous_or_hardware_import_contract(self) -> None:
        bridge = (ROOT / "docs/native/live-bridge-protocol.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("There is no socket, lock file, watch directory", bridge)
        self.assertIn("hardware-free processing boundary must not", bridge)
        self.assertIn("must not open a device or create a tap", bridge)


if __name__ == "__main__":
    import unittest

    unittest.main()
