"""Focused contracts for the native live bridge (M5), versions 1 and 2.

Lifecycle, one-client ownership, bounded delivery, discontinuity recovery, and
shutdown ordering.  Envelope validation lives in
``tests/test_native_protocol.py``.
"""

from __future__ import annotations

import ast
import base64
import io
import threading
import time
import unittest
from pathlib import Path

import numpy as np
from speech_stack import client

from scarecrow.native_bridge import (
    UNATTACHED_SESSION_ID,
    BoundedFrameQueue,
    BridgeServer,
    BridgeState,
    LiveBridge,
)
from scarecrow.native_protocol import (
    MAX_SUPPORTED_VERSION,
    MIN_SUPPORTED_VERSION,
    PROTOCOL_NAME,
    MessageDecoder,
    PCMDescription,
    decode_audio_frame,
    encode_message,
    validate_status,
)

ROOT = Path(__file__).resolve().parents[1]
SESSION_ID = "2026-08-21_15-04-05"
FRAME_SAMPLES = 160


class FakeClock:
    """Monotonic-nanosecond clock that only advances when a test says so."""

    def __init__(self, start_ns: int = 1_000_000_000) -> None:
        self.now_ns = start_ns

    def __call__(self) -> int:
        self.now_ns += 1_000
        return self.now_ns


def hello_message(**overrides: object) -> dict:
    message = {
        "kind": "control",
        "type": "hello",
        "protocol": PROTOCOL_NAME,
        "protocol_version": 1,
        "min_version": 1,
        "max_version": 1,
        "session_id": SESSION_ID,
        "request_id": 0,
        "pcm": PCMDescription(frame_samples=FRAME_SAMPLES).to_json(),
    }
    message.update(overrides)
    return message


def control_message(control_type: str, request_id: int, **overrides: object) -> dict:
    message = {
        "kind": "control",
        "type": control_type,
        "protocol_version": 1,
        "session_id": SESSION_ID,
        "request_id": request_id,
    }
    message.update(overrides)
    return message


def audio_message(
    sequence: int,
    *,
    epoch: int = 0,
    amplitude: int = 1000,
    sample_count: int = FRAME_SAMPLES,
    **overrides: object,
) -> dict:
    """One paired frame whose timestamp is derived from its sequence."""
    near = np.full(sample_count, amplitude, dtype="<i2").tobytes()
    far = np.zeros(sample_count, dtype="<i2").tobytes()
    duration_ns = round(sample_count * 1_000_000_000 / 16_000)
    message = {
        "kind": "audio_frame",
        "protocol_version": 1,
        "session_id": SESSION_ID,
        "epoch": epoch,
        "sequence": sequence,
        "timestamp_ns": 1_000_000_000 + sequence * duration_ns,
        "sample_rate": 16_000,
        "sample_count": sample_count,
        "near_b64": base64.b64encode(near).decode("ascii"),
        "far_b64": base64.b64encode(far).decode("ascii"),
    }
    message.update(overrides)
    return message


def attach(bridge: LiveBridge, *, start: bool = True, version: int = 1) -> list[dict]:
    """Attach a client that offers ``1..version`` and speaks what it negotiated.

    The default stays v1 because most of this file is about lifecycle rather
    than versioning, and because a bridge that quietly stopped serving v1 the
    day the maximum moved is the regression this parameter exists to expose.
    """
    bridge.handle_message(
        hello_message(protocol_version=version, min_version=1, max_version=version)
    )
    if start:
        bridge.handle_message(control_message("start", 1, protocol_version=version))
    return bridge.pending_statuses()


def statuses_of(messages: list[dict], status_type: str) -> list[dict]:
    return [
        message
        for message in messages
        if message.get("kind") == "status" and message.get("type") == status_type
    ]


class PacedStream:
    """stdin that yields one message per ``read`` with a pause between.

    ``io.BytesIO`` hands over everything and then EOFs, so ``serve`` returns
    before the heartbeat thread has ticked even once -- a server test written
    against it silently covers a single-threaded run no matter how short the
    heartbeat interval is set.
    """

    def __init__(self, messages: list[dict], *, delay: float = 0.03) -> None:
        self._chunks = [encode_message(message) for message in messages]
        self._delay = delay

    def read(self, size: int = -1) -> bytes:
        time.sleep(self._delay)
        return self._chunks.pop(0) if self._chunks else b""


class RecordingTransform:
    """A pass-through frame transform that counts its own resets."""

    def __init__(self) -> None:
        self.calls = 0
        self.resets = 0

    def __call__(self, near: np.ndarray, far: np.ndarray) -> np.ndarray:
        self.calls += 1
        return near

    def reset(self) -> None:
        self.resets += 1


class ModuleBoundaryTests(unittest.TestCase):
    def test_bridge_never_imports_audio_hardware(self) -> None:
        """INV-9 and the protocol's ownership rules: the bridge owns no device."""
        source = (ROOT / "scarecrow" / "native_bridge.py").read_text()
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
            "scarecrow.audio_tap",
        ):
            self.assertNotIn(forbidden, imported)

    def test_bridge_never_writes_a_session_file(self) -> None:
        """The native process owns session files; the bridge owns only pipes."""
        source = (ROOT / "scarecrow" / "native_bridge.py").read_text()
        for forbidden in ("open(", "Path(", "os.mkdir", "makedirs", ".active"):
            self.assertNotIn(forbidden, source)


