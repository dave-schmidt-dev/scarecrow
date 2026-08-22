"""Version 1 wire protocol for the native live bridge.

This module is the envelope half of the bridge: framing, strict decoding, and
message validation.  It owns no threads, no sockets, no files, and no audio
hardware.  :mod:`scarecrow.native_bridge` owns lifecycle, queueing, and
processing on top of it.

The split exists because the protocol document reserves the right to replace
the payload *encoding* under a negotiated feature while keeping envelope
semantics fixed.  Keeping framing separate from lifecycle means that change
lands in one module and the bridge state machine never sees it.

Normative source: ``docs/native/live-bridge-protocol.md`` (version 1).
"""

from __future__ import annotations

import base64
import binascii
import json
import struct
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field

import numpy as np

PROTOCOL_NAME = "scarecrow.live-bridge"
MIN_SUPPORTED_VERSION = 1
MAX_SUPPORTED_VERSION = 2
PROTOCOL_VERSION = MAX_SUPPORTED_VERSION
"""The newest version this build speaks, which is what it *offers* in a hello.

It is deliberately not what a live session stamps.  Every function that reads
or writes a versioned message takes the negotiated version as a required
argument, because a bridge that serves both versions cannot infer which one a
given message belongs to -- the same reason R2 makes a session declare its
source set instead of guessing it.  Defaulting the stamp to this constant is
exactly the bug that would silently drop v1 clients the moment the maximum
moved.
"""

LENGTH_PREFIX_BYTES = 4
MAX_MESSAGE_BYTES = 1 << 20
"""Upper bound from the protocol document.  Length zero is also a violation."""

PCM_ENCODING = "s16le"
PCM_CHANNELS = 1
DEFAULT_SAMPLE_RATE = 16_000
MAX_FRAME_MS = 20.0
TIMESTAMP_TOLERANCE_NS = 125_000
"""Integer-rounding slack permitted on the derived next-frame timestamp."""

DEFAULT_QUEUE_CAPACITY = 64
"""64 paired frames, i.e. 1.28 s at the 20 ms maximum frame."""

CONTROL_TYPES = frozenset(
    {"hello", "start", "pause", "resume", "flush", "heartbeat", "stop", "shutdown"}
)
_STATUS_TYPES_V1 = frozenset(
    {
        "ready",
        "started",
        "paused",
        "resumed",
        "heartbeat",
        "queue_overflow",
        "discontinuity",
        "segment_boundary",
        "transcript",
        "error",
        "stopped",
    }
)
_STATUS_TYPES_V2 = _STATUS_TYPES_V1 | {"speech_busy"}
_STATUS_TYPES_BY_VERSION: dict[int, frozenset[str]] = {
    1: _STATUS_TYPES_V1,
    2: _STATUS_TYPES_V2,
}
STATUS_TYPES = _STATUS_TYPES_BY_VERSION[MAX_SUPPORTED_VERSION]
"""Every status the newest supported version defines.

Kept as a module-level name because callers that genuinely mean "any status
this build knows about" should not have to pick a version.  Anything on the
wire goes through :func:`status_types_for` instead.
"""


def status_types_for(protocol_version: int) -> frozenset[str]:
    """Return the status set defined by *protocol_version*.

    An unsupported version is a :class:`ValueError` rather than a
    :class:`ProtocolError`: reaching here with one means the caller passed a
    version that never survived negotiation, which is a bug in this process and
    not a claim about the peer.
    """
    try:
        return _STATUS_TYPES_BY_VERSION[protocol_version]
    except KeyError:
        raise ValueError(f"unsupported protocol version: {protocol_version}") from None


ERROR_CODES = frozenset(
    {
        "unsupported_version",
        "malformed_frame",
        "timestamp_skew",
        "sequence_regression",
        "busy",
        "queue_overflow",
        "writer_failure",
        "discontinuity",
        "heartbeat_timeout",
        "bridge_lost",
        "permission_denied",
        "shutdown_timeout",
        "internal",
    }
)

