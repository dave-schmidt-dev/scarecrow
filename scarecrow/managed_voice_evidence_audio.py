"""Exact, path-free source bindings for managed voice evidence."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf

from .managed_voice_evidence_overlap import EvidenceOverlapError, archive_overlap_digest
from .recording_audio_seek import RecordingAudioSeekProjector
from .session.archive_asset_files import _open_asset_file
from .session.archive_spans import ArchiveSpanError, canonical_asset_id
from .session_layout import audio_asset_dir, open_state_dir_fd
from .source_sample_clock import canonical_digest
from .voice_excerpt_audio import (
    ALLOWED_RATES,
    MAX_SECONDS,
    CanonicalPCM,
    PCMMetadata,
)

MAX_ASSET_BYTES = 16 * 1024**3
MAX_HASH_SECONDS = 15.0
_READ_BYTES = 1024 * 1024


class EvidenceSourceError(ValueError):
    """An exact recording source cannot safely authorize a voice sample."""


@dataclass(frozen=True)
class AudioEvidence:
    """Current exact source frames and their path-free integrity binding."""

    source: str
    segment_id: str
    audio_asset_id: str
    start_frame: int
    end_frame: int
    sample_rate: int
    channels: int
    source_audio_sha256: str
    stored_asset_sha256: str
    source_audio_identity: tuple[int, ...]
    stored_asset_identity: tuple[int, ...]
    turn_audio_map_digest: str
    overlap_status: str
    precision: str
    canonical_pcm: CanonicalPCM

    @property
    def frame_count(self) -> int:
        """Number of complete source frames in this exact span."""
        return self.end_frame - self.start_frame


def _identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _sha(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _hash_fd(fd: int, *, check=None) -> str:
    """Hash one pinned, bounded regular file without following its path."""
    checkpoint = check or (lambda: None)
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_ASSET_BYTES:
        raise EvidenceSourceError("source audio is not a bounded regular file")
    deadline = time.monotonic() + MAX_HASH_SECONDS
    digest = hashlib.sha256()
    offset = 0
    while offset < before.st_size:
        checkpoint()
        if time.monotonic() > deadline:
            raise EvidenceSourceError("source audio verification exceeded its bound")
        block = os.pread(fd, min(_READ_BYTES, before.st_size - offset), offset)
        if not block:
            raise EvidenceSourceError("source audio changed during verification")
        digest.update(block)
        offset += len(block)
    checkpoint()
    after = os.fstat(fd)
    if offset != before.st_size or _identity(before) != _identity(after):
        raise EvidenceSourceError("source audio changed during verification")
    return digest.hexdigest()


def _decode_fd(fd: int, *, start: int, end: int, check=None) -> CanonicalPCM:
    """Decode only the requested frames from the already opened source file."""
    checkpoint = check or (lambda: None)
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        raise EvidenceSourceError("invalid exact source frame span")
    duplicate = os.dup(fd)
    with os.fdopen(duplicate, "rb", closefd=True) as source_file:
        try:
            with sf.SoundFile(source_file, mode="r") as source:
                rate, channels, frames = (
                    source.samplerate,
                    source.channels,
                    source.frames,
                )
                if rate not in ALLOWED_RATES:
                    raise EvidenceSourceError("unsupported source sample rate")
                if channels not in (1, 2):
                    raise EvidenceSourceError("unsupported source channel count")
                if end > frames or end - start > MAX_SECONDS * rate:
                    raise EvidenceSourceError("source frame span is outside its bounds")
                checkpoint()
                source.seek(start)
                samples = source.read(
                    frames=end - start, dtype="float32", always_2d=True
                )
                checkpoint()
        except (OSError, RuntimeError) as exc:
            raise EvidenceSourceError("source audio could not be decoded") from exc
    if samples.shape != (end - start, channels) or not np.isfinite(samples).all():
        raise EvidenceSourceError("source audio returned invalid frames")
    data = samples.astype("<f4", copy=False).tobytes(order="C")
    metadata = PCMMetadata(
        source_start_frame=start,
        frame_count=end - start,
        sample_rate=rate,
        channels=channels,
        total_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
    checkpoint()
    return CanonicalPCM(metadata, data)


def _import_overlap_digest(projector, entry) -> str:
    """Use the validated import receipt's ordered, non-overlapping ranges."""
    receipt = projector._import_receipt
    if not isinstance(receipt, dict) or projector._import_reason is not None:
        raise EvidenceSourceError("audio import receipt is unavailable")
    line_index = entry.line_index
    events = projector._import_events
    if type(line_index) is not int or line_index not in events:
        raise EvidenceSourceError("imported transcript line is unanchored")
    return canonical_digest(
        {
            "recording_id": receipt.get("recording_id"),
            "transcript_sha256": receipt.get("transcript_sha256"),
            "audio_sha256": receipt.get("audio_sha256"),
            "frames": receipt.get("frames"),
            "sample_rate": receipt.get("sample_rate"),
            "events": receipt.get("transcript_events"),
        }
    )