class HandshakeTests(unittest.TestCase):
    def test_hello_produces_ack_then_ready(self) -> None:
        bridge = LiveBridge(clock=FakeClock())
        bridge.handle_message(hello_message())
        emitted = bridge.pending_statuses()
        self.assertEqual(emitted[0]["type"], "hello_ack")
        self.assertEqual(emitted[1]["type"], "ready")
        self.assertEqual(emitted[1]["queue_capacity"], 64)
        self.assertEqual(bridge.state, BridgeState.READY)
        self.assertEqual(bridge.session_id, SESSION_ID)

    def test_second_client_is_refused_and_the_first_keeps_the_session(self) -> None:
        """One-client ownership: a second attach must not steal the session."""
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge, start=False)
        bridge.handle_message(hello_message(session_id="2030-01-01_00-00-00"))
        errors = statuses_of(bridge.pending_statuses(), "error")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "busy")
        self.assertTrue(errors[0]["recoverable"])
        self.assertEqual(bridge.session_id, SESSION_ID)

    def test_control_or_audio_before_hello_is_malformed(self) -> None:
        for message in (control_message("start", 1), audio_message(0)):
            with self.subTest(kind=message["kind"]):
                bridge = LiveBridge(clock=FakeClock())
                bridge.handle_message(message)
                errors = statuses_of(bridge.pending_statuses(), "error")
                self.assertEqual(errors[0]["code"], "malformed_frame")

    def test_stale_version_in_hello_is_reported_as_unsupported_version(self) -> None:
        bridge = LiveBridge(clock=FakeClock())
        bridge.handle_message(hello_message(min_version=7, max_version=9))
        errors = statuses_of(bridge.pending_statuses(), "error")
        self.assertEqual(errors[0]["code"], "unsupported_version")
        self.assertFalse(errors[0]["recoverable"])
        self.assertEqual(bridge.state, BridgeState.STOPPING)

    def test_a_pre_handshake_error_still_lets_the_client_attach(self) -> None:
        """A recoverable error must not consume the client's only retry.

        Naming the unattached session in the error status is right; *recording*
        it as the session is not -- the next hello would then lose a race
        against a session that never existed, and the process would stay alive
        and permanently unattachable.
        """
        bridge = LiveBridge(clock=FakeClock())
        bridge.handle_message(control_message("start", 1))
        errors = statuses_of(bridge.pending_statuses(), "error")
        self.assertEqual(errors[0]["code"], "malformed_frame")
        self.assertIsNone(bridge.session_id)

        bridge.handle_message(hello_message())
        emitted = bridge.pending_statuses()
        self.assertEqual(statuses_of(emitted, "error"), [])
        self.assertEqual(len(statuses_of(emitted, "ready")), 1)
        self.assertEqual(bridge.session_id, SESSION_ID)