_STATUS_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "ready": ("queue_capacity",),
    "started": ("request_id",),
    "paused": ("request_id",),
    "resumed": ("request_id",),
    "heartbeat": ("queue_depth", "dropped_frames"),
    "queue_overflow": ("dropped_frames", "first_sequence", "last_sequence"),
    "discontinuity": ("epoch", "previous_sequence", "next_sequence", "reason"),
    "segment_boundary": (
        "segment",
        "session_offset_ns",
        "near_sample_offset",
        "far_sample_offset",
    ),
    "transcript": ("text", "source", "elapsed"),
    # Version 2 only.  ``skipped_ticks`` is cumulative for the session, like
    # ``dropped_frames``: one skip is noise and a rate is actionable.  Both
    # fields are required rather than optional, because a field a receiver may
    # omit is one the condition can be silently dropped through.
    "speech_busy": ("source", "skipped_ticks"),
    "error": ("code", "text", "recoverable"),
    "stopped": ("request_id", "queue_depth", "dropped_frames"),
}

_AUDIO_FRAME_FIELDS = (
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
)


class ProtocolError(Exception):
    """A protocol violation carrying one of the document's stable codes.

    ``recoverable`` distinguishes a condition the bridge can continue past
    (a dropped frame) from one that must stop acceptance of new frames while
    preserving already-captured artifacts.
    """

    def __init__(self, code: str, text: str, *, recoverable: bool = False) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown error code: {code}")
        super().__init__(f"{code}: {text}")
        self.code = code
        self.text = text
        self.recoverable = recoverable


def _reject_duplicate_keys(pairs: Sequence[tuple[str, object]]) -> dict:
    """JSON object hook that refuses a repeated field.

    ``json`` keeps the last value for a duplicate key by default, which lets a
    malicious or buggy producer smuggle a second ``sequence`` past a validator
    that inspected the first.  The contract calls duplicate keys a protocol
    error, so this rejects rather than resolves them.
    """
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate field: {key}")
        result[key] = value
    return result