def _open_import_file(session: Path):
    """Open the one receipt-defined imported audio file without following links."""
    from scarecrow.audio_import_receipt import AUDIO_FILENAME

    root_fd = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        before_path = os.stat(AUDIO_FILENAME, dir_fd=root_fd, follow_symlinks=False)
        if not stat.S_ISREG(before_path.st_mode):
            raise EvidenceSourceError("imported source audio is not a regular file")
        fd = os.open(
            AUDIO_FILENAME,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=root_fd,
        )
        before = os.fstat(fd)
        current = os.stat(AUDIO_FILENAME, dir_fd=root_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or _identity(before) != _identity(before_path)
            or _identity(before) != _identity(current)
        ):
            os.close(fd)
            raise EvidenceSourceError("imported source audio changed while opening")
        return fd, root_fd, AUDIO_FILENAME, before
    except BaseException:
        os.close(root_fd)
        raise


def _open_capture_file(session: Path, projector, item: dict):
    """Open one registry asset through no-follow recording/state descriptors."""
    audio_map = projector._audio_map
    registry = getattr(audio_map, "_registry", None)
    if not isinstance(registry, dict):
        raise EvidenceSourceError("archive registry is unavailable")
    asset_id = canonical_asset_id(item.get("audio_asset_id"))
    asset = next(
        (
            candidate
            for candidate in registry.get("assets", [])
            if candidate.get("audio_asset_id") == asset_id
        ),
        None,
    )
    if not isinstance(asset, dict) or asset.get("terminal_status") != "complete":
        raise EvidenceSourceError("archive audio asset is not complete")
    recording_fd = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directory_fd = (
            open_state_dir_fd(recording_fd)
            if asset.get("asset_role") == "aec_near_support"
            else os.dup(recording_fd)
        )
        try:
            names = (asset_id + ".wav", asset_id + ".flac")
            found = []
            for candidate in names:
                try:
                    os.stat(
                        candidate + ".incomplete",
                        dir_fd=directory_fd,
                        follow_symlinks=False,
                    )
                except FileNotFoundError:
                    pass
                else:
                    raise EvidenceSourceError("archive audio asset is incomplete")
                try:
                    info = os.stat(
                        candidate, dir_fd=directory_fd, follow_symlinks=False
                    )
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise EvidenceSourceError(
                        "archive audio asset is not a regular file"
                    )
                found.append(candidate)
            if len(found) != 1:
                raise EvidenceSourceError("archive audio asset identity is ambiguous")
            path = audio_asset_dir(session, asset_id) / found[0]
        finally:
            os.close(directory_fd)
    finally:
        os.close(recording_fd)
    fd, directory_fd, name, opened = _open_asset_file(session, asset, path)
    before = os.fstat(fd)
    current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    if (
        not stat.S_ISREG(before.st_mode)
        or _identity(before) != _identity(current)
        or before.st_size > MAX_ASSET_BYTES
    ):
        for item_fd in reversed(opened):
            os.close(item_fd)
        raise EvidenceSourceError("archive audio asset changed while opening")
    return asset, path, fd, opened, before


