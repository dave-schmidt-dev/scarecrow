"""Fail-closed file access and identity seals for archive assets."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time

from scarecrow.session_layout import (
    audio_asset_dir,
    open_state_dir_fd,
    support_provenance_path,
)

ASSET_RE = re.compile(r"(audio(?:_sys)?)(?:_seg([2-9]|[1-9][0-9]+))?\Z")
SUPPORT_ASSET_RE = re.compile(r"(aec_near_input)(?:_seg([2-9]|[1-9][0-9]+))?\Z")
SUPPORT_ROLE = "aec_near_support"
SUPPORT_PROVENANCE_SUFFIX = ".provenance.jsonl"
SUPPORT_PROVENANCE_SCHEMA = "scarecrow.aec_near_support.v1"
MAX_SUPPORT_PROVENANCE_BYTES = 128 * 1024 * 1024
MAX_SEAL_ASSET_BYTES = 16 * 1024**3
SEAL_BLOCK_BYTES = 1024 * 1024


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
    if not (ASSET_RE.fullmatch(stem) or SUPPORT_ASSET_RE.fullmatch(stem)):
        raise ArchiveSpanError("invalid asset identity")
    return stem


def asset_path(directory, asset):
    """Resolve a registered WAV/FLAC after checking its declared format."""
    stem = asset["audio_asset_id"]
    asset_dir = audio_asset_dir(directory, stem)
    candidates = [asset_dir / (stem + suffix) for suffix in (".wav", ".flac")]
    for candidate in candidates:
        if candidate.is_symlink():
            raise ArchiveSpanError("symlink audio asset")
        if candidate.with_name(candidate.name + ".incomplete").exists():
            raise ArchiveUnavailableError("incomplete audio marker")
    existing = [path for path in candidates if path.is_file()]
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


def closed_asset_path(directory, asset, frames):
    """Resolve a writer-closed asset while its incomplete marker still exists."""
    stem = asset["audio_asset_id"]
    asset_dir = audio_asset_dir(directory, stem)
    candidates = [asset_dir / (stem + suffix) for suffix in (".wav", ".flac")]
    if any(path.is_symlink() for path in candidates):
        raise ArchiveUnavailableError("audio asset is not a regular file")
    existing = [path for path in candidates if path.is_file()]
    if len(existing) != 1:
        raise ArchiveUnavailableError("closed audio asset identity is ambiguous")
    path = existing[0]
    import soundfile as sf

    try:
        info = sf.info(path)
    except (OSError, RuntimeError) as exc:
        raise ArchiveUnavailableError("closed audio asset is unreadable") from exc
    if (
        info.frames != frames
        or info.samplerate != asset["sample_rate"]
        or info.channels != len(asset["channel_layout"])
    ):
        raise ArchiveUnavailableError("closed audio asset extent mismatch")
    return path


def _open_asset_file(directory, asset, path):
    """Open one known archive asset through no-follow directory descriptors."""
    opened = []
    try:
        recording_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.append(recording_fd)
        if not stat.S_ISDIR(os.fstat(recording_fd).st_mode):
            raise ArchiveUnavailableError("recording directory unavailable")
        if asset.get("asset_role") == SUPPORT_ROLE:
            state_fd = open_state_dir_fd(recording_fd)
            opened.append(state_fd)
            if not stat.S_ISDIR(os.fstat(state_fd).st_mode):
                raise ArchiveUnavailableError("support directory unavailable")
            directory_fd = state_fd
        else:
            directory_fd = recording_fd

        expected_dir = audio_asset_dir(directory, asset["audio_asset_id"])
        if path.parent != expected_dir or path.suffix not in {".wav", ".flac"}:
            raise ArchiveUnavailableError("audio asset path mismatch")
        name = path.name
        before_path = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if not stat.S_ISREG(before_path.st_mode):
            raise ArchiveUnavailableError("audio asset is not a regular file")
        fd = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
        opened.append(fd)
        return fd, directory_fd, name, opened
    except Exception:
        for fd in reversed(opened):
            os.close(fd)
        raise


def _identity(value):
    return [
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    ]


def asset_identity(directory, asset, path):
    """Return the exact closed-file witness without reading its contents."""
    fd, directory_fd, name, opened = _open_asset_file(directory, asset, path)
    try:
        before = os.fstat(fd)
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or _identity(before) != _identity(current)
            or _identity(before) != _identity(os.fstat(fd))
        ):
            raise ArchiveUnavailableError("audio asset changed during identity pin")
        return _identity(before)
    except OSError as exc:
        raise ArchiveUnavailableError("audio asset identity unavailable") from exc
    finally:
        for opened_fd in reversed(opened):
            os.close(opened_fd)


def seal_asset_sha256(
    directory, asset, path, expected_identity, *, deadline, max_bytes
):
    """Hash a closed asset only while its pinned identity remains unchanged."""
    fd, directory_fd, name, opened = _open_asset_file(directory, asset, path)
    try:
        before = os.fstat(fd)
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or _identity(before) != expected_identity
            or _identity(before) != _identity(current)
            or before.st_size > max_bytes
            or before.st_size > MAX_SEAL_ASSET_BYTES
        ):
            raise ArchiveUnavailableError("audio asset no longer matches its seal")
        digest = hashlib.sha256()
        while block := os.read(fd, SEAL_BLOCK_BYTES):
            digest.update(block)
            if time.monotonic() > deadline:
                raise ArchiveUnavailableError("audio asset seal time bound exceeded")
        after = os.fstat(fd)
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            _identity(before) != _identity(after)
            or _identity(before) != _identity(current)
            or _identity(before) != expected_identity
        ):
            raise ArchiveUnavailableError("audio asset changed during seal")
        return digest.hexdigest()
    except ArchiveSpanError:
        raise
    except OSError as exc:
        raise ArchiveUnavailableError("audio asset seal unavailable") from exc
    finally:
        for opened_fd in reversed(opened):
            os.close(opened_fd)


def validate_support_provenance(directory, asset, recording_id):
    """Bind the recognized support WAV to its bounded, typed sidecar digest."""
    path = support_provenance_path(directory, asset["audio_asset_id"])
    recording_fd = directory_fd = fd = None
    try:
        recording_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        directory_fd = open_state_dir_fd(recording_fd)
        if not stat.S_ISDIR(os.fstat(directory_fd).st_mode):
            raise ArchiveUnavailableError("support provenance sidecar unavailable")
        fd = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ArchiveUnavailableError("support provenance sidecar unavailable")
        size = before.st_size
        if size <= 0 or size > MAX_SUPPORT_PROVENANCE_BYTES:
            raise ArchiveSpanError("support provenance capacity exceeded")
        digest = hashlib.sha256()
        header = bytearray()
        total_bytes = 0
        with os.fdopen(fd, "rb") as handle:
            fd = None
            first = handle.readline(64 * 1024 + 1)
            if len(first) > 64 * 1024 or not first.endswith(b"\n"):
                raise ArchiveSpanError("invalid support provenance header")
            header.extend(first)
            digest.update(first)
            total_bytes = len(first)
            while block := handle.read(1024 * 1024):
                total_bytes += len(block)
                if total_bytes > MAX_SUPPORT_PROVENANCE_BYTES:
                    raise ArchiveSpanError("support provenance capacity exceeded")
                digest.update(block)
            if total_bytes != size or handle.read(1):
                raise ArchiveSpanError("support provenance changed during read")
            after = os.fstat(handle.fileno())
            if (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            ) != (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ):
                raise ArchiveSpanError("support provenance changed during read")
        value = json.loads(header)
        input_rate = value.get("input_rate") if isinstance(value, dict) else None
        integer_ratio = value.get("integer_ratio") if isinstance(value, dict) else None
        if (
            not isinstance(value, dict)
            or value.get("type") != "header"
            or value.get("schema") != SUPPORT_PROVENANCE_SCHEMA
            or value.get("asset_role") != SUPPORT_ROLE
            or value.get("recording_id") != recording_id
            or value.get("audio_asset_id") != asset["audio_asset_id"]
            or type(input_rate) is not int
            or input_rate < 16000
            or input_rate % 16000
            or value.get("apm_rate") != 16000
            or type(integer_ratio) is not int
            or integer_ratio < 1
            or integer_ratio != input_rate // 16000
            or digest.hexdigest() != asset["provenance_sha256"]
        ):
            raise ArchiveSpanError("support provenance binding mismatch")
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        if isinstance(exc, ArchiveSpanError):
            raise
        raise ArchiveSpanError("invalid support provenance sidecar") from exc
    finally:
        if fd is not None:
            os.close(fd)
        if directory_fd is not None:
            os.close(directory_fd)
        if recording_fd is not None:
            os.close(recording_fd)