def encode_message(message: Mapping[str, object]) -> bytes:
    """Serialise one message to a length-prefixed UTF-8 JSON frame."""
    payload = json.dumps(
        message, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    if not payload or len(payload) > MAX_MESSAGE_BYTES:
        raise ProtocolError(
            "malformed_frame",
            f"encoded message of {len(payload)} bytes is outside "
            f"1..{MAX_MESSAGE_BYTES}",
        )
    return struct.pack(">I", len(payload)) + payload


def decode_message(payload: bytes) -> dict:
    """Decode one framed payload into a validated JSON object."""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("malformed_frame", "payload is not valid UTF-8") from exc
    try:
        message = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except ValueError as exc:
        raise ProtocolError("malformed_frame", f"invalid JSON object: {exc}") from exc
    if not isinstance(message, dict):
        raise ProtocolError("malformed_frame", "top-level value is not an object")
    return message


class MessageDecoder:
    """Incremental length-prefixed decoder for a byte stream.

    Pipe reads split anywhere, including inside the 4-byte prefix, so the
    decoder buffers and yields only complete messages.  An over-long declared
    length is rejected from the prefix alone, before the payload is buffered.
    """

    def __init__(self, *, max_message_bytes: int = MAX_MESSAGE_BYTES) -> None:
        self._max_message_bytes = max_message_bytes
        self._buffer = bytearray()
        self._expected: int | None = None

    @property
    def pending_bytes(self) -> int:
        return len(self._buffer)

    def feed(self, chunk: bytes) -> list[dict]:
        """Buffer ``chunk`` and return every message it completed."""
        self._buffer.extend(chunk)
        return list(self._drain())

    def _drain(self) -> Iterator[dict]:
        while True:
            if self._expected is None:
                if len(self._buffer) < LENGTH_PREFIX_BYTES:
                    return
                (declared,) = struct.unpack(">I", self._buffer[:LENGTH_PREFIX_BYTES])
                del self._buffer[:LENGTH_PREFIX_BYTES]
                if declared == 0:
                    raise ProtocolError("malformed_frame", "zero-length message")
                if declared > self._max_message_bytes:
                    raise ProtocolError(
                        "malformed_frame",
                        f"declared length {declared} exceeds {self._max_message_bytes}",
                    )
                self._expected = declared
            if len(self._buffer) < self._expected:
                return
            payload = bytes(self._buffer[: self._expected])
            del self._buffer[: self._expected]
            self._expected = None
            yield decode_message(payload)


@dataclass(frozen=True, slots=True)
class PCMDescription:
    """The negotiated PCM description shared by both sources."""

    encoding: str = PCM_ENCODING
    sample_rate: int = DEFAULT_SAMPLE_RATE
    channels: int = PCM_CHANNELS
    frame_samples: int = 320

    @property
    def max_frame_samples(self) -> int:
        return int(self.sample_rate * MAX_FRAME_MS / 1000)

    def to_json(self) -> dict:
        return {
            "encoding": self.encoding,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "frame_samples": self.frame_samples,
        }

    def matches(self, other: PCMDescription) -> bool:
        return self.to_json() == other.to_json()


def parse_pcm_description(raw: object) -> PCMDescription:
    if not isinstance(raw, dict):
        raise ProtocolError("malformed_frame", "pcm description is not an object")
    missing = {"encoding", "sample_rate", "channels", "frame_samples"} - raw.keys()
    if missing:
        raise ProtocolError(
            "malformed_frame", f"pcm description missing {sorted(missing)}"
        )
    if raw["encoding"] != PCM_ENCODING:
        raise ProtocolError(
            "malformed_frame", f"unsupported PCM encoding {raw['encoding']!r}"
        )
    if raw["channels"] != PCM_CHANNELS:
        raise ProtocolError("malformed_frame", "only mono sources are supported")
    for numeric in ("sample_rate", "frame_samples"):
        value = raw[numeric]
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ProtocolError("malformed_frame", f"{numeric} must be a positive int")
    description = PCMDescription(
        encoding=raw["encoding"],
        sample_rate=raw["sample_rate"],
        channels=raw["channels"],
        frame_samples=raw["frame_samples"],
    )
    if description.frame_samples > description.max_frame_samples:
        raise ProtocolError(
            "malformed_frame",
            f"frame_samples {description.frame_samples} exceeds "
            f"{MAX_FRAME_MS:g} ms at {description.sample_rate} Hz",
        )
    return description


@dataclass(frozen=True, slots=True)
class Hello:
    """A validated client handshake."""

    session_id: str
    protocol_version: int
    pcm: PCMDescription
    request_id: int


def validate_hello(message: Mapping[str, object]) -> Hello:
    """Validate a ``hello`` control and select a mutually supported version.

    A version range with no overlap is ``unsupported_version`` rather than
    ``malformed_frame``: the message is well formed, the peer is just too new
    or too old, and the native side shows a different error for each.
    """
    if message.get("kind") != "control" or message.get("type") != "hello":
        raise ProtocolError("malformed_frame", "not a hello control")
    if message.get("protocol") != PROTOCOL_NAME:
        raise ProtocolError(
            "malformed_frame", f"unexpected protocol {message.get('protocol')!r}"
        )
    session_id = message.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise ProtocolError("malformed_frame", "hello has no session_id")

    for bound in ("min_version", "max_version", "protocol_version"):
        value = message.get(bound)
        if not isinstance(value, int) or isinstance(value, bool):
            raise ProtocolError("malformed_frame", f"{bound} must be an integer")
    minimum = int(message["min_version"])
    maximum = int(message["max_version"])
    if minimum > maximum:
        raise ProtocolError("malformed_frame", "min_version exceeds max_version")
    selected = min(maximum, MAX_SUPPORTED_VERSION)
    if selected < max(minimum, MIN_SUPPORTED_VERSION):
        raise ProtocolError(
            "unsupported_version",
            f"client offers {minimum}..{maximum}; bridge supports "
            f"{MIN_SUPPORTED_VERSION}..{MAX_SUPPORTED_VERSION}",
        )

    request_id = message.get("request_id", 0)
    if not isinstance(request_id, int) or isinstance(request_id, bool):
        raise ProtocolError("malformed_frame", "request_id must be an integer")
    return Hello(
        session_id=session_id,
        protocol_version=selected,
        pcm=parse_pcm_description(message.get("pcm")),
        request_id=request_id,
    )


def build_hello_ack(
    hello: Hello, *, queue_capacity: int = DEFAULT_QUEUE_CAPACITY
) -> dict:
    """Build the single acknowledgement the bridge sends to its one client."""
    return {
        "kind": "control",
        "type": "hello_ack",
        "protocol": PROTOCOL_NAME,
        "protocol_version": hello.protocol_version,
        "session_id": hello.session_id,
        "request_id": hello.request_id,
        "pcm": hello.pcm.to_json(),
        "queue_capacity": queue_capacity,
    }


@dataclass(frozen=True, slots=True)
class Control:
    """A validated non-handshake control."""

    type: str
    session_id: str
    request_id: int


def validate_control(
    message: Mapping[str, object], *, session_id: str, protocol_version: int
) -> Control:
    """Validate one control against the negotiated session and version."""
    if message.get("kind") != "control":
        raise ProtocolError("malformed_frame", "not a control message")
    control_type = message.get("type")
    if control_type not in CONTROL_TYPES:
        raise ProtocolError("malformed_frame", f"unknown control {control_type!r}")
    if message.get("protocol_version") != protocol_version:
        raise ProtocolError(
            "unsupported_version",
            f"control declares version {message.get('protocol_version')!r}, "
            f"session negotiated {protocol_version}",
        )
    if message.get("session_id") != session_id:
        raise ProtocolError(
            "malformed_frame", "control session_id does not match the handshake"
        )
    request_id = message.get("request_id")
    if not isinstance(request_id, int) or isinstance(request_id, bool):
        raise ProtocolError("malformed_frame", "control requires an integer request_id")
    return Control(type=str(control_type), session_id=session_id, request_id=request_id)


@dataclass(frozen=True, slots=True)
class AudioFrame:
    """One decoded, paired near/far frame."""

    epoch: int
    sequence: int
    timestamp_ns: int
    sample_rate: int
    sample_count: int
    near: np.ndarray
    far: np.ndarray

    @property
    def duration_ns(self) -> int:
        return round(self.sample_count * 1_000_000_000 / self.sample_rate)

    @property
    def next_timestamp_ns(self) -> int:
        return self.timestamp_ns + self.duration_ns


def _decode_pcm(value: object, field_name: str, sample_count: int) -> np.ndarray:
    if not isinstance(value, str):
        raise ProtocolError("malformed_frame", f"{field_name} must be a base64 string")
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ProtocolError("malformed_frame", f"{field_name} is not base64") from exc
    if len(raw) != sample_count * 2:
        raise ProtocolError(
            "malformed_frame",
            f"{field_name} holds {len(raw)} bytes, expected {sample_count * 2}",
        )
    return np.frombuffer(raw, dtype="<i2")


def decode_audio_frame(
    message: Mapping[str, object],
    *,
    session_id: str,
    pcm: PCMDescription,
    protocol_version: int,
) -> AudioFrame:
    """Decode and validate one ``audio_frame`` message.

    Both payloads must be present and equal length.  A frame carrying only one
    source is malformed by definition, not a degraded mode: the contract has no
    representation for near-without-far.
    """
    missing = set(_AUDIO_FRAME_FIELDS) - message.keys()
    if missing:
        raise ProtocolError("malformed_frame", f"audio frame missing {sorted(missing)}")
    if message["kind"] != "audio_frame":
        raise ProtocolError("malformed_frame", "not an audio frame")
    if message["protocol_version"] != protocol_version:
        raise ProtocolError(
            "unsupported_version",
            f"frame declares version {message['protocol_version']!r}, "
            f"session negotiated {protocol_version}",
        )
    if message["session_id"] != session_id:
        raise ProtocolError(
            "malformed_frame", "frame session_id does not match the handshake"
        )
    for numeric in ("epoch", "sequence", "timestamp_ns", "sample_rate", "sample_count"):
        value = message[numeric]
        if not isinstance(value, int) or isinstance(value, bool):
            raise ProtocolError("malformed_frame", f"{numeric} must be an integer")
        if value < 0:
            raise ProtocolError("malformed_frame", f"{numeric} must not be negative")
    if message["sample_rate"] != pcm.sample_rate:
        raise ProtocolError(
            "malformed_frame",
            f"frame rate {message['sample_rate']} differs from the negotiated "
            f"{pcm.sample_rate}",
        )
    sample_count = int(message["sample_count"])
    if sample_count == 0:
        raise ProtocolError("malformed_frame", "sample_count must be positive")
    if sample_count > pcm.max_frame_samples:
        raise ProtocolError(
            "malformed_frame",
            f"frame of {sample_count} samples exceeds {MAX_FRAME_MS:g} ms",
        )
    near = _decode_pcm(message["near_b64"], "near_b64", sample_count)
    far = _decode_pcm(message["far_b64"], "far_b64", sample_count)
    return AudioFrame(
        epoch=int(message["epoch"]),
        sequence=int(message["sequence"]),
        timestamp_ns=int(message["timestamp_ns"]),
        sample_rate=int(message["sample_rate"]),
        sample_count=sample_count,
        near=near,
        far=far,
    )


def encode_audio_frame(
    frame: AudioFrame, *, session_id: str, protocol_version: int
) -> dict:
    """Build the wire object for a frame; the inverse of :func:`decode_audio_frame`."""
    return {
        "kind": "audio_frame",
        "protocol_version": protocol_version,
        "session_id": session_id,
        "epoch": frame.epoch,
        "sequence": frame.sequence,
        "timestamp_ns": frame.timestamp_ns,
        "sample_rate": frame.sample_rate,
        "sample_count": frame.sample_count,
        "near_b64": base64.b64encode(
            np.asarray(frame.near, dtype="<i2").tobytes()
        ).decode("ascii"),
        "far_b64": base64.b64encode(
            np.asarray(frame.far, dtype="<i2").tobytes()
        ).decode("ascii"),
    }


@dataclass(frozen=True, slots=True)
class Discontinuity:
    """A detected alignment break requiring a fresh epoch."""

    reason: str
    previous_sequence: int | None
    next_sequence: int
    epoch: int


@dataclass
class FrameAlignment:
    """Track epoch/sequence/timestamp continuity across accepted frames.

    A forward gap is a discontinuity, not an invitation to pad.  A duplicate or
    regressing sequence and an out-of-tolerance timestamp are hard errors,
    because unlike a gap they mean the producer's own bookkeeping is wrong, and
    silently accepting them would misalign near and far against each other.
    """

    epoch: int | None = None
    last_sequence: int | None = None
    expected_timestamp_ns: int | None = None
    discontinuities: int = 0
    _tolerance_ns: int = field(default=TIMESTAMP_TOLERANCE_NS, repr=False)
    _resynchronising: bool = field(default=False, repr=False)

    def reset(self, *, epoch: int | None = None) -> None:
        self.epoch = epoch
        self.last_sequence = None
        self.expected_timestamp_ns = None

    def resynchronise(self) -> None:
        """Re-anchor on the next frame without reporting a second break.

        Used after a break the bridge has *already* surfaced — a queue drop or
        a heartbeat timeout.  Without this, the gap those cause would be
        rediscovered by :meth:`accept` and reported twice for one cause, and a
        producer that kept its epoch instead of opening a new one would be
        rejected for starting an epoch at a non-zero sequence.
        """
        self.reset()
        self._resynchronising = True

    def accept(self, frame: AudioFrame) -> Discontinuity | None:
        """Admit ``frame``, returning any discontinuity it opened."""
        discontinuity: Discontinuity | None = None
        if self._resynchronising:
            self._resynchronising = False
            self.epoch = frame.epoch
            self.last_sequence = frame.sequence
            self.expected_timestamp_ns = frame.next_timestamp_ns
            return None
        if self.epoch is None or frame.epoch != self.epoch:
            if frame.sequence != 0:
                raise ProtocolError(
                    "malformed_frame",
                    f"epoch {frame.epoch} opened at sequence {frame.sequence}, "
                    "expected 0",
                )
            if self.epoch is not None:
                self.discontinuities += 1
                discontinuity = Discontinuity(
                    reason="epoch_change",
                    previous_sequence=self.last_sequence,
                    next_sequence=frame.sequence,
                    epoch=frame.epoch,
                )
            self.reset(epoch=frame.epoch)
        else:
            assert self.last_sequence is not None
            if frame.sequence <= self.last_sequence:
                raise ProtocolError(
                    "sequence_regression",
                    f"sequence {frame.sequence} does not advance past "
                    f"{self.last_sequence}",
                )
            if frame.sequence > self.last_sequence + 1:
                self.discontinuities += 1
                discontinuity = Discontinuity(
                    reason="sequence_gap",
                    previous_sequence=self.last_sequence,
                    next_sequence=frame.sequence,
                    epoch=frame.epoch,
                )
                self.expected_timestamp_ns = None
            elif self.expected_timestamp_ns is not None:
                skew = abs(frame.timestamp_ns - self.expected_timestamp_ns)
                if skew > self._tolerance_ns:
                    raise ProtocolError(
                        "timestamp_skew",
                        f"timestamp is {skew} ns from the expected "
                        f"{self.expected_timestamp_ns} ns "
                        f"(tolerance {self._tolerance_ns} ns)",
                    )
        self.last_sequence = frame.sequence
        self.expected_timestamp_ns = frame.next_timestamp_ns
        return discontinuity


def build_status(
    status_type: str,
    *,
    session_id: str,
    timestamp_ns: int,
    protocol_version: int,
    **fields: object,
) -> dict:
    """Build one bridge-to-native status, enforcing its required fields.

    The status set is the one *protocol_version* defines, so building a
    ``speech_busy`` for a session that negotiated v1 fails here rather than on
    the wire.  That is the point: a v1 reader treats an unknown status type as
    a protocol error, so emitting one would break the peer the status exists to
    inform.
    """
    permitted = status_types_for(protocol_version)
    if status_type not in permitted:
        known = status_types_for(MAX_SUPPORTED_VERSION)
        detail = (
            f"status {status_type} requires a newer protocol version than "
            f"{protocol_version}"
            if status_type in known
            else f"unknown status type: {status_type}"
        )
        raise ValueError(detail)
    required = _STATUS_REQUIRED_FIELDS[status_type]
    missing = [name for name in required if name not in fields]
    if missing:
        raise ValueError(f"status {status_type} missing {missing}")
    # Senders stay strict at every version.  The v2 relaxation is a *receiver*
    # obligation -- read an unfamiliar code and surface it -- and it exists so a
    # reader can understand a newer peer.  It is not licence to emit a code this
    # build does not define, which would only ever be a typo.
    if status_type == "error" and fields["code"] not in ERROR_CODES:
        raise ValueError(f"unknown error code: {fields['code']}")
    return {
        "kind": "status",
        "type": status_type,
        "protocol_version": protocol_version,
        "session_id": session_id,
        "timestamp_ns": timestamp_ns,
        **fields,
    }


def validate_status(
    message: Mapping[str, object], *, session_id: str, protocol_version: int
) -> dict:
    """Validate a status message as a native-side reader would.

    Unknown status *types* are protocol errors rather than ignorable noise: the
    handshake negotiated no optional-feature list, so an unrecognised type means
    the two sides disagree about the protocol itself.

    Unknown *codes* are different, and v2 says so explicitly where v1 was
    silent.  A code this reader does not recognise means the sender knows
    something the reader does not, which is a reason to show the user rather
    than to go quiet -- so from v2 an unrecognised code is accepted and passed
    through, and the receiver must surface it as recoverable.  Under v1 it stays
    a protocol error, because a v1 reader had no defined behaviour for one and
    changing that retroactively would be inventing a guarantee v1 never made.
    """
    if message.get("kind") != "status":
        raise ProtocolError("malformed_frame", "not a status message")
    status_type = message.get("type")
    if status_type not in status_types_for(protocol_version):
        raise ProtocolError("malformed_frame", f"unknown status {status_type!r}")
    if message.get("protocol_version") != protocol_version:
        raise ProtocolError(
            "unsupported_version",
            f"status declares version {message.get('protocol_version')!r}, "
            f"session negotiated {protocol_version}",
        )
    if message.get("session_id") != session_id:
        raise ProtocolError("malformed_frame", "status session_id does not match")
    timestamp_ns = message.get("timestamp_ns")
    if not isinstance(timestamp_ns, int) or isinstance(timestamp_ns, bool):
        raise ProtocolError("malformed_frame", "status timestamp_ns must be an integer")
    missing = [
        name
        for name in _STATUS_REQUIRED_FIELDS[str(status_type)]
        if name not in message
    ]
    if missing:
        raise ProtocolError(
            "malformed_frame", f"status {status_type} missing {missing}"
        )
    if (
        status_type == "error"
        and protocol_version < 2
        and message.get("code") not in ERROR_CODES
    ):
        raise ProtocolError(
            "malformed_frame", f"unknown error code {message.get('code')!r}"
        )
    return dict(message)


__all__ = [
    "CONTROL_TYPES",
    "DEFAULT_QUEUE_CAPACITY",
    "DEFAULT_SAMPLE_RATE",
    "ERROR_CODES",
    "LENGTH_PREFIX_BYTES",
    "MAX_FRAME_MS",
    "MAX_MESSAGE_BYTES",
    "MAX_SUPPORTED_VERSION",
    "MIN_SUPPORTED_VERSION",
    "PCM_ENCODING",
    "PROTOCOL_NAME",
    "PROTOCOL_VERSION",
    "STATUS_TYPES",
    "TIMESTAMP_TOLERANCE_NS",
    "AudioFrame",
    "Control",
    "Discontinuity",
    "FrameAlignment",
    "Hello",
    "MessageDecoder",
    "PCMDescription",
    "ProtocolError",
    "build_hello_ack",
    "build_status",
    "decode_audio_frame",
    "decode_message",
    "encode_audio_frame",
    "encode_message",
    "parse_pcm_description",
    "status_types_for",
    "validate_control",
    "validate_hello",
    "validate_status",
]