class PreHandshakeStampTests(unittest.TestCase):
    """What a status carries when there is no negotiated version to carry.

    Settled in ``docs/native/live-bridge-protocol.md``: a status emitted before
    negotiation is stamped ``MIN_SUPPORTED_VERSION``, because the peer that
    cannot read a newer frame is a build already shipped while the peer that
    must accept an older one is a future build of ours.  The choice is unsound
    without the two obligations these tests hold -- the stamp is the floor
    rather than whatever this build prefers, and the frame keeps a shape an old
    parser can read.
    """

    #: The exact keys a shipped v1 parser expects on a pre-handshake status,
    #: written out rather than derived from ``_STATUS_REQUIRED_FIELDS``.  Both
    #: the builder and the validator read that table, so a test consulting it
    #: would agree with any change made to it -- including the one this
    #: obligation forbids.  Frozen here, an added field fails the assertion.
    V1_PRE_HANDSHAKE_KEYS = frozenset(
        {
            "kind",
            "type",
            "protocol_version",
            "session_id",
            "timestamp_ns",
            "code",
            "text",
            "recoverable",
        }
    )

    def pre_handshake_errors(self) -> list[tuple[str, dict]]:
        """Every status the bridge can emit before a session has been named."""
        cases: list[tuple[str, dict]] = []
        for label, message in (
            ("control before hello", control_message("start", 1)),
            ("audio before hello", audio_message(0)),
            ("no shared version", hello_message(min_version=7, max_version=9)),
        ):
            bridge = LiveBridge(clock=FakeClock())
            bridge.handle_message(message)
            errors = statuses_of(bridge.pending_statuses(), "error")
            self.assertEqual(len(errors), 1, label)
            cases.append((label, errors[0]))
        return cases

    def test_the_floor_and_the_ceiling_still_differ(self) -> None:
        """Without this the stamp tests below could pass on a one-version build.

        Not a claim that they must always differ: when v1 is eventually dropped
        they will not.  This failing is the signal to re-check that the stamp
        tests still discriminate, rather than to quietly keep trusting them.
        """
        self.assertLess(MIN_SUPPORTED_VERSION, MAX_SUPPORTED_VERSION)

    def test_a_pre_handshake_status_is_stamped_at_the_floor_not_the_ceiling(
        self,
    ) -> None:
        for label, error in self.pre_handshake_errors():
            with self.subTest(case=label):
                self.assertEqual(error["protocol_version"], MIN_SUPPORTED_VERSION)
                self.assertEqual(error["session_id"], UNATTACHED_SESSION_ID)

    def test_a_pre_handshake_status_keeps_the_shape_a_v1_parser_expects(self) -> None:
        for label, error in self.pre_handshake_errors():
            with self.subTest(case=label):
                self.assertEqual(set(error), set(self.V1_PRE_HANDSHAKE_KEYS))
                # Corroboration, not the check: ``validate_status`` shares the
                # required-field table with the builder, so it accepts an extra
                # field the frozen key set above is what actually catches.
                validate_status(
                    error,
                    session_id=UNATTACHED_SESSION_ID,
                    protocol_version=MIN_SUPPORTED_VERSION,
                )

    def test_nothing_but_an_error_can_be_emitted_before_a_session_exists(self) -> None:
        """The floor stamp only covers the one shape it was chosen for.

        Every pre-handshake status is an ``error`` because :meth:`_emit` refuses
        to run without a session id, which makes the fixed field set a property
        of the bridge rather than a convention.  Relaxing that guard would put a
        status with some other field set on the wire under the same stamp.
        """
        bridge = LiveBridge(clock=FakeClock())
        with self.assertRaises(RuntimeError):
            bridge._emit("ready", queue_capacity=1, queue_depth=0, dropped_frames=0)
        self.assertEqual(bridge.pending_statuses(), [])

    def test_a_refused_second_hello_answers_at_the_negotiated_version(self) -> None:
        """``busy`` is the one refusal that reaches an already-negotiated peer.

        The floor rule is about a peer holding no negotiated version.  Over a
        stdio pair there is only ever one peer, so a second hello comes from the
        process that already agreed v2 and can read a v2 status -- stamping the
        floor here would answer it in a version it never negotiated.  What makes
        that safe is the transport rather than the protocol, so it is pinned
        here and not assumed.
        """
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge, start=False, version=2)
        bridge.handle_message(
            hello_message(session_id="2030-01-01_00-00-00", max_version=2)
        )
        error = statuses_of(bridge.pending_statuses(), "error")[0]
        self.assertEqual(error["code"], "busy")
        self.assertEqual(error["protocol_version"], 2)
        self.assertEqual(error["session_id"], SESSION_ID)


class ControlLifecycleTests(unittest.TestCase):
    def test_start_pause_resume_emit_their_acknowledgements(self) -> None:
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge)
        bridge.handle_message(control_message("pause", 2))
        bridge.handle_message(control_message("resume", 3))
        emitted = bridge.pending_statuses()
        self.assertEqual(statuses_of(emitted, "paused")[0]["request_id"], 2)
        self.assertEqual(statuses_of(emitted, "resumed")[0]["request_id"], 3)
        self.assertEqual(bridge.state, BridgeState.RUNNING)

    def test_audio_while_paused_is_discarded_without_counting_a_loss(self) -> None:
        """A paused producer draining its callback is not a dropped frame."""
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge)
        bridge.handle_message(control_message("pause", 2))
        bridge.pending_statuses()
        bridge.handle_message(audio_message(0))
        self.assertEqual(bridge.dropped_frames, 0)
        self.assertEqual(bridge.queue_depth, 0)
        self.assertEqual(statuses_of(bridge.pending_statuses(), "error"), [])

    def test_resume_opens_a_new_epoch_rather_than_joining_across_the_pause(
        self,
    ) -> None:
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge)
        bridge.handle_message(audio_message(0))
        bridge.handle_message(control_message("pause", 2))
        bridge.handle_message(control_message("resume", 3))
        breaks = statuses_of(bridge.pending_statuses(), "discontinuity")
        self.assertEqual(len(breaks), 1)
        self.assertEqual(breaks[0]["reason"], "resume")
        self.assertTrue(breaks[0]["aec_reset"])
        self.assertTrue(breaks[0]["vad_reset"])

    def test_stop_is_idempotent_and_reports_accounted_work(self) -> None:
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge)
        bridge.handle_message(control_message("stop", 4))
        bridge.handle_message(control_message("stop", 5))
        stopped = statuses_of(bridge.pending_statuses(), "stopped")
        self.assertEqual([status["request_id"] for status in stopped], [4, 5])
        self.assertEqual(stopped[-1]["dropped_frames"], 0)
        self.assertEqual(bridge.state, BridgeState.STOPPED)

    def test_audio_after_stop_is_a_recoverable_error(self) -> None:
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge)
        bridge.handle_message(control_message("stop", 4))
        bridge.pending_statuses()
        bridge.handle_message(audio_message(0))
        errors = statuses_of(bridge.pending_statuses(), "error")
        self.assertTrue(errors[0]["recoverable"])
        self.assertEqual(bridge.queue_depth, 0)

    def test_shutdown_stops_first_then_marks_the_process_done(self) -> None:
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge)
        bridge.handle_message(control_message("shutdown", 9))
        emitted = bridge.pending_statuses()
        self.assertEqual(statuses_of(emitted, "stopped")[0]["request_id"], 9)
        self.assertTrue(bridge.is_stopped)


