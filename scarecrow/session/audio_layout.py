"""
Module logger, WAV segment/file durability checks, capture directory layout, and final
audio path resolution.
"""

from __future__ import annotations

import logging
import os
import re
import struct
from datetime import datetime  # noqa: F401
from pathlib import Path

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
        size = wav_path.stat().st_size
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


def durable_wav_capture_layout(session_dir: Path) -> tuple[int, bool] | None:
    """Return ``(segments, has_system_audio)`` for safe interrupted recovery.

    The complete WAV topology is derived only when the microphone segments are
    contiguous from one and every present system-audio segment matches it.
    Returning ``None`` is intentionally non-mutating: callers keep the
    interrupted row visible and ask for manual recovery.
    """
    mic_segments: set[int] = set()
    sys_segments: set[int] = set()
    mic_pattern = re.compile(r"audio(?:_seg([1-9][0-9]*))?\.wav\Z")
    sys_pattern = re.compile(r"audio_sys(?:_seg([1-9][0-9]*))?\.wav\Z")
    try:
        entries = list(session_dir.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.is_file():
            continue
        if match := mic_pattern.fullmatch(entry.name):
            suffix = match.group(1)
            if suffix is None or (segment := int(suffix)) >= 2:
                mic_segments.add(segment if suffix is not None else 1)
        elif match := sys_pattern.fullmatch(entry.name):
            suffix = match.group(1)
            if suffix is None or (segment := int(suffix)) >= 2:
                sys_segments.add(segment if suffix is not None else 1)
    ordered_mic_segments = sorted(mic_segments)
    if not ordered_mic_segments or any(
        segment != expected
        for expected, segment in enumerate(ordered_mic_segments, start=1)
    ):
        return None
    if sys_segments and sys_segments != mic_segments:
        return None
    for segment in mic_segments:
        name = "audio.wav" if segment == 1 else f"audio_seg{segment}.wav"
        if not wav_is_durably_closed_and_readable(session_dir / name):
            return None
    for segment in sys_segments:
        name = "audio_sys.wav" if segment == 1 else f"audio_sys_seg{segment}.wav"
        if not wav_is_durably_closed_and_readable(session_dir / name):
            return None
    return len(ordered_mic_segments), bool(sys_segments)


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
        return wav_path
    return None