def resolve_audio_evidence(
    store,
    recording_id: str,
    entry,
    document,
    *,
    check=None,
    verify_full_audio: bool = True,
) -> AudioEvidence:
    """Resolve and decode one exact, current source span for an entry."""
    if type(verify_full_audio) is not bool:
        raise EvidenceSourceError("audio verification mode is invalid")
    checkpoint = check or (lambda: None)
    session = store.validate_address(recording_id)
    if session.is_symlink() or not session.is_dir():
        raise EvidenceSourceError("recording source is unavailable")
    projector = RecordingAudioSeekProjector(
        session, recording_id, document.source_sha256
    )
    try:
        projection = projector.for_entry(entry.to_dict())
    except (OSError, ValueError, TypeError, KeyError, ArchiveSpanError) as exc:
        raise EvidenceSourceError("recording audio projection failed") from exc
    target = projection.get("audio_seek") if isinstance(projection, dict) else None
    if not isinstance(target, dict) or target.get("status") != "seekable":
        reason = (
            target.get("reason", target.get("status", "unknown"))
            if isinstance(target, dict)
            else "unavailable"
        )
        raise EvidenceSourceError(f"source has no verified seekable span ({reason})")
    ranges = target.get("ranges")
    if (
        not isinstance(ranges, list)
        or len(ranges) != 1
        or not isinstance(ranges[0], dict)
    ):
        raise EvidenceSourceError("source span is ambiguous or split across ranges")
    item = ranges[0]
    if (
        item.get("source") not in {None, entry.source}
        or target.get("source") != entry.source
        or item.get("audio_asset_id") is None
        or type(item.get("start_frame")) is not int
        or type(item.get("end_frame")) is not int
        or type(item.get("sample_rate")) is not int
        or item["start_frame"] < 0
        or item["end_frame"] <= item["start_frame"]
    ):
        raise EvidenceSourceError("source range identity is ambiguous")
    if entry.entry_id != f"line_{entry.line_index}":
        raise EvidenceSourceError("source entry is not an original transcript line")

    if projector._import_receipt is not None or projector._import_reason is not None:
        if not entry.is_audio_import:
            raise EvidenceSourceError("import receipt does not match recording source")
        from scarecrow.audio_import_receipt import validate_audio_import

        try:
            receipt = validate_audio_import(
                session,
                verify_audio=verify_full_audio,
                include_transcript_events=True,
            )
        except (OSError, ValueError, TypeError) as exc:
            raise EvidenceSourceError(
                "audio import receipt failed verification"
            ) from exc
        if (
            receipt.get("recording_id") != recording_id
            or receipt.get("transcript_sha256") != document.source_sha256
            or receipt.get("audio_sha256") != item.get("audio_sha256")
            or entry.line_index >= len(receipt.get("transcript_events", []))
        ):
            raise EvidenceSourceError("audio import source binding changed")
        raw_event = receipt["transcript_events"][entry.line_index]
        if (
            raw_event.get("type") != "transcript"
            or raw_event.get("source") != entry.source
            or raw_event.get("import_audio_range")
            != {
                "start_frame": item["start_frame"],
                "end_frame": item["end_frame"],
                "precision": "word_timed"
                if target.get("precision") == "exact"
                else "stt_chunk",
            }
        ):
            raise EvidenceSourceError("audio import transcript range changed")
        turn_digest = _import_overlap_digest(projector, entry)
        fd, directory_fd, name, before = _open_import_file(session)
        opened = [directory_fd, fd]
        path = session / name
        asset = None
        asset_id = "audio_sys"
        segment_id = "1"
        source_sha = receipt["audio_sha256"]
        source_identity_value = list(_identity(before))
        stored_sha = source_sha
    else:
        audio_map = projector._audio_map
        if audio_map is None or not audio_map.available:
            raise EvidenceSourceError("authoritative turn-to-audio map is unavailable")
        turn = audio_map.turn(f"line-{entry.line_index}")
        if (
            turn is None
            or turn.get("status") != "exact"
            or len(turn.get("ranges", [])) != 1
            or turn.get("source") != entry.source
            or audio_map.source_digest_for_turn(f"line-{entry.line_index}")
            != entry.source_digest
        ):
            raise EvidenceSourceError("source turn is incomplete or ambiguous")
        if item.get("audio_asset_id") != turn["ranges"][0].get("audio_asset_id"):
            raise EvidenceSourceError("audio seek projection changed asset identity")
        from scarecrow.poststop_speaker_reconciliation import (
            qualified_archive_turns,
        )

        try:
            qualified = qualified_archive_turns(session, recording_id, document.entries)
        except (OSError, ValueError, TypeError, KeyError, ArchiveSpanError) as exc:
            raise EvidenceSourceError("post-stop source reconciliation failed") from exc
        proof = qualified.get("qualified", {}).get(entry.entry_id)
        if proof is None or proof.get("source_digest") != entry.source_digest:
            raise EvidenceSourceError("post-stop source span is not qualified")
        try:
            turn_digest = archive_overlap_digest(
                session, audio_map.recording_id, audio_map, entry, qualified
            )
        except EvidenceOverlapError as exc:
            raise EvidenceSourceError(str(exc)) from exc
        asset, path, fd, opened, before = _open_capture_file(session, projector, item)
        directory_fd = opened[-2]
        name = path.name
        asset_id = asset["audio_asset_id"]
        segment_id = asset["segment_id"]
        source_identity_value = asset.get("audio_identity")
        if path.suffix == ".flac":
            from scarecrow.session.audio_compaction import _load_record, _valid_entry

            record = _load_record(session)
            compacted = (record or {}).get("assets", {}).get(asset_id)
            if not _valid_entry(compacted):
                raise EvidenceSourceError("compacted source has no valid receipt")
            if (
                item.get("audio_sha256") != compacted["original"]["sha256"]
                or before.st_size != compacted["flac"]["byte_count"]
            ):
                raise EvidenceSourceError("compacted source identity changed")
            source_sha = compacted["original"]["sha256"]
            stored_sha = compacted["flac"]["sha256"]
            source_identity_value = compacted["original"]["descriptor"]
            if item.get("audio_sha256") != source_sha:
                raise EvidenceSourceError("compacted source digest changed")
        else:
            source_sha = asset.get("audio_sha256")
            stored_sha = source_sha
            if item.get("audio_sha256") != source_sha:
                raise EvidenceSourceError("archive audio seek digest changed")
            if (
                not _sha(source_sha)
                or not isinstance(source_identity_value, list)
                or len(source_identity_value) != 5
            ):
                raise EvidenceSourceError("archive source lacks a durable digest")

    try:
        checkpoint()
        stored_identity = _identity(before)
        if verify_full_audio:
            actual_stored_sha = _hash_fd(fd, check=checkpoint)
            if actual_stored_sha != stored_sha:
                raise EvidenceSourceError("source audio digest changed")
        current = os.fstat(fd)
        now_path = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            _identity(current) != stored_identity
            or _identity(now_path) != stored_identity
        ):
            raise EvidenceSourceError("source audio changed during verification")
        pcm = _decode_fd(
            fd,
            start=item["start_frame"],
            end=item["end_frame"],
            check=checkpoint,
        )
        if pcm.metadata.sample_rate != item["sample_rate"]:
            raise EvidenceSourceError("source audio format changed")
        after = os.fstat(fd)
        path_after = os.stat(
            name,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
        if (
            _identity(after) != stored_identity
            or _identity(path_after) != stored_identity
        ):
            raise EvidenceSourceError("source audio changed during decode")
        if entry.is_audio_import:
            # Import receipts bind raw file bytes; current range audio must also
            # remain stable across the exact decode.
            pass
        elif path.suffix != ".flac" and list(stored_identity) != asset.get(
            "audio_identity"
        ):
            raise EvidenceSourceError("archive source close witness changed")
        return AudioEvidence(
            source=entry.source,
            segment_id=str(segment_id),
            audio_asset_id=asset_id,
            start_frame=item["start_frame"],
            end_frame=item["end_frame"],
            sample_rate=item["sample_rate"],
            channels=pcm.metadata.channels,
            source_audio_sha256=source_sha,
            stored_asset_sha256=stored_sha,
            source_audio_identity=tuple(source_identity_value),
            stored_asset_identity=stored_identity,
            turn_audio_map_digest=turn_digest,
            overlap_status="no_overlap",
            precision=str(target.get("precision") or "exact"),
            canonical_pcm=pcm,
        )
    finally:
        for opened_fd in reversed(opened):
            os.close(opened_fd)