class BoundedDeliveryTests(unittest.TestCase):
    def test_queue_drops_the_pair_and_never_blocks_the_producer(self) -> None:
        """The enqueue path must be non-blocking even with no consumer at all."""
        bridge = LiveBridge(queue_capacity=4, clock=FakeClock())
        attach(bridge)
        for sequence in range(6):
            bridge.handle_message(audio_message(sequence))
        self.assertEqual(bridge.queue_depth, 4)
        self.assertEqual(bridge.dropped_frames, 2)

    def test_a_run_of_drops_coalesces_into_one_status(self) -> None:
        """Three consecutive losses are one report covering 2..4, not three."""
        bridge = LiveBridge(queue_capacity=2, clock=FakeClock())
        attach(bridge)
        for sequence in range(5):
            bridge.handle_message(audio_message(sequence))
        bridge.emit_heartbeat()
        emitted = bridge.pending_statuses()
        overflows = statuses_of(emitted, "queue_overflow")
        self.assertEqual(len(overflows), 1)
        self.assertEqual(overflows[0]["first_sequence"], 2)
        self.assertEqual(overflows[0]["last_sequence"], 4)
        self.assertEqual(overflows[0]["dropped_frames"], 3)
        breaks = statuses_of(emitted, "discontinuity")
        self.assertEqual(len(breaks), 1)
        self.assertEqual(breaks[0]["reason"], "queue_overflow")

    def test_a_silent_producer_still_gets_its_loss_surfaced(self) -> None:
        """Nothing closes the run if the producer stops; the heartbeat must."""
        bridge = LiveBridge(queue_capacity=1, clock=FakeClock())
        attach(bridge)
        bridge.handle_message(audio_message(0))
        bridge.handle_message(audio_message(1))
        bridge.pending_statuses()
        self.assertEqual(statuses_of(bridge.pending_statuses(), "queue_overflow"), [])
        bridge.emit_heartbeat()
        self.assertEqual(
            len(statuses_of(bridge.pending_statuses(), "queue_overflow")), 1
        )

    def test_a_drop_is_reported_once_not_rediscovered_as_a_gap(self) -> None:
        """One cause, one report: the counter feeds terminal session metrics."""
        bridge = LiveBridge(queue_capacity=1, clock=FakeClock())
        attach(bridge)
        bridge.handle_message(audio_message(0))
        bridge.handle_message(audio_message(1))  # dropped, run opens
        bridge.process_next(timeout=0)  # make room again
        bridge.pending_statuses()

        bridge.handle_message(audio_message(2))  # closes the run
        first = bridge.pending_statuses()
        self.assertEqual(len(statuses_of(first, "queue_overflow")), 1)
        self.assertEqual(len(statuses_of(first, "discontinuity")), 1)
        self.assertEqual(bridge.discontinuities, 1)

        bridge.process_next(timeout=0)
        bridge.handle_message(audio_message(3))
        follow_up = bridge.pending_statuses()
        self.assertEqual(statuses_of(follow_up, "discontinuity"), [])
        self.assertEqual(statuses_of(follow_up, "queue_overflow"), [])

    def test_producer_may_open_a_new_epoch_or_continue_after_a_drop(self) -> None:
        for epoch, sequence in ((1, 0), (0, 9)):
            with self.subTest(epoch=epoch, sequence=sequence):
                bridge = LiveBridge(queue_capacity=1, clock=FakeClock())
                attach(bridge)
                bridge.handle_message(audio_message(0))
                bridge.handle_message(audio_message(1))
                bridge.process_next(timeout=0)
                bridge.pending_statuses()
                bridge.handle_message(
                    audio_message(sequence, epoch=epoch, timestamp_ns=9_000_000_000)
                )
                self.assertEqual(statuses_of(bridge.pending_statuses(), "error"), [])

    def test_sequence_gap_without_a_drop_is_its_own_discontinuity(self) -> None:
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge)
        bridge.handle_message(audio_message(0))
        bridge.pending_statuses()
        bridge.handle_message(audio_message(5))
        breaks = statuses_of(bridge.pending_statuses(), "discontinuity")
        self.assertEqual(breaks[0]["reason"], "sequence_gap")
        self.assertEqual(breaks[0]["previous_sequence"], 0)
        self.assertEqual(breaks[0]["next_sequence"], 5)

    def test_bounded_queue_reports_a_contiguous_drop_range(self) -> None:
        queue = BoundedFrameQueue(capacity=1)
        pcm = PCMDescription(frame_samples=FRAME_SAMPLES)
        frames = [
            decode_audio_frame(
                audio_message(sequence),
                session_id=SESSION_ID,
                pcm=pcm,
                protocol_version=1,
            )
            for sequence in range(4)
        ]
        self.assertTrue(queue.try_put(frames[0]))
        for frame in frames[1:]:
            self.assertFalse(queue.try_put(frame))
        drop = queue.take_drop_range()
        assert drop is not None
        self.assertEqual((drop.first_sequence, drop.last_sequence), (1, 3))
        self.assertEqual(queue.dropped_frames, 3)
        self.assertIsNone(queue.take_drop_range())


