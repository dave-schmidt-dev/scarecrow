"""Passive source-clock values; callers supply every clock and writer fact.

No value here qualifies a capture runtime. Callback counts, hardware positions,
and durable archive positions are separate coordinates. P2 owns producer wiring.
"""

from __future__ import annotations

import hashlib
import json
import weakref
from dataclasses import dataclass, replace

SCHEMA_VERSION = 1
SCHEMA_HASH = "62afa42c937398cfe97cfa929bbc7cc2c57819f5a5ba4d97ce2789c7b61bf85e"


def integer(value: object, name: str, minimum: int = 0) -> int:
    """Validate a supplied integral coordinate without accepting booleans."""
    if type(value) is not int or value < minimum:
        raise ValueError(f"invalid {name}")
    return value


def identity(value: object, name: str) -> str:
    """Require a nonempty, bounded identity without control characters."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 512
        or any(ord(c) < 32 for c in value)
    ):
        raise ValueError(f"invalid {name}")
    return value


def canonical_digest(value: object) -> str:
    """Hash detached JSON values using the accepted C1 canonical encoding."""
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()


@dataclass(frozen=True)
class ClockContext:
    """Owner-supplied immutable wire identity and separate resource incarnation."""

    recording_id: str
    capture_generation: int
    source: str
    segment_id: str
    audio_asset_id: str
    clock_epoch_id: str
    sample_rate: int
    channel_layout: tuple[str, ...]
    config_digest: str
    routing_revision: str | None
    aec_revision: str | None
    resource_incarnation: str

    def __post_init__(self) -> None:
        for key in (
            "recording_id",
            "source",
            "segment_id",
            "audio_asset_id",
            "clock_epoch_id",
            "resource_incarnation",
        ):
            identity(getattr(self, key), key)
        integer(self.capture_generation, "capture_generation")
        integer(self.sample_rate, "sample_rate", 1)
        if (
            not isinstance(self.channel_layout, (list, tuple))
            or not self.channel_layout
        ):
            raise ValueError("invalid channel_layout")
        channels = tuple(identity(c, "channel") for c in self.channel_layout)
        if len(set(channels)) != len(channels):
            raise ValueError("duplicate channel")
        object.__setattr__(self, "channel_layout", channels)
        if (
            not isinstance(self.config_digest, str)
            or len(self.config_digest) != 64
            or any(c not in "0123456789abcdef" for c in self.config_digest)
        ):
            raise ValueError("invalid config_digest")
        for key in ("routing_revision", "aec_revision"):
            if getattr(self, key) is not None:
                identity(getattr(self, key), key)

    def wire_identity(self) -> dict:
        """Return a detached schema identity; resource identity stays internal."""
        return {
            key: list(value) if key == "channel_layout" else value
            for key, value in self.__dict__.items()
            if key != "resource_incarnation"
        }


@dataclass(frozen=True)
class ClockEnvelope:
    """One immutable source extent; absent positions retain explicit reasons."""

    context: ClockContext
    sample_count: int | None
    archive_sample_start: int | None = None
    monotonic_start_ns: int | None = None
    monotonic_end_ns: int | None = None
    availability: str = "unavailable"
    unknown_reason: str = "source clock unavailable"
    evidence_kind: str = "unknown"

    def __post_init__(self) -> None:
        if not isinstance(self.context, ClockContext):
            raise ValueError("invalid context")
        for key in (
            "sample_count",
            "archive_sample_start",
            "monotonic_start_ns",
            "monotonic_end_ns",
        ):
            value = getattr(self, key)
            if value is not None:
                integer(value, key, 1 if key == "sample_count" else 0)
        identity(self.unknown_reason, "unknown_reason")
        identity(self.evidence_kind, "evidence_kind")
        if self.availability not in ("available", "partial", "unavailable"):
            raise ValueError("invalid availability")
        missing = any(
            getattr(self, k) is None
            for k in (
                "sample_count",
                "archive_sample_start",
                "monotonic_start_ns",
                "monotonic_end_ns",
            )
        )
        if self.availability == "available" and missing:
            raise ValueError("available clock missing positions")
        if (
            missing
            or self.context.routing_revision is None
            or self.context.aec_revision is None
        ):
            identity(self.unknown_reason, "unknown_reason")
            identity(self.evidence_kind, "evidence_kind")
        start, end = self.monotonic_start_ns, self.monotonic_end_ns
        if start is not None and end is not None:
            if end <= start:
                raise ValueError("invalid clock interval")
            if (
                self.sample_count is not None
                and abs(
                    (end - start) * self.context.sample_rate
                    - self.sample_count * 1_000_000_000
                )
                > self.context.sample_rate
            ):
                raise ValueError("sample/clock duration mismatch")

    def to_dict(self) -> dict:
        """Return a fresh C1 envelope; caller edits cannot alter this value."""
        value = self.context.wire_identity()
        value.update(
            schema_version=SCHEMA_VERSION,
            sample_count=self.sample_count,
            archive_sample_start=self.archive_sample_start,
            monotonic_start_ns=self.monotonic_start_ns,
            monotonic_end_ns=self.monotonic_end_ns,
            availability=self.availability,
            unknown_reason=self.unknown_reason,
            evidence_kind=self.evidence_kind,
        )
        return value

    @classmethod
    def from_dict(cls, value: dict, *, resource_incarnation: str) -> ClockEnvelope:
        """Validate v1 wire data with a separately supplied resource identity."""
        context_fields = {
            "recording_id",
            "capture_generation",
            "source",
            "segment_id",
            "audio_asset_id",
            "clock_epoch_id",
            "sample_rate",
            "channel_layout",
            "config_digest",
            "routing_revision",
            "aec_revision",
        }
        extent_fields = {
            "sample_count",
            "archive_sample_start",
            "monotonic_start_ns",
            "monotonic_end_ns",
            "availability",
        }
        required = context_fields | extent_fields | {"schema_version"}
        optional = {"unknown_reason", "evidence_kind"}
        if (
            not isinstance(value, dict)
            or not required <= value.keys()
            or value.keys() - required - optional
            or type(value["schema_version"]) is not int
            or value["schema_version"] != SCHEMA_VERSION
        ):
            raise ValueError("invalid clock schema")
        context = ClockContext(
            **{k: value[k] for k in context_fields},
            resource_incarnation=resource_incarnation,
        )
        fields = {k: value[k] for k in extent_fields}
        fields.update({k: value[k] for k in optional if k in value})
        if (
            any(
                value[k] is None
                for k in (
                    "sample_count",
                    "archive_sample_start",
                    "monotonic_start_ns",
                    "monotonic_end_ns",
                    "routing_revision",
                    "aec_revision",
                )
            )
            and not optional <= value.keys()
        ):
            raise ValueError("null provenance requires explicit reason/evidence")
        return cls(context, **fields)

    @property
    def runtime_qualified(self) -> bool:
        """Passive data never proves that an actual capture producer is wired."""
        return False

    def unavailable_mapping(
        self, reason: str = "AEC cleaned/raw alignment unproven"
    ) -> ClockEnvelope:
        """Discard archive/time coordinates for a different unproven audio domain."""
        return replace(
            self,
            archive_sample_start=None,
            monotonic_start_ns=None,
            monotonic_end_ns=None,
            availability="unavailable",
            unknown_reason=reason,
        )


@dataclass(frozen=True)
class CallbackExtent:
    """Supplied received extent; hardware start is never an archive offset."""

    context: ClockContext
    receipt_id: str
    frame_count: int | None
    hardware_sample_start: int | None = None
    monotonic_start_ns: int | None = None
    monotonic_end_ns: int | None = None

    def __post_init__(self) -> None:
        identity(self.receipt_id, "receipt_id")
        ClockEnvelope(
            self.context,
            self.frame_count,
            monotonic_start_ns=self.monotonic_start_ns,
            monotonic_end_ns=self.monotonic_end_ns,
        )
        if self.hardware_sample_start is not None:
            integer(self.hardware_sample_start, "hardware_sample_start")


@dataclass(frozen=True)
class ArchiveReservation:
    """Provisional owner-supplied writer range; it establishes no durable offset."""

    context: ClockContext
    receipt_id: str
    callback_receipt_id: str
    archive_sample_start: int
    frame_count: int

    def __post_init__(self) -> None:
        if not isinstance(self.context, ClockContext):
            raise ValueError("invalid context")
        identity(self.receipt_id, "receipt_id")
        identity(self.callback_receipt_id, "callback_receipt_id")
        integer(self.archive_sample_start, "archive_sample_start")
        integer(self.frame_count, "frame_count", 1)


@dataclass(frozen=True)
class ArchiveWriteAck:
    """Exact actual-written receipt supplied by a writer, never inferred here."""

    context: ClockContext
    reservation_receipt_id: str
    archive_sample_start: int
    actual_written_frames: int
    successful: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.context, ClockContext):
            raise ValueError("invalid context")
        identity(self.reservation_receipt_id, "reservation_receipt_id")
        integer(self.archive_sample_start, "archive_sample_start")
        integer(self.actual_written_frames, "actual_written_frames")
        if type(self.successful) is not bool:
            raise ValueError("invalid successful")


class SourceClockLedger:
    """Consume detached receipt values; no clock, IDs, counters or writer ownership.

    A ledger is bound to one complete context. New resources/generations require a
    new ledger. Reservations and callbacks are consumed once on acknowledgement.
    """

    def __init__(self, context: ClockContext) -> None:
        if not isinstance(context, ClockContext):
            raise ValueError("invalid context")
        self._context = context
        self._callbacks: dict[str, CallbackExtent] = {}
        self._reservations: dict[str, ArchiveReservation] = {}
        self._used: set[str] = set()
        self._watermarks = {"cb": 0, "rs": 0}
        self._identity_capacity = 8192
        # Identity (never value equality) of acknowledgements this ledger minted.
        self._minted: dict[int, weakref.ref] = {}

    @property
    def context(self) -> ClockContext:
        """The immutable admission context; rebinding a ledger is unsupported."""
        return self._context

    def minted(self, envelope: object) -> bool:
        """True only for the exact acknowledgement object this ledger returned.

        Equal-valued copies (``replace``, wire decoding, hand construction) and
        envelopes from any other ledger are not minted here.
        """
        ref = self._minted.get(id(envelope))
        return ref is not None and ref() is envelope

    def _match(self, context: ClockContext) -> None:
        if context != self.context:
            raise ValueError("context/resource/generation mismatch")

    def _stale(self, key):
        prefix, _, number = key.partition("-")
        return key in self._used or (
            prefix in self._watermarks
            and number.isdecimal()
            and int(number) <= self._watermarks[prefix]
        )

    def _consume(self, *keys):
        for key in keys:
            prefix, _, number = key.partition("-")
            if prefix in self._watermarks and number.isdecimal():
                self._watermarks[prefix] = max(self._watermarks[prefix], int(number))
            else:
                self._used.add(key)

    def acknowledge_measured(self, ack):
        """Writer seam: bind measured physical start to an existing reservation.

        Unlike provisional ranges, physical cursors account for preceding short
        writes. Context and exact reservation must still match this ledger.
        """
        if not isinstance(ack, ArchiveWriteAck):
            raise ValueError("invalid write acknowledgement")
        self._match(ack.context)
        reservation = self._reservations.get(ack.reservation_receipt_id)
        if reservation is None:
            raise ValueError("stale write acknowledgement")
        self._reservations[reservation.receipt_id] = replace(
            reservation, archive_sample_start=ack.archive_sample_start
        )
        try:
            return self.acknowledge(ack)
        except Exception:
            self._reservations[reservation.receipt_id] = reservation
            raise

    def receive(self, extent: CallbackExtent) -> ClockEnvelope:
        """Record supplied callback extent without allocating an archive position."""
        if not isinstance(extent, CallbackExtent):
            raise ValueError("invalid callback extent")
        self._match(extent.context)
        if (
            extent.receipt_id in self._callbacks
            or self._stale(extent.receipt_id)
            or len(self._used) >= self._identity_capacity
            or extent.receipt_id in self._reservations
        ):
            raise ValueError("stale callback receipt")
        self._callbacks[extent.receipt_id] = extent
        return ClockEnvelope(
            self.context,
            extent.frame_count,
            monotonic_start_ns=extent.monotonic_start_ns,
            monotonic_end_ns=extent.monotonic_end_ns,
            availability="partial" if extent.frame_count else "unavailable",
            unknown_reason="archive write not acknowledged",
            evidence_kind="callback_extent",
        )

    def reserve(self, reservation: ArchiveReservation) -> ClockEnvelope:
        """Bind a provisional range to an exact received callback."""
        if not isinstance(reservation, ArchiveReservation):
            raise ValueError("invalid reservation")
        self._match(reservation.context)
        extent = self._callbacks.get(reservation.callback_receipt_id)
        if extent is None or extent.frame_count != reservation.frame_count:
            raise ValueError("reservation extent mismatch")
        if (
            reservation.receipt_id in self._callbacks
            or reservation.receipt_id in self._reservations
            or self._stale(reservation.receipt_id)
            or any(
                r.callback_receipt_id == reservation.callback_receipt_id
                for r in self._reservations.values()
            )
        ):
            raise ValueError("duplicate reservation")
        self._reservations[reservation.receipt_id] = reservation
        return ClockEnvelope(
            self.context,
            extent.frame_count,
            availability="partial",
            unknown_reason="provisional archive reservation",
            evidence_kind="reservation",
        )

    def acknowledge(self, ack: ArchiveWriteAck) -> ClockEnvelope:
        """Publish an offset only after a matching, exact actual-written ack."""
        if not isinstance(ack, ArchiveWriteAck):
            raise ValueError("invalid write acknowledgement")
        self._match(ack.context)
        reservation = self._reservations.get(ack.reservation_receipt_id)
        if (
            reservation is None
            or ack.archive_sample_start != reservation.archive_sample_start
        ):
            raise ValueError("stale or mismatched write acknowledgement")
        extent = self._callbacks[reservation.callback_receipt_id]
        exact = ack.successful and ack.actual_written_frames == reservation.frame_count
        self._reservations.pop(reservation.receipt_id)
        self._callbacks.pop(extent.receipt_id)
        self._consume(reservation.receipt_id, extent.receipt_id)
        if not exact:
            return ClockEnvelope(
                self.context,
                extent.frame_count,
                unknown_reason="write failed or incomplete",
                evidence_kind="archive_write_failure",
            )
        available = (
            extent.monotonic_start_ns is not None
            and extent.monotonic_end_ns is not None
        )
        envelope = ClockEnvelope(
            self.context,
            extent.frame_count,
            archive_sample_start=ack.archive_sample_start,
            monotonic_start_ns=extent.monotonic_start_ns,
            monotonic_end_ns=extent.monotonic_end_ns,
            availability="available" if available else "partial",
            unknown_reason="native monotonic bounds unavailable",
            evidence_kind="archive_write_ack",
        )
        key = id(envelope)
        self._minted[key] = weakref.ref(
            envelope, lambda _ref, minted=self._minted: minted.pop(key, None)
        )
        return envelope

    def drop(self, receipt_id: str, reason: str) -> ClockEnvelope:
        """Consume a failed/overflow callback as an explicit unavailable gap."""
        identity(reason, "reason")
        extent = self._callbacks.get(receipt_id)
        if extent is None:
            raise ValueError("stale callback receipt")
        self._callbacks.pop(receipt_id)
        self._consume(receipt_id)
        for key, reservation in tuple(self._reservations.items()):
            if reservation.callback_receipt_id == receipt_id:
                self._reservations.pop(key)
                self._consume(key)
        return ClockEnvelope(
            self.context,
            extent.frame_count,
            unknown_reason=reason,
            evidence_kind="callback_gap",
        )
