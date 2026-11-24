"""Safe validation and streaming hashes for canonical import WAVs."""

from __future__ import annotations

import hashlib
import math
import os
import stat
from collections.abc import Callable
from pathlib import Path

import soundfile as sf

from scarecrow.audio_import_chunking import SAMPLE_RATE
from scarecrow.audio_import_errors import (
    AudioImportCancelledError,
    AudioImportTranscriptionError,
)
from scarecrow.config import Config

_HASH_PROGRESS_BYTES = 8 * 1024 * 1024

CancelPredicate = Callable[[], bool]
ProgressCallback = Callable[[str, int, int], None]
FileIdentity = tuple[int, int, int, int, int]


def validate_sha256(value: object) -> str:
    """Require a canonical lowercase SHA-256 value."""
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise ValueError("audio_import_sha256_invalid")
    return value


def validate_stage_directory(path: Path) -> None:
    """Require the importer stage to be a real, non-symlink directory."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise AudioImportTranscriptionError("audio_import_stage_unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise AudioImportTranscriptionError("audio_import_stage_invalid")


def validate_audio_config(cfg: Config) -> None:
    """Require the canonical file format and finite production VAD settings."""
    if cfg.SAMPLE_RATE != SAMPLE_RATE or cfg.CHANNELS != 1 or cfg.SUBTYPE != "PCM_16":
        raise AudioImportTranscriptionError("audio_import_config_format_mismatch")
    for key in (
        "SYS_VAD_SILENCE_THRESHOLD",
        "SYS_VAD_MAX_THRESHOLD",
        "SYS_VAD_MIN_SILENCE_MS",
        "SYS_VAD_MIN_BUFFER_SECONDS",
        "SYS_VAD_MIN_SPEECH_RATIO",
        "SYS_VAD_MAX_STATIONARY_ENERGY",
    ):
        value = getattr(cfg, key, None)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or value < 0
        ):
            raise AudioImportTranscriptionError("audio_import_vad_config_invalid")
    if (
        cfg.SYS_VAD_MIN_SPEECH_RATIO > 1
        or cfg.SYS_VAD_MIN_BUFFER_SECONDS > 30
        or cfg.SYS_VAD_MIN_SILENCE_MS > 30_000
    ):
        raise AudioImportTranscriptionError("audio_import_vad_config_invalid")


def validate_audio_stream(audio: sf.SoundFile) -> None:
    """Require the imported worker's canonical 16 kHz mono PCM16 WAV."""
    if (
        audio.format != "WAV"
        or audio.subtype != "PCM_16"
        or audio.samplerate != SAMPLE_RATE
        or audio.channels != 1
    ):
        raise AudioImportTranscriptionError("audio_import_audio_format_mismatch")


def hash_audio(
    path: Path,
    is_cancelled: CancelPredicate,
    progress_callback: ProgressCallback | None,
) -> tuple[int, str, FileIdentity]:
    """Hash an opened regular WAV and return its byte identity for race checks."""
    _validate_regular_file(path)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    digest = hashlib.sha256()
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise AudioImportTranscriptionError("audio_import_audio_not_regular")
        if progress_callback is not None:
            progress_callback("hashing", 0, before.st_size)
        total = 0
        while True:
            _check_cancelled(is_cancelled)
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            digest.update(block)
            total += len(block)
            if progress_callback is not None and total % _HASH_PROGRESS_BYTES < len(
                block
            ):
                progress_callback("hashing", total, before.st_size)
        after = os.fstat(fd)
        if total != before.st_size or _file_identity(before) != _file_identity(after):
            raise AudioImportTranscriptionError(
                "audio_import_audio_changed_during_hash"
            )
        if progress_callback is not None:
            progress_callback("hashing", total, before.st_size)
        return total, digest.hexdigest(), _file_identity(before)
    finally:
        os.close(fd)


def verify_audio_identity(path: Path, expected: FileIdentity) -> None:
    """Fail if the canonical audio path changed after its digest was bound."""
    try:
        info = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise AudioImportTranscriptionError(
            "audio_import_audio_changed_during_read"
        ) from exc
    if not stat.S_ISREG(info.st_mode) or _file_identity(info) != expected:
        raise AudioImportTranscriptionError("audio_import_audio_changed_during_read")


def validate_regular_file(path: Path) -> None:
    """Require one existing regular non-symlink audio file."""
    _validate_regular_file(path)


def _validate_regular_file(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise AudioImportTranscriptionError("audio_import_audio_unavailable") from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise AudioImportTranscriptionError("audio_import_audio_unavailable")


def _file_identity(info: os.stat_result) -> FileIdentity:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _check_cancelled(is_cancelled: CancelPredicate) -> None:
    if is_cancelled():
        raise AudioImportCancelledError("audio_import_cancelled")