class DiscontinuityRecoveryTests(unittest.TestCase):
    def test_discontinuity_resets_echo_canceller_and_pending_audio(self) -> None:
        transform = RecordingTransform()
        bridge = LiveBridge(clock=FakeClock(), frame_transform=transform)
        attach(bridge)
        bridge.handle_message(audio_message(0))
        bridge.handle_message(audio_message(4))
        self.assertEqual(transform.resets, 1)

    def test_heartbeat_timeout_surfaces_and_opens_a_new_epoch(self) -> None:
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge)
        bridge.handle_message(audio_message(0))
        bridge.pending_statuses()
        bridge.note_heartbeat_timeout()
        emitted = bridge.pending_statuses()
        errors = statuses_of(emitted, "error")
        self.assertEqual(errors[0]["code"], "heartbeat_timeout")
        self.assertTrue(errors[0]["recoverable"])
        self.assertEqual(
            statuses_of(emitted, "discontinuity")[0]["reason"], "heartbeat_timeout"
        )

    def test_heartbeat_reports_depth_and_drops(self) -> None:
        bridge = LiveBridge(queue_capacity=1, clock=FakeClock())
        attach(bridge)
        bridge.handle_message(audio_message(0))
        bridge.handle_message(audio_message(1))
        bridge.pending_statuses()
        bridge.emit_heartbeat()
        heartbeat = statuses_of(bridge.pending_statuses(), "heartbeat")[0]
        self.assertEqual(heartbeat["queue_depth"], 1)
        self.assertEqual(heartbeat["dropped_frames"], 1)


