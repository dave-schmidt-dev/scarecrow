"""Durable raw-archive v1 registry and fail-closed bounded reader for Batch B."""

from __future__ import annotations

import contextlib
import json
import logging
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.session.archive_asset_files import (
    ASSET_RE,
    SUPPORT_ASSET_RE,
    SUPPORT_PROVENANCE_SUFFIX,
    SUPPORT_ROLE,
    ArchiveSpanError,
    ArchiveUnavailableError,
    canonical_asset_id,
)
from scarecrow.session.archive_asset_files import (
    asset_identity as _asset_identity,
)
from scarecrow.session.archive_asset_files import (
    asset_path as _asset_path,
)
from scarecrow.session.archive_asset_files import (
    closed_asset_path as _closed_asset_path,
)
from scarecrow.session.archive_asset_files import (
    validate_support_provenance as _validate_support_provenance,
)
from scarecrow.session_layout import (
    ARCHIVE_SPANS,
    LayoutInTransitionError,
    audio_asset_dir,
)
from scarecrow.source_sample_clock import (
    ClockContext,
    canonical_digest,
    identity,
    integer,
)

REGISTRY_NAME = ARCHIVE_SPANS.name
MAX_REGISTRY_BYTES = 1024 * 1024
MAX_ASSETS = 512
MAX_CONTEXTS = 4096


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


def _is_failed_start(asset):
    """True for an asset whose writer never opened: no frames, no close evidence."""
    return (
        asset["terminal_status"] == "incomplete"
        and asset["unknown_reason"] == "asset start failed"
        and asset["written_frames"] == 0
        and asset.get("audio_sha256") is None
        and asset.get("audio_identity") is None
    )


def load_archive_spans(session_dir, recording_id, *, allow_failed_start=False):
    """Return detached, bounded, validated v1 registry, or a typed error.

    Legacy files without this producer registry never gain positions. Physical
    formats/extents and exact context membership are checked on every load.
    ``allow_failed_start`` accepts registered never-produced assets (recovery
    only); by default any incomplete asset raises ``ArchiveUnavailableError``.
    """
    directory = Path(session_dir)
    if directory.is_symlink():
        raise ArchiveSpanError("symlink recording directory")
    value = _read_json(ARCHIVE_SPANS.at(directory), MAX_REGISTRY_BYTES)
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
            raw_fields = {
                "audio_asset_id",
                "source",
                "segment_id",
                "sample_rate",
                "channel_layout",
                "written_frames",
                "terminal_status",
                "unknown_reason",
                "contexts",
            }
            raw_variants = tuple(
                raw_fields | extra
                for extra in (
                    set(),
                    {"audio_sha256"},
                    {"audio_identity"},
                    {"audio_sha256", "audio_identity"},
                )
            )
            support_fields = raw_fields | {
                "asset_role",
                "provenance_file",
                "provenance_sha256",
            }
            support_variants = tuple(
                support_fields | extra
                for extra in (
                    set(),
                    {"audio_sha256"},
                    {"audio_identity"},
                    {"audio_sha256", "audio_identity"},
                )
            )
            if not isinstance(asset, dict) or set(asset) not in (
                *raw_variants,
                *support_variants,
            ):
                raise ArchiveSpanError("invalid asset schema")
            stem = canonical_asset_id(asset["audio_asset_id"])
            if stem != asset["audio_asset_id"] or stem in seen:
                raise ArchiveSpanError("duplicate/noncanonical asset")
            seen.add(stem)
            support_match = SUPPORT_ASSET_RE.fullmatch(stem)
            match = ASSET_RE.fullmatch(stem)
            is_support = support_match is not None
            if is_support:
                if (
                    set(asset) not in support_variants
                    or asset["asset_role"] != SUPPORT_ROLE
                    or asset["source"] != "mic"
                    or asset["segment_id"] != (support_match.group(2) or "1")
                    or asset["sample_rate"] != 16000
                    or asset["channel_layout"] != ["ch0"]
                    or asset["provenance_file"] != f"{stem}{SUPPORT_PROVENANCE_SUFFIX}"
                ):
                    raise ArchiveSpanError("support asset role/identity mismatch")
                provenance_digest = asset["provenance_sha256"]
                if provenance_digest is not None and (
                    not isinstance(provenance_digest, str)
                    or len(provenance_digest) != 64
                    or any(c not in "0123456789abcdef" for c in provenance_digest)
                ):
                    raise ArchiveSpanError("invalid support provenance digest")
            elif (
                set(asset) not in raw_variants
                or match is None
                or asset["source"] != ("sys" if "_sys" in stem else "mic")
                or asset["segment_id"] != (match.group(2) or "1")
            ):
                raise ArchiveSpanError("asset source/segment mismatch")
            integer(asset["sample_rate"], "sample_rate", 1)
            integer(asset["written_frames"], "written_frames")
            audio_digest = asset.get("audio_sha256")
            audio_identity = asset.get("audio_identity")
            if audio_digest is not None and (
                not isinstance(audio_digest, str)
                or len(audio_digest) != 64
                or any(c not in "0123456789abcdef" for c in audio_digest)
            ):
                raise ArchiveSpanError("invalid audio asset digest")
            if audio_identity is not None and (
                not isinstance(audio_identity, list)
                or len(audio_identity) != 5
                or any(type(value) is not int for value in audio_identity)
                or audio_identity[0] < 0
                or audio_identity[1] < 0
                or audio_identity[2] <= 0
            ):
                raise ArchiveSpanError("invalid audio asset identity witness")
            if audio_digest is not None and audio_identity is None:
                raise ArchiveSpanError("audio digest has no close identity witness")
            terminal = asset["terminal_status"]
            if terminal == "complete":
                if asset["unknown_reason"] is not None:
                    raise ArchiveSpanError("complete asset has unknown reason")
            elif audio_digest is not None or audio_identity is not None:
                raise ArchiveSpanError("incomplete asset has close identity evidence")
            elif is_support and terminal in ("writing", "incomplete"):
                if (
                    asset["unknown_reason"] is None
                    or asset["provenance_sha256"] is not None
                ):
                    raise ArchiveSpanError("invalid incomplete support asset")
            elif not (allow_failed_start and _is_failed_start(asset)):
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
            if terminal == "complete":
                _asset_path(directory, asset)
                if is_support:
                    if not asset["provenance_sha256"]:
                        raise ArchiveSpanError("support provenance digest missing")
                    _validate_support_provenance(directory, asset, recording_id)
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        if isinstance(exc, ArchiveSpanError):
            raise
        raise ArchiveSpanError("invalid registry value") from exc
    return value


