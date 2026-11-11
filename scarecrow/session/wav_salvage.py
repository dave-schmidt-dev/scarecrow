"""Salvage capture WAVs a killed writer left with stale headers (audit R13).

libsndfile writes the RIFF and ``data`` sizes only when it closes a file, so a
crashed or killed capture leaves every recorded frame on disk behind a header
that claims none of them, next to the ``.incomplete`` sentinel. Recovery rightly
refuses that file. This module repairs exactly that shape and nothing else:
``fmt `` before a final ``data`` chunk, a never-closed (zero) or already exact
data size, and PCM frames on whole block boundaries.

Before touching any file it durably writes ``.wav-salvage.json`` with each
file's original size, header bytes, any trailing partial frame and sentinel, so
every change is reversible. If the repaired session still fails
``durable_wav_capture_layout``, all files are rolled back.
"""

from __future__ import annotations

import json
import os
import re
import struct
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes, fsync_directory, full_fsync
from scarecrow.session_layout import WAV_SALVAGE

from .audio_layout import (
    durable_wav_capture_layout,
    log,
    wav_is_durably_closed_and_readable,
)

RECORD_NAME = WAV_SALVAGE.name
RECORD_SCHEMA = "scarecrow.wav_salvage.v1"
_CAPTURE_WAV = re.compile(r"audio(?:_sys)?(?:_seg[1-9][0-9]*)?\.wav\Z")
_MAX_HEADER = 4096
_MAX_SENTINEL = 4096
_PCM_FORMATS = {1, 3, 0xFFFE}


def _plan(path: Path) -> dict | None:
    """Return the repair for one WAV, ``{}`` if it is sound, or None to refuse."""
    sentinel = path.with_name(path.name + ".incomplete")
    if (
        path.is_symlink()
        or not path.is_file()
        or sentinel.is_symlink()
        or path.with_name(path.name + ".partial").exists()
    ):
        return None
    if not sentinel.exists() and wav_is_durably_closed_and_readable(path):
        return {}
    size = path.stat().st_size
    with path.open("rb") as handle:
        head = handle.read(_MAX_HEADER)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    offset, block_align = 12, None
    while offset + 8 <= len(head):
        chunk_id = head[offset : offset + 4]
        (chunk_size,) = struct.unpack("<I", head[offset + 4 : offset + 8])
        body = offset + 8
        if chunk_id == b"data":
            if block_align is None:
                return None
            payload = size - body
            frame_bytes = payload - payload % block_align
            # Zero is libsndfile's never-closed header; anything else must
            # already end at EOF, or bytes after it may be a real chunk.
            if (
                chunk_size not in (0, payload)
                or frame_bytes <= 0
                or body + frame_bytes - 8 > 0xFFFFFFFF
            ):
                return None
            with path.open("rb") as handle:
                handle.seek(body + frame_bytes)
                tail = handle.read()
            sentinel_bytes = None
            if sentinel.exists():
                if sentinel.stat().st_size > _MAX_SENTINEL:
                    return None
                sentinel_bytes = sentinel.read_bytes()
            return {
                "name": path.name,
                "size": size,
                "data_offset": body,
                "frame_bytes": frame_bytes,
                "header": head[:body].hex(),
                "tail": tail.hex(),
                "sentinel": None if sentinel_bytes is None else sentinel_bytes.hex(),
            }
        if chunk_id == b"fmt ":
            if chunk_size < 16 or body + 16 > len(head):
                return None
            (format_tag,) = struct.unpack("<H", head[body : body + 2])
            (block_align,) = struct.unpack("<H", head[body + 12 : body + 14])
            if format_tag not in _PCM_FORMATS or block_align == 0:
                return None
        offset = body + chunk_size + (chunk_size & 1)
    return None


def _open_unchanged(path: Path, plan: dict) -> int:
    """Open *path* for writing only if it still matches what was planned."""
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        header = bytes.fromhex(plan["header"])
        if (
            os.fstat(fd).st_size != plan["size"]
            or os.pread(fd, len(header), 0) != header
        ):
            raise OSError(f"{path.name} changed before salvage")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _apply(directory: Path, plan: dict, touched: list) -> None:
    path = directory / plan["name"]
    fd = _open_unchanged(path, plan)
    touched.append(plan)
    try:
        new_size = plan["data_offset"] + plan["frame_bytes"]
        if new_size != plan["size"]:
            os.ftruncate(fd, new_size)
        os.pwrite(fd, struct.pack("<I", new_size - 8), 4)
        os.pwrite(fd, struct.pack("<I", plan["frame_bytes"]), plan["data_offset"] - 4)
        full_fsync(fd)
    finally:
        os.close(fd)
    path.with_name(path.name + ".incomplete").unlink(missing_ok=True)


def _restore(directory: Path, plan: dict) -> None:
    path = directory / plan["name"]
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        tail = bytes.fromhex(plan["tail"])
        truncated = plan["data_offset"] + plan["frame_bytes"]
        if tail and os.fstat(fd).st_size == truncated:
            os.pwrite(fd, tail, truncated)
        os.pwrite(fd, bytes.fromhex(plan["header"]), 0)
        full_fsync(fd)
    finally:
        os.close(fd)
    if plan["sentinel"] is not None:
        sentinel = path.with_name(path.name + ".incomplete")
        if not sentinel.exists():
            atomic_write_bytes(sentinel, bytes.fromhex(plan["sentinel"]))


def salvage_interrupted_wavs(session_dir: Path) -> bool:
    """Repair stale capture WAV headers so the durable layout check passes.

    Callers must already know the capture is not live. Returns True only when
    ``durable_wav_capture_layout`` accepts the session afterwards; otherwise the
    files are left (or put back) exactly as found. A session that already has a
    salvage record is never salvaged twice.
    """
    directory = Path(session_dir)
    record_path = WAV_SALVAGE.at(directory)
    if directory.is_symlink() or record_path.exists() or record_path.is_symlink():
        return False
    plans = []
    try:
        for wav in sorted(directory.iterdir()):
            if not _CAPTURE_WAV.fullmatch(wav.name):
                continue
            plan = _plan(wav)
            if plan is None:
                log.warning("Interrupted WAV %s is not safely salvageable", wav)
                return False
            if plan:
                plans.append(plan)
    except (OSError, struct.error):
        log.warning(
            "Could not inspect interrupted WAVs in %s", directory, exc_info=True
        )
        return False
    if not plans:
        return False
    try:
        atomic_write_bytes(
            record_path,
            json.dumps({"schema": RECORD_SCHEMA, "files": plans}).encode(),
        )
    except OSError:
        log.warning("Could not record WAV salvage in %s", directory, exc_info=True)
        return False
    touched = []
    try:
        for plan in plans:
            _apply(directory, plan, touched)
        fsync_directory(directory)
        if durable_wav_capture_layout(directory) is not None:
            log.warning(
                "Salvaged %d interrupted WAV file(s) in %s", len(plans), directory
            )
            return True
    except OSError:
        log.warning("WAV salvage failed in %s", directory, exc_info=True)
    try:
        for plan in reversed(touched):
            _restore(directory, plan)
        record_path.unlink()
        # The restored WAVs sit in the recording root; the record may not.
        fsync_directory(directory)
        if record_path.parent != directory:
            fsync_directory(record_path.parent)
    except OSError:
        # The record stays: it holds every original byte for manual repair.
        log.error("WAV salvage rollback failed in %s", directory, exc_info=True)
    return False