class ProcessingTests(unittest.TestCase):
    def test_frames_reach_the_transform_only_via_the_worker(self) -> None:
        """Enqueue does no processing; that is what keeps the callback safe."""
        transform = RecordingTransform()
        bridge = LiveBridge(clock=FakeClock(), frame_transform=transform)
        attach(bridge)
        bridge.handle_message(audio_message(0))
        self.assertEqual(transform.calls, 0)
        self.assertTrue(bridge.process_next(timeout=0))
        self.assertGreater(transform.calls, 0)
        self.assertEqual(bridge.processed_frames, 1)

    def test_process_next_reports_no_work_on_an_empty_queue(self) -> None:
        bridge = LiveBridge(clock=FakeClock())
        attach(bridge)
        self.assertFalse(bridge.process_next(timeout=0))

    def test_transcript_is_emitted_on_flush(self) -> None:
        bridge = LiveBridge(clock=FakeClock(), transcribe=lambda audio: "hello there")
        attach(bridge)
        bridge.handle_message(audio_message(0))
        bridge.process_next(timeout=0)
        bridge.pending_statuses()
        bridge.handle_message(control_message("flush", 7))
        transcripts = statuses_of(bridge.pending_statuses(), "transcript")
        self.assertEqual(transcripts[0]["text"], "hello there")
        self.assertEqual(transcripts[0]["source"], "near")

    def test_transcript_elapsed_measures_processed_audio_not_wire_samples(
        self,
    ) -> None:
        """The batch holds resampled output, so the wire rate is the wrong divisor."""
        captured: list[int] = []

        def transcribe(audio: np.ndarray) -> str:
            captured.append(len(audio))
            return "text"

        bridge = LiveBridge(clock=FakeClock(), transcribe=transcribe)
        bridge.handle_message(
            hello_message(
                pcm=PCMDescription(sample_rate=48_000, frame_samples=480).to_json()
            )
        )
        bridge.handle_message(control_message("start", 1))
        for sequence in range(4):
            bridge.handle_message(
                audio_message(sequence, sample_rate=48_000, sample_count=480)
            )
            bridge.process_next(timeout=0)
        bridge.pending_statuses()
        bridge.handle_message(control_message("flush", 7))
        transcript = statuses_of(bridge.pending_statuses(), "transcript")[0]
        self.assertEqual(len(captured), 1)
        self.assertAlmostEqual(transcript["elapsed"], captured[0] / 16_000, places=6)

    def test_stop_does_not_strand_audio_still_in_the_queue(self) -> None:
        """INV-6 on the shutdown path: accepted audio cannot just vanish.

        Frames the worker has not reached yet are already acknowledged.  If
        stop flushes only what is in the batch, up to a full queue -- 1.28 s
        at the 20 ms maximum frame -- is processed into a batch nothing ever
        flushes again: counted as accepted, lost without a status.
        """
        transcribed: list[int] = []

        def transcribe(audio: np.ndarray) -> str:
            transcribed.append(len(audio))
            return "text"

        bridge = LiveBridge(clock=FakeClock(), transcribe=transcribe)
        attach(bridge)
        for sequence in range(3):
            bridge.handle_message(audio_message(sequence))
        self.assertEqual(bridge.queue_depth, 3)
        self.assertEqual(bridge.processed_frames, 0)
        bridge.pending_statuses()

        bridge.handle_message(control_message("stop", 9))
        self.assertEqual(bridge.queue_depth, 0)
        self.assertEqual(bridge.processed_frames, 3)
        self.assertEqual(len(transcribed), 1)

        emitted = bridge.pending_statuses()
        types = [message.get("type") for message in emitted]
        self.assertEqual(len(statuses_of(emitted, "transcript")), 1)
        # The audio has to reach the native side before the ack that tells it
        # the bridge is finished.
        self.assertLess(types.index("transcript"), types.index("stopped"))

    def _flush_once(
        self, bridge: LiveBridge, *, version: int, sequence: int = 0
    ) -> list[dict]:
        """Push one frame through and flush, returning only the flush output."""
        attach(bridge, version=version)
        bridge.handle_message(audio_message(sequence, protocol_version=version))
        bridge.process_next(timeout=0)
        bridge.pending_statuses()
        bridge.handle_message(control_message("flush", 7, protocol_version=version))
        return bridge.pending_statuses()

    def test_daemon_backpressure_under_v1_keeps_the_documented_conflation(
        self,
    ) -> None:
        """INV-6: a skipped tick the user cannot see is silent data loss.

        V1 has no status for backpressure and treats an unknown status type as
        a protocol error, so the bridge may not invent one -- it reports the
        skip as a recoverable ``internal`` error, indistinguishable from a real
        fault.  That conflation is the limitation v2 exists to remove, and this
        test pins that v1 still *reports* rather than swallows, which is the
        one option INV-6 rules out.
        """
        bridge = LiveBridge(
            clock=FakeClock(),
            transcribe=lambda audio: (_ for _ in ()).throw(client.Busy("daemon busy")),
        )
        emitted = self._flush_once(bridge, version=1)
        self.assertEqual(statuses_of(emitted, "speech_busy"), [])
        errors = statuses_of(emitted, "error")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "internal")
        self.assertTrue(errors[0]["recoverable"])
        self.assertIn("busy", errors[0]["text"])
        self.assertEqual(bridge.skipped_ticks, 1)

    def test_daemon_backpressure_under_v2_is_its_own_status(self) -> None:
        """The whole point of the version: normal operation stops reading as a fault."""
        bridge = LiveBridge(
            clock=FakeClock(),
            transcribe=lambda audio: (_ for _ in ()).throw(client.Busy("daemon busy")),
        )
        emitted = self._flush_once(bridge, version=2)
        self.assertEqual(statuses_of(emitted, "error"), [])
        busy = statuses_of(emitted, "speech_busy")
        self.assertEqual(len(busy), 1)
        self.assertEqual(busy[0]["source"], "near")
        self.assertEqual(busy[0]["skipped_ticks"], 1)
        self.assertEqual(busy[0]["protocol_version"], 2)

    def test_skipped_ticks_counts_the_session_not_the_occurrence(self) -> None:
        """A rate is actionable where a single skip is noise, so it accumulates."""
        bridge = LiveBridge(
            clock=FakeClock(),
            transcribe=lambda audio: (_ for _ in ()).throw(client.Busy("daemon busy")),
        )
        attach(bridge, version=2)
        seen = []
        for sequence in range(3):
            bridge.handle_message(audio_message(sequence, protocol_version=2))
            bridge.process_next(timeout=0)
            bridge.handle_message(
                control_message("flush", 7 + sequence, protocol_version=2)
            )
            seen.extend(
                status["skipped_ticks"]
                for status in statuses_of(bridge.pending_statuses(), "speech_busy")
            )
        self.assertEqual(seen, [1, 2, 3])

    def test_a_real_fault_is_not_reported_as_backpressure(self) -> None:
        """The half of the split that says a fault is still a fault."""
        bridge = LiveBridge(
            clock=FakeClock(),
            transcribe=lambda audio: (_ for _ in ()).throw(RuntimeError("gpu died")),
        )
        emitted = self._flush_once(bridge, version=2)
        self.assertEqual(statuses_of(emitted, "speech_busy"), [])
        errors = statuses_of(emitted, "error")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "internal")
        self.assertIn("gpu died", errors[0]["text"])
        self.assertEqual(bridge.skipped_ticks, 0)

    def test_a_busy_lookalike_is_not_mistaken_for_backpressure(self) -> None:
        """The split keys off the daemon's type, not off a name or a message.

        Written because the test this replaces raised a *locally defined* class
        called ``Busy`` and asserted the resulting error -- so it never
        exercised the daemon's exception at all, and passed identically whether
        the bridge distinguished backpressure or not.  A lookalike must land on
        the fault path, or the classification is by spelling.
        """

        class Busy(Exception):  # noqa: N818 - deliberately not speech_stack's
            pass

        bridge = LiveBridge(
            clock=FakeClock(),
            transcribe=lambda audio: (_ for _ in ()).throw(Busy("daemon busy")),
        )
        emitted = self._flush_once(bridge, version=2)
        self.assertEqual(statuses_of(emitted, "speech_busy"), [])
        self.assertEqual(len(statuses_of(emitted, "error")), 1)
        self.assertEqual(bridge.skipped_ticks, 0)

    def test_what_the_bridge_emits_matches_the_v2_fixture_the_client_reads(
        self,
    ) -> None:
        """Ties the document, the fixture, and the implementation together.

        The fixture is hand-written from the protocol table rather than dumped
        from this code, so it is an independent statement of the shape.  If the
        bridge grows or drops a field, one of the two moves without the other
        and this fails -- which is the only way a fixture is worth having.
        """
        import json

        fixture = next(
            json.loads(line)
            for line in (ROOT / "tests/fixtures/native/live_bridge_v2_frames.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip() and json.loads(line).get("type") == "speech_busy"
        )
        bridge = LiveBridge(
            clock=FakeClock(),
            transcribe=lambda audio: (_ for _ in ()).throw(client.Busy("daemon busy")),
        )
        emitted = statuses_of(self._flush_once(bridge, version=2), "speech_busy")[0]
        self.assertEqual(set(emitted), set(fixture))
        self.assertEqual(emitted["source"], fixture["source"])

    def test_a_v1_session_is_still_served_after_the_bump(self) -> None:
        """A version bump that drops the old clients is not a bump, it is a break."""
        bridge = LiveBridge(clock=FakeClock(), transcribe=lambda audio: "hello there")
        emitted = self._flush_once(bridge, version=1)
        transcripts = statuses_of(emitted, "transcript")
        self.assertEqual(transcripts[0]["text"], "hello there")
        self.assertTrue(
            all(
                status["protocol_version"] == 1
                for status in emitted
                if status.get("kind") == "status"
            ),
            f"a v1 session emitted a non-v1 stamp: {emitted}",
        )

    def test_a_failing_transform_surfaces_and_keeps_the_bridge_alive(self) -> None:
        def explode(near: np.ndarray, far: np.ndarray) -> np.ndarray:
            raise RuntimeError("apm exploded")

        bridge = LiveBridge(clock=FakeClock(), frame_transform=explode)
        attach(bridge)
        bridge.handle_message(audio_message(0))
        self.assertTrue(bridge.process_next(timeout=0))
        errors = statuses_of(bridge.pending_statuses(), "error")
        self.assertEqual(errors[0]["code"], "internal")
        self.assertTrue(errors[0]["recoverable"])
        self.assertNotEqual(bridge.state, BridgeState.STOPPED)


class ThreadOwnershipTests(unittest.TestCase):
    """The heartbeat monitor is a third writer, not a passive observer."""

    def test_alignment_is_only_touched_through_the_locked_accessors(self) -> None:
        """A direct ``self._alignment.`` call from a new site reopens the race.

        The reader accepts every frame and the heartbeat re-anchors after a
        break, so the tracker has two writers.  Locking is invisible at the
        call site, which is exactly why it gets bypassed by the next edit.
        """
        source = (ROOT / "scarecrow" / "native_bridge.py").read_text()
        allowed = {"_alignment_accept", "_alignment_resynchronise", "_alignment_state"}
        offenders = []
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.FunctionDef) or node.name in allowed:
                continue
            for inner in ast.walk(node):
                if (
                    isinstance(inner, ast.Attribute)
                    and isinstance(inner.value, ast.Attribute)
                    and inner.value.attr == "_alignment"
                ):
                    offenders.append(f"{node.name}:{inner.attr}")
        self.assertEqual(offenders, [])

    def test_the_server_runs_three_live_threads_against_a_paced_producer(
        self,
    ) -> None:
        """The configuration the earlier tests excluded, actually exercised.

        Every other server test pins ``heartbeat_interval_s=60.0`` against a
        production default of ``1.0``, so none of them ever ran the reader,
        worker and heartbeat concurrently.  Asserting that heartbeats were
        emitted is what stops this reverting to covering nothing.
        """
        messages = [hello_message(), control_message("start", 1)]
        messages += [audio_message(sequence) for sequence in range(6)]
        messages.append(control_message("shutdown", 9))
        stdout = io.BytesIO()
        server = BridgeServer(
            PacedStream(messages),
            stdout,
            LiveBridge(clock=FakeClock(), transcribe=lambda audio: "text"),
            heartbeat_interval_s=0.01,
        )
        self.assertEqual(server.serve(), 0)

        emitted = list(MessageDecoder().feed(stdout.getvalue()))
        for message in emitted:
            if message.get("kind") == "status":
                validate_status(message, session_id=SESSION_ID, protocol_version=1)
        self.assertGreaterEqual(len(statuses_of(emitted, "heartbeat")), 1)
        self.assertEqual(len(statuses_of(emitted, "stopped")), 1)
        self.assertEqual(statuses_of(emitted, "error"), [])
        self.assertEqual(server.bridge.processed_frames, 6)

    def test_a_silent_client_trips_the_timeout_on_the_bridges_own_clock(
        self,
    ) -> None:
        """The monitor used to read ``time.monotonic_ns`` against a marker
        written by the *injected* clock, so the timeout compared two unrelated
        clocks.  This runs the branch on one real clock end to end."""
        messages = [hello_message(), control_message("start", 1)]
        messages += [audio_message(sequence) for sequence in range(4)]
        messages.append(control_message("shutdown", 9))
        stdout = io.BytesIO()
        server = BridgeServer(
            PacedStream(messages, delay=0.08),
            stdout,
            LiveBridge(),  # real monotonic_ns: the marker and the monitor agree
            heartbeat_interval_s=0.01,
            heartbeat_timeout_s=0.03,
        )
        self.assertEqual(server.serve(), 0)
        emitted = list(MessageDecoder().feed(stdout.getvalue()))
        codes = [status["code"] for status in statuses_of(emitted, "error")]
        self.assertIn("heartbeat_timeout", codes)

    def test_a_heartbeat_cannot_reset_processing_state_mid_frame(self) -> None:
        """Closing a drop run resets the canceller and clears the batch.

        If that lands while the worker is between ``push`` and ``extend``,
        post-reset audio is appended to a batch that was supposed to be empty
        -- a silent misalignment rather than a surfaced gap.
        """
        inside = threading.Event()
        release = threading.Event()

        def transform(near: np.ndarray, far: np.ndarray) -> np.ndarray:
            inside.set()
            release.wait(5.0)
            return near

        bridge = LiveBridge(
            queue_capacity=1, clock=FakeClock(), frame_transform=transform
        )
        attach(bridge)
        bridge.handle_message(audio_message(0))
        bridge.handle_message(audio_message(1))  # overflows: opens a drop run
        self.assertEqual(bridge.dropped_frames, 1)

        worker = threading.Thread(target=bridge.process_next, args=(0,))
        worker.start()
        self.addCleanup(worker.join, 5.0)
        self.assertTrue(inside.wait(5.0), "worker never entered the transform")

        closed = threading.Event()

        def close_the_run() -> None:
            bridge.emit_heartbeat()
            closed.set()

        monitor = threading.Thread(target=close_the_run)
        monitor.start()
        self.addCleanup(monitor.join, 5.0)
        self.assertFalse(
            closed.wait(0.2), "heartbeat reset processing state under the worker"
        )
        release.set()
        self.assertTrue(closed.wait(5.0))


