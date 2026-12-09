"""
Module logger, WAV segment/file durability checks, capture directory layout, and final
audio path resolution.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import struct
from datetime import datetime  # noqa: F401
from pathlib import Path

from .archive_spans import ArchiveSpanError, failed_start_assets

log = logging.getLogger("scarecrow.session")


def segment_wav_is_incomplete(wav_path: Path) -> bool:
    """True if a `.incomplete` marker sits next to *wav_path*.

    A marker present means the writer never durably closed the WAV.
    """
    return wav_path.with_name(wav_path.name + ".incomplete").exists()


def wav_is_durably_closed_and_readable(wav_path: Path) -> bool:
    """Return whether *wav_path* is a complete, structurally readable WAV.

    Recovery must not infer a completed capture from a plausible filename or a
    WAV header alone.  A sibling ``.incomplete``/``.partial`` sentinel wins,
    and the RIFF extent and every contained chunk must fit the actual file.
    This deliberately does not decode audio: it validates the durable
    container boundary before the normal pipeline performs its own decoding.
    """
    if (
        segment_wav_is_incomplete(wav_path)
        or wav_path.with_name(wav_path.name + ".partial").exists()
    ):
        return False
    try:
        info = wav_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return False
        size = info.st_size
        if size < 12:
            return False
        with wav_path.open("rb") as handle:
            header = handle.read(12)
            if len(header) != 12 or header[:4] != b"RIFF" or header[8:] != b"WAVE":
                return False
            if struct.unpack("<I", header[4:8])[0] + 8 != size:
                return False
            offset = 12
            has_format = False
            has_data = False
            while offset < size:
                chunk_header = handle.read(8)
                if len(chunk_header) != 8:
                    return False
                chunk_id = chunk_header[:4]
                chunk_size = struct.unpack("<I", chunk_header[4:])[0]
                data_end = offset + 8 + chunk_size
                padded_end = data_end + (chunk_size & 1)
                if data_end > size or padded_end > size:
                    return False
                if chunk_id == b"fmt ":
                    if chunk_size < 16:
                        return False
                    has_format = True
                elif chunk_id == b"data":
                    has_data = True
                handle.seek(chunk_size + (chunk_size & 1), os.SEEK_CUR)
                offset = padded_end
            return offset == size and has_format and has_data
    except OSError:
        return False


_UNSET: object = object()


def is_never_produced_stub(path: Path, *, failed_starts: object = _UNSET) -> bool:
    """True for a registered failed-start WAV stub with an incomplete marker.

    A zero-frame RIFF header can only be ignored when the durable archive
    registry independently records the matching asset's failed start. Loops
    may pass ``failed_starts`` (the result of ``failed_start_assets``) to avoid
    re-reading the registry once per file.
    """
    path = Path(path)
    try:
        marker_info = path.with_name(path.name + ".incomplete").lstat()
    except OSError:
        return False
    if not stat.S_ISREG(marker_info.st_mode):
        return False
    match = re.fullmatch(r"(audio(?:_sys)?(?:_seg[1-9][0-9]*)?)\.wav", path.name)
    if match is None:
        return False
    failed = failed_starts
    if failed is _UNSET:
        try:
            failed = failed_start_assets(path.parent)
        except ArchiveSpanError:
            return False
    if failed is None or match.group(1) not in failed:
        return False
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size < 44:
            return False
        with path.open("rb") as handle:
            header = handle.read(12)
            if (
                len(header) != 12
                or header[:4] != b"RIFF"
                or header[8:] != b"WAVE"
                or struct.unpack("<I", header[4:8])[0] + 8 != info.st_size
            ):
                return False
            offset, has_format, empty_data = 12, False, False
            while offset < info.st_size:
                chunk = handle.read(8)
                if len(chunk) != 8:
                    return False
                chunk_size = struct.unpack("<I", chunk[4:])[0]
                end = offset + 8 + chunk_size + (chunk_size & 1)
                if end > info.st_size:
                    return False
                if chunk[:4] == b"fmt ":
                    if chunk_size < 16:
                        return False
                    has_format = True
                elif chunk[:4] == b"data":
                    if chunk_size != 0:
                        return False
                    empty_data = True
                handle.seek(chunk_size + (chunk_size & 1), os.SEEK_CUR)
                offset = end
            return offset == info.st_size and has_format and empty_data
    except (OSError, struct.error):
        return False


def durable_wav_capture_layout(session_dir: Path) -> tuple[int, bool] | None:
    """Return ``(segments, has_system_audio)`` for safe interrupted recovery.

    The union of microphone and system-audio segments must be contiguous from
    one. Missing channel files are permitted only when they are registered
    failed starts, or when no archive registry exists. Returning ``None`` is
    intentionally non-mutating: callers keep the interrupted row visible and
    ask for manual recovery.
    """
    mic_segments: set[int] = set()
    sys_segments: set[int] = set()
    mic_pattern = re.compile(r"audio(?:_seg([1-9][0-9]*))?\.wav\Z")
    sys_pattern = re.compile(r"audio_sys(?:_seg([1-9][0-9]*))?\.wav\Z")
    try:
        entries = list(session_dir.iterdir())
    except OSError:
        return None
    try:
        failed_starts = failed_start_assets(session_dir)
    except ArchiveSpanError:
        return None
    for entry in entries:
        if not entry.name.startswith("audio") or not entry.name.endswith(
            (".incomplete", ".partial", ".tmp")
        ):
            continue
        if entry.name.endswith(".wav.incomplete") and is_never_produced_stub(
            entry.with_name(entry.name[: -len(".incomplete")]),
            failed_starts=failed_starts,
        ):
            continue
        return None
    for entry in entries:
        if match := mic_pattern.fullmatch(entry.name):
            suffix = match.group(1)
            if suffix is None or (segment := int(suffix)) >= 2:
                mic_segments.add(segment if suffix is not None else 1)
        elif match := sys_pattern.fullmatch(entry.name):
            suffix = match.group(1)
            if suffix is None or (segment := int(suffix)) >= 2:
                sys_segments.add(segment if suffix is not None else 1)
    all_segments = mic_segments | sys_segments
    if not all_segments or len(all_segments) != max(all_segments):
        return None
    mic_stubs: set[int] = set()
    sys_stubs: set[int] = set()
    for segment in mic_segments:
        name = "audio.wav" if segment == 1 else f"audio_seg{segment}.wav"
        path = session_dir / name
        if is_never_produced_stub(path, failed_starts=failed_starts):
            mic_stubs.add(segment)
        elif not wav_is_durably_closed_and_readable(path):
            return None
    for segment in sys_segments:
        name = "audio_sys.wav" if segment == 1 else f"audio_sys_seg{segment}.wav"
        path = session_dir / name
        if is_never_produced_stub(path, failed_starts=failed_starts):
            sys_stubs.add(segment)
        elif not wav_is_durably_closed_and_readable(path):
            return None

    if failed_starts is not None:
        for segment in all_segments:
            mic_asset = "audio" if segment == 1 else f"audio_seg{segment}"
            sys_asset = "audio_sys" if segment == 1 else f"audio_sys_seg{segment}"
            if segment not in mic_segments and mic_asset not in failed_starts:
                return None
            if segment not in sys_segments and sys_asset not in failed_starts:
                return None
    return max(all_segments), bool(sys_segments - sys_stubs)


def sparse_capture_layout_warning(session_dir: Path) -> str | None:
    """Describe missing per-channel files in an accepted sparse WAV layout."""
    mic_segments: set[int] = set()
    sys_segments: set[int] = set()
    for entry in session_dir.iterdir():
        if match := re.fullmatch(r"audio(?:_seg([1-9][0-9]*))?\.wav", entry.name):
            mic_segments.add(int(match.group(1) or "1"))
        elif match := re.fullmatch(r"audio_sys(?:_seg([1-9][0-9]*))?\.wav", entry.name):
            sys_segments.add(int(match.group(1) or "1"))
    all_segments = mic_segments | sys_segments
    if not all_segments:
        return None
    try:
        failed_starts = failed_start_assets(session_dir)
    except ArchiveSpanError:
        failed_starts = None
    mic_stubs = {
        segment
        for segment in mic_segments
        if is_never_produced_stub(
            session_dir / ("audio.wav" if segment == 1 else f"audio_seg{segment}.wav"),
            failed_starts=failed_starts,
        )
    }
    sys_stubs = {
        segment
        for segment in sys_segments
        if is_never_produced_stub(
            session_dir
            / ("audio_sys.wav" if segment == 1 else f"audio_sys_seg{segment}.wav"),
            failed_starts=failed_starts,
        )
    }
    missing = []
    for channel, present in (
        ("audio", mic_segments - mic_stubs),
        ("audio_sys", sys_segments - sys_stubs),
    ):
        for segment in sorted(all_segments - present):
            stem = channel if segment == 1 else f"{channel}_seg{segment}"
            missing.append(f"{stem}.wav")
    return (
        "Recovery accepted missing audio segments: " + ", ".join(missing)
        if missing
        else None
    )


def resolve_audio_path(session_dir: Path, channel: str, segment: int) -> Path | None:
    """Canonical audio file for (channel, segment): a complete `.flac` if
    present, else the `.wav`.

    Never returns an in-progress `.flac.tmp`. Returns None if neither exists.
    `channel` is "mic" or "sys"; `segment` is 1-based.
    """
    if channel == "mic":
        stem = "audio" if segment == 1 else f"audio_seg{segment}"
    elif channel == "sys":
        stem = "audio_sys" if segment == 1 else f"audio_sys_seg{segment}"
    else:
        raise ValueError(f"Unknown channel: {channel!r}")

    flac_path = session_dir / f"{stem}.flac"  # layout-ok: root: capture audio
    if flac_path.exists():
        return flac_path
    wav_path = session_dir / f"{stem}.wav"  # layout-ok: root: capture audio
    if wav_path.exists():
        if is_never_produced_stub(wav_path):
            return None
        return wav_path
    return None
