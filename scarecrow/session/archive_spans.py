"""Durable raw-archive v1 registry and fail-closed bounded reader for Batch B."""

from __future__ import annotations

import contextlib
import json
import logging
import re
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.source_sample_clock import (
    ClockContext,
    canonical_digest,
    identity,
    integer,
)

REGISTRY_NAME = "archive_spans.json"
MAX_REGISTRY_BYTES = 1024 * 1024
MAX_ASSETS = 512
MAX_CONTEXTS = 4096
ASSET_RE = re.compile(r"(audio(?:_sys)?)(?:_seg([2-9]|[1-9][0-9]+))?\Z")


class ArchiveSpanError(ValueError):
    """Producer metadata is unavailable or cannot safely authorize extraction."""


class ArchiveUnavailableError(ArchiveSpanError):
    """An incomplete archive is retained but unavailable to extraction."""


def canonical_asset_id(value):
    """Normalize only exact canonical stems and known filename aliases."""
    if not isinstance(value, str):
        raise ArchiveSpanError("invalid asset identity")
    stem = (
        value[:-4]
        if value.endswith(".wav")
        else value[:-5]
        if value.endswith(".flac")
        else value
    )
    if not ASSET_RE.fullmatch(stem):
        raise ArchiveSpanError("invalid asset identity")
    return stem


def atomic_json(path, value):
    """Atomic file and directory commit; caller serializes mutation ownership."""
    data = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
    if len(data) > MAX_REGISTRY_BYTES:
        raise ArchiveSpanError("registry capacity exceeded")
    atomic_write_bytes(path, data)


def _read_json(path, limit):
    if path.is_symlink():
        raise ArchiveSpanError("symlink metadata")
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
        if len(data) > limit:
            raise ArchiveSpanError("metadata capacity exceeded")
        return json.loads(data)
    except (OSError, ValueError, RecursionError) as exc:
        raise ArchiveSpanError("invalid or absent archive metadata") from exc


def _context(value):
    try:
        ctx = ClockContext(**value, resource_incarnation="archive-reader")
        if (
            ctx.source not in ("mic", "sys")
            or not ctx.segment_id.isdecimal()
            or int(ctx.segment_id) < 1
        ):
            raise ValueError("invalid source/segment")
        return ctx
    except (TypeError, ValueError) as exc:
        raise ArchiveSpanError("invalid archive context") from exc


def _asset_path(directory, asset):
    stem = asset["audio_asset_id"]
    candidates = [directory / (stem + suffix) for suffix in (".wav", ".flac")]
    for candidate in candidates:
        if candidate.is_symlink():
            raise ArchiveSpanError("symlink audio asset")
        if candidate.with_name(candidate.name + ".incomplete").exists():
            raise ArchiveUnavailableError("incomplete audio marker")
    existing = [p for p in candidates if p.is_file()]
    if not existing:
        raise ArchiveUnavailableError("missing audio asset")
    import soundfile as sf

    for path in existing:
        try:
            info = sf.info(path)
            if (
                info.frames != asset["written_frames"]
                or info.samplerate != asset["sample_rate"]
                or info.channels != len(asset["channel_layout"])
            ):
                raise ArchiveSpanError("audio extent/format mismatch")
        except (OSError, RuntimeError) as exc:
            raise ArchiveSpanError("unreadable audio asset") from exc
    return existing[-1]  # verified lossless FLAC, when present


