"""Focused contracts for the version 1 native live-bridge envelope.

These checks exercise the wire boundary only: framing, strict decoding, and
message validation.  Lifecycle and queueing belong to
``tests/test_native_bridge.py``; the frozen document text belongs to
``tests/test_native_contracts.py``.
"""

from __future__ import annotations

import ast
import base64
import importlib
import json
import struct
import unittest
from pathlib import Path

import numpy as np

from scarecrow.native_protocol import (
    MAX_MESSAGE_BYTES,
    PROTOCOL_NAME,
    TIMESTAMP_TOLERANCE_NS,
    AudioFrame,
    FrameAlignment,
    MessageDecoder,
    PCMDescription,
    ProtocolError,
    build_hello_ack,
    build_status,
    decode_audio_frame,
    decode_message,
    encode_audio_frame,
    encode_message,
    validate_control,
    validate_hello,
    validate_status,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "native"
SESSION_ID = "2026-08-21_15-04-05"


def _pcm(frame_samples: int = 4) -> PCMDescription:
    return PCMDescription(frame_samples=frame_samples)


def _hello(**overrides: object) -> dict:
    message = {
        "kind": "control",
        "type": "hello",
        "protocol": PROTOCOL_NAME,
        "protocol_version": 1,
        "min_version": 1,
        "max_version": 1,
        "session_id": SESSION_ID,
        "request_id": 0,
        "pcm": _pcm().to_json(),
    }
    message.update(overrides)
    return message


def _frame(
    sequence: int,
    *,
    epoch: int = 0,
    timestamp_ns: int = 1_000_000_000,
    sample_count: int = 4,
    **overrides: object,
) -> dict:
    pcm = np.arange(sample_count, dtype="<i2").tobytes()
    encoded = base64.b64encode(pcm).decode("ascii")
    message = {
        "kind": "audio_frame",
        "protocol_version": 1,
        "session_id": SESSION_ID,
        "epoch": epoch,
        "sequence": sequence,
        "timestamp_ns": timestamp_ns,
        "sample_rate": 16_000,
        "sample_count": sample_count,
        "near_b64": encoded,
        "far_b64": encoded,
    }
    message.update(overrides)
    return message


def _decoded(sequence: int, **kwargs: object) -> AudioFrame:
    return decode_audio_frame(
        _frame(sequence, **kwargs), session_id=SESSION_ID, pcm=_pcm()
    )


class ModuleBoundaryTests(unittest.TestCase):
    def test_module_has_no_hardware_imports(self) -> None:
        """The envelope must be importable on a machine with no audio stack."""
        source = (ROOT / "scarecrow" / "native_protocol.py").read_text()
        imported: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        for forbidden in (
            "sounddevice",
            "soundfile",
            "audio_tap",
            "webrtc_audio_processing",
        ):
            self.assertNotIn(forbidden, imported)

    def test_import_is_side_effect_free(self) -> None:
        module = importlib.import_module("scarecrow.native_protocol")
        self.assertEqual(module.PROTOCOL_VERSION, 1)


class FramingTests(unittest.TestCase):
    def test_roundtrip_preserves_message(self) -> None:
        message = _hello()
        wire = encode_message(message)
        (declared,) = struct.unpack(">I", wire[:4])
        self.assertEqual(declared, len(wire) - 4)
        self.assertEqual(decode_message(wire[4:]), message)

    def test_decoder_reassembles_across_arbitrary_splits(self) -> None:
        """A pipe read can split inside the length prefix, not just the body."""
        wire = encode_message(_hello()) + encode_message(_frame(0))
        decoder = MessageDecoder()
        seen: list[dict] = []
        for index in range(len(wire)):
            seen.extend(decoder.feed(wire[index : index + 1]))
        self.assertEqual([message["type"] for message in seen[:1]], ["hello"])
        self.assertEqual(len(seen), 2)
        self.assertEqual(decoder.pending_bytes, 0)

    def test_decoder_rejects_zero_length(self) -> None:
        decoder = MessageDecoder()
        with self.assertRaises(ProtocolError) as caught:
            decoder.feed(struct.pack(">I", 0))
        self.assertEqual(caught.exception.code, "malformed_frame")

    def test_oversized_length_is_rejected_from_the_prefix_alone(self) -> None:
        """The point of a length prefix: refuse the size before buffering it."""
        decoder = MessageDecoder()
        with self.assertRaises(ProtocolError) as caught:
            decoder.feed(struct.pack(">I", MAX_MESSAGE_BYTES + 1))
        self.assertEqual(caught.exception.code, "malformed_frame")
        self.assertEqual(decoder.pending_bytes, 0)

    def test_duplicate_keys_are_rejected(self) -> None:
        """Last-wins duplicate handling would let a second sequence through."""
        payload = b'{"kind":"control","sequence":1,"sequence":2}'
        with self.assertRaises(ProtocolError) as caught:
            decode_message(payload)
        self.assertEqual(caught.exception.code, "malformed_frame")

    def test_invalid_utf8_and_non_object_are_rejected(self) -> None:
        with self.assertRaises(ProtocolError):
            decode_message(b'{"kind":"\xff\xfe"}')
        with self.assertRaises(ProtocolError):
            decode_message(b"[1,2,3]")

    def test_encode_refuses_non_finite_numbers(self) -> None:
        """NaN is not JSON; emitting it would produce a frame no reader accepts."""
        with self.assertRaises(ValueError):
            encode_message({"kind": "status", "elapsed": float("nan")})


class HandshakeTests(unittest.TestCase):
    def test_hello_selects_a_supported_version(self) -> None:
        hello = validate_hello(_hello(min_version=1, max_version=3))
        self.assertEqual(hello.protocol_version, 1)
        ack = build_hello_ack(hello, queue_capacity=64)
        self.assertEqual(ack["type"], "hello_ack")
        self.assertEqual(ack["session_id"], SESSION_ID)
        self.assertEqual(ack["queue_capacity"], 64)

    def test_no_version_overlap_is_unsupported_version_not_malformed(self) -> None:
        """A well-formed message from a too-new peer is a different failure."""
        with self.assertRaises(ProtocolError) as caught:
            validate_hello(_hello(min_version=2, max_version=5))
        self.assertEqual(caught.exception.code, "unsupported_version")

    def test_wrong_protocol_name_is_malformed(self) -> None:
        with self.assertRaises(ProtocolError) as caught:
            validate_hello(_hello(protocol="something.else"))
        self.assertEqual(caught.exception.code, "malformed_frame")

    def test_pcm_description_rejects_unsupported_shapes(self) -> None:
        for override in (
            {
                "encoding": "f32le",
                "sample_rate": 16_000,
                "channels": 1,
                "frame_samples": 4,
            },
            {
                "encoding": "s16le",
                "sample_rate": 16_000,
                "channels": 2,
                "frame_samples": 4,
            },
            {
                "encoding": "s16le",
                "sample_rate": 16_000,
                "channels": 1,
                "frame_samples": 0,
            },
        ):
            with self.subTest(override=override), self.assertRaises(ProtocolError):
                validate_hello(_hello(pcm=override))

    def test_frame_samples_beyond_twenty_milliseconds_is_rejected(self) -> None:
        with self.assertRaises(ProtocolError) as caught:
            validate_hello(
                _hello(
                    pcm={
                        "encoding": "s16le",
                        "sample_rate": 16_000,
                        "channels": 1,
                        "frame_samples": 321,
                    }
                )
            )
        self.assertEqual(caught.exception.code, "malformed_frame")

    def test_control_requires_matching_session_and_version(self) -> None:
        control = validate_control(
            {
                "kind": "control",
                "type": "start",
                "protocol_version": 1,
                "session_id": SESSION_ID,
                "request_id": 1,
            },
            session_id=SESSION_ID,
        )
        self.assertEqual(control.type, "start")
        with self.assertRaises(ProtocolError):
            validate_control(
                {
                    "kind": "control",
                    "type": "start",
                    "protocol_version": 1,
                    "session_id": "other",
                    "request_id": 1,
                },
                session_id=SESSION_ID,
            )
        with self.assertRaises(ProtocolError) as caught:
            validate_control(
                {
                    "kind": "control",
                    "type": "start",
                    "protocol_version": 2,
                    "session_id": SESSION_ID,
                    "request_id": 1,
                },
                session_id=SESSION_ID,
            )
        self.assertEqual(caught.exception.code, "unsupported_version")


class AudioFrameTests(unittest.TestCase):
    def test_roundtrip_preserves_pcm(self) -> None:
        original = _decoded(0)
        rebuilt = decode_audio_frame(
            encode_audio_frame(original, session_id=SESSION_ID),
            session_id=SESSION_ID,
            pcm=_pcm(),
        )
        np.testing.assert_array_equal(rebuilt.near, original.near)
        np.testing.assert_array_equal(rebuilt.far, original.far)

    def test_a_frame_with_one_source_is_malformed_not_degraded(self) -> None:
        """The contract has no near-without-far representation, by design."""
        message = _frame(0)
        del message["far_b64"]
        with self.assertRaises(ProtocolError) as caught:
            decode_audio_frame(message, session_id=SESSION_ID, pcm=_pcm())
        self.assertEqual(caught.exception.code, "malformed_frame")
        self.assertIn("far_b64", caught.exception.text)

    def test_payload_length_must_match_sample_count(self) -> None:
        short = base64.b64encode(b"\x00\x01").decode("ascii")
        with self.assertRaises(ProtocolError):
            decode_audio_frame(
                _frame(0, far_b64=short), session_id=SESSION_ID, pcm=_pcm()
            )

    def test_rejects_wrong_session_rate_and_oversized_frame(self) -> None:
        cases = [
            _frame(0, session_id="2026-01-01_00-00-00"),
            _frame(0, sample_rate=48_000),
            _frame(0, sample_count=0),
        ]
        for message in cases:
            with self.subTest(message=message), self.assertRaises(ProtocolError):
                decode_audio_frame(message, session_id=SESSION_ID, pcm=_pcm())

    def test_rejects_non_integer_and_negative_counters(self) -> None:
        for override in ({"sequence": -1}, {"epoch": "0"}, {"timestamp_ns": 1.5}):
            message = _frame(0)
            message.update(override)
            with self.subTest(override=override), self.assertRaises(ProtocolError):
                decode_audio_frame(message, session_id=SESSION_ID, pcm=_pcm())

    def test_rejects_non_base64_payload(self) -> None:
        with self.assertRaises(ProtocolError):
            decode_audio_frame(
                _frame(0, near_b64="not base64!"), session_id=SESSION_ID, pcm=_pcm()
            )


class FrameAlignmentTests(unittest.TestCase):
    def _advance(self, alignment: FrameAlignment, count: int) -> list[object]:
        results = []
        timestamp = 1_000_000_000
        for sequence in range(count):
            frame = _decoded(sequence, timestamp_ns=timestamp)
            results.append(alignment.accept(frame))
            timestamp = frame.next_timestamp_ns
        return results

    def test_contiguous_frames_report_no_discontinuity(self) -> None:
        alignment = FrameAlignment()
        self.assertEqual(self._advance(alignment, 4), [None] * 4)
        self.assertEqual(alignment.discontinuities, 0)

    def test_forward_gap_is_a_discontinuity(self) -> None:
        alignment = FrameAlignment()
        self._advance(alignment, 1)
        break_ = alignment.accept(_decoded(4, timestamp_ns=2_000_000_000))
        self.assertIsNotNone(break_)
        assert break_ is not None
        self.assertEqual(break_.reason, "sequence_gap")
        self.assertEqual((break_.previous_sequence, break_.next_sequence), (0, 4))
        self.assertEqual(alignment.discontinuities, 1)

    def test_duplicate_and_regressing_sequences_are_hard_errors(self) -> None:
        """Unlike a gap, these mean the producer's own bookkeeping is wrong."""
        alignment = FrameAlignment()
        self._advance(alignment, 3)
        for sequence in (2, 1):
            with (
                self.subTest(sequence=sequence),
                self.assertRaises(ProtocolError) as caught,
            ):
                alignment.accept(_decoded(sequence, timestamp_ns=1_000_000_500))
            self.assertEqual(caught.exception.code, "sequence_regression")

    def test_timestamp_skew_beyond_tolerance_is_rejected(self) -> None:
        alignment = FrameAlignment()
        first = _decoded(0)
        alignment.accept(first)
        inside = _decoded(
            1, timestamp_ns=first.next_timestamp_ns + TIMESTAMP_TOLERANCE_NS
        )
        self.assertIsNone(alignment.accept(inside))
        outside = _decoded(
            2, timestamp_ns=inside.next_timestamp_ns + TIMESTAMP_TOLERANCE_NS + 1
        )
        with self.assertRaises(ProtocolError) as caught:
            alignment.accept(outside)
        self.assertEqual(caught.exception.code, "timestamp_skew")

    def test_new_epoch_must_start_at_sequence_zero(self) -> None:
        alignment = FrameAlignment()
        self._advance(alignment, 2)
        with self.assertRaises(ProtocolError):
            alignment.accept(_decoded(7, epoch=1, timestamp_ns=5_000_000_000))
        break_ = alignment.accept(_decoded(0, epoch=1, timestamp_ns=5_000_000_000))
        self.assertIsNotNone(break_)
        assert break_ is not None
        self.assertEqual(break_.reason, "epoch_change")

    def test_resynchronise_suppresses_a_second_report_for_one_cause(self) -> None:
        """After an already-surfaced break, the gap must not be rediscovered."""
        alignment = FrameAlignment()
        self._advance(alignment, 2)
        alignment.resynchronise()
        self.assertIsNone(alignment.accept(_decoded(9, timestamp_ns=9_000_000_000)))
        self.assertEqual(alignment.discontinuities, 0)
        self.assertIsNone(alignment.accept(_decoded(10, timestamp_ns=9_000_250_000)))


class StatusTests(unittest.TestCase):
    def test_build_status_enforces_required_fields(self) -> None:
        with self.assertRaises(ValueError):
            build_status("queue_overflow", session_id=SESSION_ID, timestamp_ns=1)
        status = build_status(
            "queue_overflow",
            session_id=SESSION_ID,
            timestamp_ns=1,
            dropped_frames=2,
            first_sequence=1,
            last_sequence=2,
        )
        self.assertEqual(validate_status(status, session_id=SESSION_ID), status)

    def test_unknown_status_type_and_error_code_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            build_status("nonsense", session_id=SESSION_ID, timestamp_ns=1)
        with self.assertRaises(ValueError):
            build_status(
                "error",
                session_id=SESSION_ID,
                timestamp_ns=1,
                code="not_a_code",
                text="x",
                recoverable=False,
            )
        with self.assertRaises(ProtocolError):
            validate_status(
                {
                    "kind": "status",
                    "type": "invented",
                    "protocol_version": 1,
                    "session_id": SESSION_ID,
                    "timestamp_ns": 1,
                },
                session_id=SESSION_ID,
            )

    def test_every_documented_status_type_has_a_required_field_list(self) -> None:
        """Guards against a status being added to one table and not the other."""
        from scarecrow.native_protocol import _STATUS_REQUIRED_FIELDS, STATUS_TYPES

        self.assertEqual(set(_STATUS_REQUIRED_FIELDS), set(STATUS_TYPES))


class GoldenFixtureTests(unittest.TestCase):
    """The M1 fixtures are the cross-language contract; M5 must accept them."""

    def _fixture_messages(self) -> list[dict]:
        path = FIXTURES / "live_bridge_frames.jsonl"
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_every_golden_message_validates(self) -> None:
        pcm: PCMDescription | None = None
        for index, message in enumerate(self._fixture_messages()):
            with self.subTest(index=index, kind=message.get("kind")):
                if message.get("type") == "hello":
                    pcm = validate_hello(message).pcm
                elif message["kind"] == "control":
                    validate_control(message, session_id=SESSION_ID)
                elif message["kind"] == "status":
                    validate_status(message, session_id=SESSION_ID)
                else:
                    self.assertIsNotNone(pcm, "hello must precede audio")
                    assert pcm is not None
                    decode_audio_frame(message, session_id=SESSION_ID, pcm=pcm)

    def test_golden_messages_survive_a_framing_roundtrip(self) -> None:
        messages = self._fixture_messages()
        wire = b"".join(encode_message(message) for message in messages)
        decoder = MessageDecoder()
        self.assertEqual(decoder.feed(wire), messages)


if __name__ == "__main__":  # pragma: no cover - direct invocation
    unittest.main()