def failed_start_assets(session_dir):
    """Return stems of registered failed starts, or None without a registry.

    Validates the registry with the one shared validator, so any other
    unfinished or malformed asset raises ``ArchiveSpanError``.
    """
    directory = Path(session_dir)
    try:
        registry_path = ARCHIVE_SPANS.at(directory)
    except LayoutInTransitionError as exc:
        raise ArchiveSpanError("archive registry layout is transitioning") from exc
    try:
        registry_path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ArchiveSpanError("archive registry unavailable") from exc
    raw = _read_json(registry_path, MAX_REGISTRY_BYTES)
    recording_id = raw.get("recording_id") if isinstance(raw, dict) else None
    if not isinstance(recording_id, str):
        raise ArchiveSpanError("archive registry has no recording identity")
    registry = load_archive_spans(directory, recording_id, allow_failed_start=True)
    return {
        asset["audio_asset_id"]
        for asset in registry["assets"]
        if _is_failed_start(asset) and ASSET_RE.fullmatch(asset["audio_asset_id"])
    }


def resolve_archive_asset(session_dir, registry, audio_asset_id):
    """Resolve an exact stem/filename alias against a freshly validated registry."""
    checked = load_archive_spans(session_dir, registry.get("recording_id"))
    if checked != registry:
        raise ArchiveSpanError("registry changed")
    stem = canonical_asset_id(audio_asset_id)
    asset = next((a for a in checked["assets"] if a["audio_asset_id"] == stem), None)
    if asset is None:
        raise ArchiveUnavailableError("unregistered asset")
    if asset["terminal_status"] != "complete":
        raise ArchiveUnavailableError("asset terminal incomplete")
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
        self._sealing_assets = set()
        self._terminal_assets = set()
        self._alignment = {}
        self._gain = {}

    def _publish(self):
        atomic_json(
            ARCHIVE_SPANS.at(self.session.session_dir),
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
            asset_dir = audio_asset_dir(self.session.session_dir, stem)
            return (
                stem in self._retryable_preopen
                and stem not in self._sealing_assets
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
                    (asset_dir / (stem + suffix)).exists()
                    or (asset_dir / (stem + suffix)).is_symlink()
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
            asset_dir = audio_asset_dir(self.session.session_dir, stem)
            if any(
                (asset_dir / (stem + suffix)).exists()
                or (asset_dir / (stem + suffix)).is_symlink()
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
                audio_sha256=None,
                audio_identity=None,
            )
            self._publish()

    def next_support_segment(self):
        """Return the next never-reused segment number for an AEC support asset."""
        with self.session._mutation_lock:
            segments = [
                int(match.group(2) or "1")
                for stem in self.assets
                if (match := SUPPORT_ASSET_RE.fullmatch(stem)) is not None
            ]
            return max(segments, default=0) + 1

    def register_support(self, context):
        """Register only the explicit AEC near-input namespace and typed role."""
        with self.session._mutation_lock:
            stem = canonical_asset_id(context.audio_asset_id)
            match = SUPPORT_ASSET_RE.fullmatch(stem)
            if (
                match is None
                or stem != context.audio_asset_id
                or context.recording_id != self.recording_id
                or context.source != "mic"
                or context.segment_id != (match.group(2) or "1")
                or context.sample_rate != 16000
                or context.channel_layout != ("ch0",)
            ):
                raise ArchiveSpanError("AEC support producer identity mismatch")
            asset_dir = audio_asset_dir(self.session.session_dir, stem)
            if stem in self.assets or any(
                (asset_dir / (stem + suffix)).exists()
                or (asset_dir / (stem + suffix)).is_symlink()
                for suffix in (".wav", ".flac", ".provenance.jsonl")
            ):
                raise ArchiveSpanError("AEC support asset identity reuse")
            if len(self.assets) >= MAX_ASSETS:
                raise ArchiveSpanError("asset capacity exceeded")
            self.assets[stem] = dict(
                audio_asset_id=stem,
                source="mic",
                segment_id=context.segment_id,
                sample_rate=16000,
                channel_layout=["ch0"],
                written_frames=0,
                terminal_status="writing",
                unknown_reason="support writer active",
                contexts=[context.wire_identity()],
                asset_role=SUPPORT_ROLE,
                provenance_file=f"{stem}{SUPPORT_PROVENANCE_SUFFIX}",
                provenance_sha256=None,
                audio_sha256=None,
                audio_identity=None,
            )
            self._publish()

    def terminal_support(self, context, frames, complete, *, provenance_sha256=None):
        """Commit support completeness only after its media and sidecar are durable."""
        self._terminal(
            context,
            frames,
            complete,
            support_provenance_sha256=provenance_sha256,
        )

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
                or stem in self._sealing_assets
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
                    terminal_status="incomplete",
                    unknown_reason="epoch commit failed",
                    audio_sha256=None,
                    audio_identity=None,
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

    def terminal(self, context, frames, complete, *, alignment=None, capture_gain=None):
        """Publish an asset's terminal state; a complete one also records its
        host-clock ``alignment`` (``ArchiveAlignment``) in the sidecar."""
        self._terminal(
            context, frames, complete, alignment=alignment, capture_gain=capture_gain
        )

    def _terminal(
        self,
        context,
        frames,
        complete,
        *,
        alignment=None,
        capture_gain=None,
        support_provenance_sha256=None,
    ):
        """Pin a closed asset identity, then publish terminal state once."""
        stem = context.audio_asset_id
        with self.session._mutation_lock:
            integer(frames, "written_frames")
            asset = self.assets.get(stem)
            if asset is None:
                raise ArchiveSpanError("unknown terminal asset")
            if context.wire_identity() not in asset["contexts"]:
                raise ArchiveSpanError("unknown terminal context")
            if stem in self._failed_context_assets:
                raise OSError("prior epoch commit failed")
            if stem in self._terminal_assets:
                return
            support = asset.get("asset_role") == SUPPORT_ROLE
            valid_support_digest = (
                isinstance(support_provenance_sha256, str)
                and len(support_provenance_sha256) == 64
                and all(c in "0123456789abcdef" for c in support_provenance_sha256)
            )
            if support and (
                (complete and not valid_support_digest)
                or (not complete and support_provenance_sha256 is not None)
            ):
                raise ArchiveSpanError("invalid AEC support terminal proof")
            if not support and support_provenance_sha256 is not None:
                raise ArchiveSpanError("support proof on regular archive asset")
            if not complete:
                asset.update(
                    written_frames=frames,
                    terminal_status="incomplete",
                    unknown_reason="writer terminal failed",
                    audio_sha256=None,
                    audio_identity=None,
                    **({"provenance_sha256": None} if support else {}),
                )
                try:
                    self._publish()
                    self._terminal_assets.add(stem)
                except Exception:
                    asset.update(
                        terminal_status="incomplete",
                        unknown_reason="registry commit failed",
                    )
                    raise
                self._publish_mixed()
                return
            if stem in self._sealing_assets:
                raise ArchiveUnavailableError("asset seal already in progress")
            self._sealing_assets.add(stem)
            snapshot = dict(asset)
            snapshot["contexts"] = list(asset["contexts"])

        audio_identity = None
        try:
            path = _closed_asset_path(self.session.session_dir, snapshot, frames)
            audio_identity = _asset_identity(self.session.session_dir, snapshot, path)
        except ArchiveSpanError:
            # Capture remains complete and readable; post-call seeking fails
            # closed when this lightweight stop-time witness is unavailable.
            logging.getLogger(__name__).warning(
                "Audio asset identity unavailable for %s", stem, exc_info=True
            )
        except BaseException:
            with self.session._mutation_lock:
                self._sealing_assets.discard(stem)
            raise

        with self.session._mutation_lock:
            self._sealing_assets.discard(stem)
            asset = self.assets[stem]
            if (
                asset["terminal_status"] != "writing"
                or asset["contexts"] != snapshot["contexts"]
                or asset["written_frames"] > frames
            ):
                asset.update(
                    terminal_status="incomplete",
                    unknown_reason="asset changed during close identity pin",
                    audio_sha256=None,
                    audio_identity=None,
                    **({"provenance_sha256": None} if support else {}),
                )
                with contextlib.suppress(Exception):
                    self._publish()
                raise ArchiveUnavailableError("asset changed during close identity pin")
            asset.update(
                written_frames=frames,
                terminal_status="complete",
                unknown_reason=None,
                audio_sha256=None,
                audio_identity=audio_identity,
                **({"provenance_sha256": support_provenance_sha256} if support else {}),
            )
            try:
                self._publish()
                self._terminal_assets.add(stem)
            except Exception:
                asset.update(
                    terminal_status="incomplete",
                    unknown_reason="registry commit failed",
                    audio_sha256=None,
                    audio_identity=None,
                    **({"provenance_sha256": None} if support else {}),
                )
                raise
        if complete and alignment is not None:
            self._publish_alignment(asset, alignment)
        if complete and capture_gain is not None:
            self._publish_capture_gain(asset, capture_gain)
        if complete:
            self._publish_mixed()

    def _publish_mixed(self):
        """Best effort: rederive the Mixed playback verdict from every asset
        finished so far; a failed write removes any earlier verdict."""
        from .mixed_alignment import publish_mixed_alignment

        try:
            publish_mixed_alignment(
                self.session.session_dir,
                self.recording_id,
                [
                    asset
                    for asset in self.assets.values()
                    if asset.get("asset_role") != SUPPORT_ROLE
                ],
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

    def _publish_capture_gain(self, asset, capture_gain):
        """Best effort: a failed sidecar leaves this asset without gain metadata,
        never the registry or audio unavailable."""
        from scarecrow.capture_gain import publish_capture_gain

        stem = asset["audio_asset_id"]
        try:
            self._gain[stem] = capture_gain.snapshot(asset)
            publish_capture_gain(
                self.session.session_dir,
                self.recording_id,
                self._gain.values(),
            )
        except Exception:
            self._gain.pop(stem, None)
            logging.getLogger(__name__).warning(
                "Capture gain sidecar not written for %s", stem, exc_info=True
            )