def load_archive_spans(session_dir, recording_id):
    """Return detached, bounded, validated v1 registry, or a typed error.

    Legacy files without this producer registry never gain positions. Physical
    formats/extents and exact context membership are checked on every load.
    """
    directory = Path(session_dir)
    if directory.is_symlink():
        raise ArchiveSpanError("symlink recording directory")
    value = _read_json(directory / REGISTRY_NAME, MAX_REGISTRY_BYTES)
    try:
        if (
            not isinstance(value, dict)
            or set(value) != {"schema_version", "recording_id", "assets"}
            or type(value["schema_version"]) is not int
            or value["schema_version"] != 1
            or value["recording_id"] != recording_id
        ):
            raise ArchiveSpanError("registry schema/recording mismatch")
        identity(recording_id, "recording_id")
        assets = value["assets"]
        if not isinstance(assets, list) or len(assets) > MAX_ASSETS:
            raise ArchiveSpanError("asset capacity exceeded")
        seen, contexts = set(), set()
        for asset in assets:
            if not isinstance(asset, dict) or set(asset) != {
                "audio_asset_id",
                "source",
                "segment_id",
                "sample_rate",
                "channel_layout",
                "written_frames",
                "terminal_status",
                "unknown_reason",
                "contexts",
            }:
                raise ArchiveSpanError("invalid asset schema")
            stem = canonical_asset_id(asset["audio_asset_id"])
            if stem != asset["audio_asset_id"] or stem in seen:
                raise ArchiveSpanError("duplicate/noncanonical asset")
            seen.add(stem)
            match = ASSET_RE.fullmatch(stem)
            if asset["source"] != ("sys" if "_sys" in stem else "mic") or asset[
                "segment_id"
            ] != (match.group(2) or "1"):
                raise ArchiveSpanError("asset source/segment mismatch")
            integer(asset["sample_rate"], "sample_rate", 1)
            integer(asset["written_frames"], "written_frames")
            if (
                asset["terminal_status"] != "complete"
                or asset["unknown_reason"] is not None
            ):
                raise ArchiveUnavailableError("asset terminal incomplete")
            if not isinstance(asset["contexts"], list) or not asset["contexts"]:
                raise ArchiveSpanError("missing asset contexts")
            for wire in asset["contexts"]:
                ctx = _context(wire)
                if (
                    any(
                        getattr(ctx, k) != asset[k]
                        for k in (
                            "source",
                            "segment_id",
                            "audio_asset_id",
                            "sample_rate",
                        )
                    )
                    or list(ctx.channel_layout) != asset["channel_layout"]
                    or ctx.recording_id != recording_id
                ):
                    raise ArchiveSpanError("asset context mismatch")
                digest = canonical_digest(wire)
                if digest in contexts:
                    raise ArchiveSpanError("duplicate archive context")
                contexts.add(digest)
                if len(contexts) > MAX_CONTEXTS:
                    raise ArchiveSpanError("context capacity exceeded")
            _asset_path(directory, asset)
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        if isinstance(exc, ArchiveSpanError):
            raise
        raise ArchiveSpanError("invalid registry value") from exc
    return value


def resolve_archive_asset(session_dir, registry, audio_asset_id):
    """Resolve an exact stem/filename alias against a freshly validated registry."""
    checked = load_archive_spans(session_dir, registry.get("recording_id"))
    if checked != registry:
        raise ArchiveSpanError("registry changed")
    stem = canonical_asset_id(audio_asset_id)
    asset = next((a for a in checked["assets"] if a["audio_asset_id"] == stem), None)
    if asset is None:
        raise ArchiveUnavailableError("unregistered asset")
    return _asset_path(Path(session_dir), asset)


def validate_archive_interval(session_dir, registry, envelope):
    """Resolve an acknowledged half-open interval with exact context membership."""
    from scarecrow.source_sample_clock import ClockEnvelope

    if isinstance(envelope, dict):
        envelope = ClockEnvelope.from_dict(
            envelope, resource_incarnation="archive-reader"
        )
    ctx = envelope.context
    path = resolve_archive_asset(session_dir, registry, ctx.audio_asset_id)
    asset = next(
        a
        for a in registry["assets"]
        if a["audio_asset_id"] == canonical_asset_id(ctx.audio_asset_id)
    )
    wire = ctx.wire_identity()
    # Filename v1 identities alias only an exact validated canonical context.
    wire["audio_asset_id"] = canonical_asset_id(wire["audio_asset_id"])
    start, count = envelope.archive_sample_start, envelope.sample_count
    if (
        ctx.recording_id != registry["recording_id"]
        or wire not in asset["contexts"]
        or envelope.evidence_kind != "archive_write_ack"
        or envelope.availability == "unavailable"
        or start is None
        or count is None
        or not 0 <= start < start + count <= asset["written_frames"]
    ):
        raise ArchiveUnavailableError("unacknowledged or out-of-range interval")
    return path, start, start + count