class BridgeServerTests(unittest.TestCase):
    def _run(self, messages: list[dict]) -> list[dict]:
        stdin = io.BytesIO(b"".join(encode_message(m) for m in messages))
        stdout = io.BytesIO()
        server = BridgeServer(
            stdin,
            stdout,
            LiveBridge(clock=FakeClock()),
            heartbeat_interval_s=60.0,
            heartbeat_timeout_s=60.0,
        )
        self.assertEqual(server.serve(), 0)
        decoder = MessageDecoder()
        return decoder.feed(stdout.getvalue())

    def test_a_whole_session_round_trips_over_the_pipes(self) -> None:
        emitted = self._run(
            [
                hello_message(),
                control_message("start", 1),
                audio_message(0),
                audio_message(1),
                control_message("flush", 2),
                control_message("stop", 3),
                control_message("shutdown", 4),
            ]
        )
        kinds = [message.get("type") for message in emitted]
        self.assertEqual(kinds[0], "hello_ack")
        self.assertIn("ready", kinds)
        self.assertIn("started", kinds)
        self.assertIn("stopped", kinds)
        for message in emitted:
            if message.get("kind") == "status":
                validate_status(message, session_id=SESSION_ID, protocol_version=1)

    def test_stopped_is_the_last_status_before_the_pipe_closes(self) -> None:
        """Shutdown ordering: nothing may follow the terminal acknowledgement."""
        emitted = self._run(
            [
                hello_message(),
                control_message("start", 1),
                audio_message(0),
                control_message("stop", 2),
                control_message("shutdown", 3),
            ]
        )
        statuses = [m for m in emitted if m.get("kind") == "status"]
        self.assertEqual(statuses[-1]["type"], "stopped")

    def test_a_framing_violation_stops_reading_instead_of_resyncing(self) -> None:
        """After a bad length prefix the stream offset is unknown; do not guess."""
        stdin = io.BytesIO(
            encode_message(hello_message())
            + b"\x00\x00\x00\x00"
            + encode_message(control_message("start", 1))
        )
        stdout = io.BytesIO()
        server = BridgeServer(
            stdin,
            stdout,
            LiveBridge(clock=FakeClock()),
            heartbeat_interval_s=60.0,
            heartbeat_timeout_s=60.0,
        )
        server.serve()
        emitted = MessageDecoder().feed(stdout.getvalue())
        errors = statuses_of(emitted, "error")
        self.assertEqual(errors[0]["code"], "malformed_frame")
        self.assertEqual(statuses_of(emitted, "started"), [])

    def test_eof_without_shutdown_terminates_cleanly(self) -> None:
        """Bridge loss on the native side must not hang the child process."""
        emitted = self._run([hello_message(), control_message("start", 1)])
        self.assertTrue(emitted)

    def test_serve_joins_its_workers(self) -> None:
        before = {thread.name for thread in threading.enumerate()}
        self._run([hello_message(), control_message("shutdown", 1)])
        after = {thread.name for thread in threading.enumerate()}
        self.assertEqual(
            {name for name in after - before if name.startswith("bridge-")}, set()
        )


if __name__ == "__main__":  # pragma: no cover - direct invocation
    unittest.main()