class ArchiveRegistry:
    """Session-owned mutation lifecycle; failed publication stays unavailable."""

    def __init__(self, session, recording_id):
        self.session, self.recording_id = session, recording_id
        self.assets = {}
        self._retryable_preopen = set()
        self._failed_context_assets = set()
        self._terminal_assets = set()
        self._alignment = {}

    def _publish(self):
        atomic_json(
            self.session.session_dir / REGISTRY_NAME,
            {
                "schema_version": 1,
                "recording_id": self.recording_id,
                "assets": list(self.assets.values()),
            },
        )

    def can_retry_start(self, context):
        """Only a failed pre-open attempt with no asset bytes can be retried."""
        stem = canonical_asset_id(context.audio_asset_id)
        with self.session._mutation_lock:
            asset = self.assets.get(stem)
            return (
                stem in self._retryable_preopen
                and asset is not None
                and asset["terminal_status"] == "incomplete"
                and asset["written_frames"] == 0
                and context.recording_id == self.recording_id
                and all(
                    getattr(context, key) == asset[key]
                    for key in ("source", "segment_id", "sample_rate")
                )
                and list(context.channel_layout) == asset["channel_layout"]
                and not any(
                    (self.session.session_dir / (stem + suffix)).exists()
                    or (self.session.session_dir / (stem + suffix)).is_symlink()
                    for suffix in (".wav", ".flac", ".wav.partial")
                )
            )

    def failed_start(self, context, *, opened):
        """Retain failed admission; never grant retry over an existing asset."""
        with self.session._mutation_lock:
            asset = self.assets[context.audio_asset_id]
            if context.wire_identity() not in asset["contexts"]:
                raise ArchiveSpanError("unknown failed start context")
            asset.update(
                terminal_status="incomplete", unknown_reason="asset start failed"
            )
            if not opened:
                self._retryable_preopen.add(context.audio_asset_id)
            else:
                self._retryable_preopen.discard(context.audio_asset_id)
            self._publish()

    def register(self, context):
        with self.session._mutation_lock:
            stem = canonical_asset_id(context.audio_asset_id)
            if (
                stem != context.audio_asset_id
                or context.recording_id != self.recording_id
            ):
                raise ArchiveSpanError("producer identity mismatch")
            if stem in self.assets:
                if not self.can_retry_start(context):
                    raise ArchiveSpanError(
                        "asset identity reuse; preserve bytes and use a fresh segment"
                    )
                asset = self.assets[stem]
                if context.wire_identity() not in asset["contexts"]:
                    asset["contexts"].append(context.wire_identity())
                asset.update(terminal_status="writing", unknown_reason="writer active")
                self._retryable_preopen.discard(stem)
                self._terminal_assets.discard(stem)
                self._publish()
                return
            if any(
                (self.session.session_dir / (stem + suffix)).exists()
                or (self.session.session_dir / (stem + suffix)).is_symlink()
                for suffix in (".wav", ".flac", ".wav.partial")
            ):
                raise ArchiveSpanError("unregistered asset already exists")
            if len(self.assets) >= MAX_ASSETS:
                raise ArchiveSpanError("asset capacity exceeded")
            self.assets[stem] = dict(
                audio_asset_id=stem,
                source=context.source,
                segment_id=context.segment_id,
                sample_rate=context.sample_rate,
                channel_layout=list(context.channel_layout),
                written_frames=0,
                terminal_status="writing",
                unknown_reason="writer active",
                contexts=[context.wire_identity()],
            )
            self._publish()

    def append_context(self, previous, context, frames, *, current):
        """Append a same-resource epoch at the writer's measured drained cursor.

        The caller is the serialized writer after prior acknowledgements. This
        changes no schema or asset identity; failed publication permanently
        prevents this asset from being declared complete by a later Stop.
        """
        with self.session._mutation_lock:
            integer(frames, "written_frames")
            stem = canonical_asset_id(context.audio_asset_id)
            asset = self.assets.get(stem)
            if (
                not callable(current)
                or current() is not True
                or asset is None
                or asset["terminal_status"] != "writing"
                or stem in self._failed_context_assets
                or previous.wire_identity() not in asset["contexts"]
                or previous.recording_id != self.recording_id
                or frames < asset["written_frames"]
                or any(
                    getattr(context, key) != getattr(previous, key)
                    for key in (
                        "recording_id",
                        "capture_generation",
                        "source",
                        "segment_id",
                        "audio_asset_id",
                        "sample_rate",
                        "channel_layout",
                        "resource_incarnation",
                        "config_digest",
                    )
                )
                or any(
                    wire["clock_epoch_id"] == context.clock_epoch_id
                    for wire in asset["contexts"]
                )
                or context.wire_identity() in asset["contexts"]
                or sum(len(a["contexts"]) for a in self.assets.values()) >= MAX_CONTEXTS
            ):
                raise ArchiveSpanError("same-asset epoch admission unavailable")
            asset["contexts"].append(context.wire_identity())
            asset["written_frames"] = frames
            try:
                self._publish()
                if current() is not True:
                    raise ArchiveSpanError("same-asset epoch admission became stale")
            except Exception:
                self._failed_context_assets.add(stem)
                asset.update(
                    terminal_status="incomplete", unknown_reason="epoch commit failed"
                )
                # Best effort preserves an explicit failure after a stale late
                # publication; a failed retry cannot authorize any subsequent PCM.
                with contextlib.suppress(Exception):
                    self._publish()
                raise

    def context_commit_failed(self, context):
        """Whether an attempted epoch publication made this asset uncertain."""
        with self.session._mutation_lock:
            return context.audio_asset_id in self._failed_context_assets

    def terminal(self, context, frames, complete, *, alignment=None):
        """Publish an asset's terminal state; a complete one also records its
        host-clock ``alignment`` (``ArchiveAlignment``) in the sidecar."""
        with self.session._mutation_lock:
            integer(frames, "written_frames")
            asset = self.assets[context.audio_asset_id]
            if context.wire_identity() not in asset["contexts"]:
                raise ArchiveSpanError("unknown terminal context")
            if context.audio_asset_id in self._failed_context_assets:
                raise OSError("prior epoch commit failed")
            if context.audio_asset_id in self._terminal_assets:
                return
            asset.update(
                written_frames=frames,
                terminal_status="complete" if complete else "incomplete",
                unknown_reason=None if complete else "writer terminal failed",
            )
            try:
                self._publish()
                self._terminal_assets.add(context.audio_asset_id)
            except Exception:
                asset.update(
                    terminal_status="incomplete",
                    unknown_reason="registry commit failed",
                )
                raise
            if complete and alignment is not None:
                self._publish_alignment(asset, alignment)
            self._publish_mixed()

    def _publish_mixed(self):
        """Best effort: rederive the Mixed playback verdict from every asset
        finished so far; a failed write removes any earlier verdict."""
        from .mixed_alignment import publish_mixed_alignment

        try:
            publish_mixed_alignment(
                self.session.session_dir,
                self.recording_id,
                list(self.assets.values()),
                self._alignment,
            )
        except Exception:
            logging.getLogger(__name__).warning(
                "Mixed alignment verdict not written", exc_info=True
            )

    def _publish_alignment(self, asset, alignment):
        """Best effort: a failed sidecar leaves this asset unaligned, never
        the registry or audio unavailable."""
        from .archive_alignment import publish_archive_alignment

        stem = asset["audio_asset_id"]
        try:
            self._alignment[stem] = alignment.snapshot(asset)
            publish_archive_alignment(
                self.session.session_dir,
                self.recording_id,
                self._alignment.values(),
            )
        except Exception:
            self._alignment.pop(stem, None)
            logging.getLogger(__name__).warning(
                "Archive alignment sidecar not written for %s", stem, exc_info=True
            )
