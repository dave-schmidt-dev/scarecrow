"""Explicit legacy reprocessing admission; never automatic native recovery."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import struct
import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

from scarecrow.capture_resources import ResourceState
from scarecrow.recording_document_io import _read_file_safe, load_source_entries
from scarecrow.session import Session, find_interrupted_sessions, read_active_marker
from scarecrow.session.audio_compaction import UNFINISHED_SUFFIXES
from scarecrow.session.audio_layout import is_never_produced_stub
from scarecrow.session_layout import (
    NATIVE_DECISIONS,
    NATIVE_PIPELINE,
    NATIVE_PROCESSING_CONTROL,
)

_PHASES = {None, "compress", "diarize", "summarize", "review", "awaiting-decision"}


def validate_recovery_selection(
    payload: Mapping[str, object],
) -> tuple[str, str | None]:
    """Validate explicit legacy intent or a native-only selected recovery request."""
    raw_session_dir = payload.get("session_dir")
    if (
        not isinstance(raw_session_dir, str)
        or not raw_session_dir.strip()
        or "/" in raw_session_dir
        or "\\" in raw_session_dir
        or raw_session_dir in (".", "..")
    ):
        raise ValueError("session_dir must be a bare directory name")
    action = payload.get("action")
    if action is not None:
        if action != "reprocess_legacy" or set(payload) != {
            "session_dir",
            "action",
            "expected_marker_digest",
        }:
            raise ValueError("unsupported recovery action or fields")
        digest = payload.get("expected_marker_digest")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
        ):
            raise ValueError("expected_marker_digest must be SHA256")
        return raw_session_dir, digest
    if "expected_marker_digest" in payload:
        raise ValueError("legacy intent is required for marker digest")
    return raw_session_dir, None


def legacy_audio_layout(directory: Path) -> tuple[int, bool]:
    """Validate complete contiguous WAV/FLAC inputs without constructing capture."""
    segments: dict[str, set[int]] = {"mic": set(), "sys": set()}
    system_audio_segments: set[int] = set()
    pattern = re.compile(r"audio(_sys)?(?:_seg([1-9][0-9]*))?\.(wav|flac)\Z")
    deadline = time.monotonic() + 30.0
    for path in directory.iterdir():
        if path.name.startswith("audio") and path.name.endswith(UNFINISHED_SUFFIXES):
            if path.name.endswith(".wav.incomplete") and is_never_produced_stub(
                path.with_name(path.name[: -len(".incomplete")])
            ):
                continue
            raise ValueError("recording audio is incomplete")
        match = pattern.fullmatch(path.name)
        if match is None:
            continue
        channel, segment = ("sys" if match[1] else "mic"), int(match[2] or 1)
        if match[2] is not None and segment < 2:
            raise ValueError("invalid recording segment name")
        if match[3] == "wav" and is_never_produced_stub(path):
            segments[channel].add(segment)
            continue
        _validate_audio(path, match[3], deadline)
        segments[channel].add(segment)
        if channel == "sys":
            system_audio_segments.add(segment)
    mic, system = segments["mic"], segments["sys"]
    all_segments = mic | system
    if not all_segments or len(all_segments) != max(all_segments):
        raise ValueError("recording audio segments are missing or mismatched")
    return max(all_segments), bool(system_audio_segments)


def _validate_audio(path: Path, container: str, deadline: float) -> None:
    """Read a pinned regular audio file; refuse substituted paths and bad tails."""
    import soundfile as sf

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ValueError("recording audio is unavailable or unsafe") from error
    try:
        identity = os.fstat(fd)
        if not stat.S_ISREG(identity.st_mode):
            raise ValueError("recording audio must be a regular file")
        if container == "wav":
            with os.fdopen(os.dup(fd), "rb") as handle:
                header = handle.read(12)
                if (
                    len(header) != 12
                    or header[:4] != b"RIFF"
                    or header[8:] != b"WAVE"
                    or struct.unpack("<I", header[4:8])[0] + 8 != identity.st_size
                ):
                    raise ValueError("recording WAV is incomplete or corrupt")
                offset, has_format, has_data = 12, False, False
                while offset < identity.st_size:
                    chunk = handle.read(8)
                    if len(chunk) != 8:
                        raise ValueError("recording WAV is truncated")
                    size = struct.unpack("<I", chunk[4:])[0]
                    end = offset + 8 + size + (size & 1)
                    if end > identity.st_size:
                        raise ValueError("recording WAV is truncated")
                    if chunk[:4] == b"fmt ":
                        if size < 16:
                            raise ValueError("recording WAV format is corrupt")
                        has_format = True
                    if chunk[:4] == b"data":
                        has_data = True
                    handle.seek(size + (size & 1), os.SEEK_CUR)
                    offset = end
                if not has_format or not has_data:
                    raise ValueError("recording WAV lacks format or audio")
            os.lseek(fd, 0, os.SEEK_SET)
        # SoundFile accepts an existing fd and closefd=False. Container metadata
        # alone does not prove FLAC tails readable; decode bounded chunks.
        with sf.SoundFile(fd, closefd=False) as audio:
            if (
                audio.frames <= 0
                or audio.samplerate <= 0
                or audio.channels not in {1, 2}
            ):
                raise ValueError("recording audio is empty or unsupported")
            frames = 0
            while frames < audio.frames:
                if time.monotonic() >= deadline:
                    raise ValueError("recording validation exceeded its deadline")
                block = audio.read(min(65536, audio.frames - frames), dtype="int16")
                if len(block) == 0:
                    raise ValueError("recording audio is truncated")
                frames += len(block)
                if time.monotonic() >= deadline:
                    raise ValueError("recording validation exceeded its deadline")
        after = path.lstat()
        current = os.fstat(fd)
        if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
            identity.st_dev,
            identity.st_ino,
            identity.st_size,
            identity.st_mtime_ns,
        ) or current.st_mtime_ns != identity.st_mtime_ns:
            raise ValueError("recording audio changed during validation")
    except OSError as error:
        raise ValueError("recording audio is unavailable or unsafe") from error
    finally:
        os.close(fd)


def check_legacy_admission(owner) -> None:
    """Fence ownership effects to the existing live lifecycle operation."""
    token = owner.current_operation_token
    runtime = owner._runtime
    active = runtime.lifecycle.active
    if (
        token is None
        or active is None
        or active.token is not token
        or active.expired
        or runtime.lifecycle.generation != token.generation
        or time.monotonic() >= token.deadline
    ):
        raise ValueError("Recovery request expired; review the recording and try again")


def prepare_legacy_reprocessing(owner, session_name: str, expected_digest: str) -> None:
    """Claim one validated stale legacy session for the existing native worker."""
    if re.fullmatch(r"[0-9a-f]{64}", expected_digest) is None:
        raise ValueError("expected_marker_digest must be lowercase SHA256")
    runtime = owner._runtime
    directory = runtime.document_store.validate_address(session_name)
    root = Path(owner._default_cfg().DEFAULT_RECORDINGS_DIR).resolve()
    if directory.parent != root or directory.is_symlink():
        raise ValueError("recording address is outside the configured root")
    if any(
        path.exists() or path.is_symlink()
        for path in (
            NATIVE_PIPELINE.at(directory),
            NATIVE_PROCESSING_CONTROL.at(directory),
            NATIVE_DECISIONS.at(directory),
            directory / "phone_import.json",
            directory / "iphone_events.jsonl",
        )
    ):
        raise ValueError("protected native or imported recording cannot be reprocessed")
    raw = _read_file_safe(directory / ".active")
    if hashlib.sha256(raw).hexdigest() != expected_digest:
        raise ValueError("recording ownership changed; refresh recovery review")
    marker = json.loads(raw)
    if not isinstance(marker, dict) or marker.get("owner") is not None:
        raise ValueError("only an unchanged legacy marker can be reprocessed")
    if type(marker.get("pid")) is not int or marker["pid"] <= 0:
        raise ValueError("legacy ownership marker has no valid process identity")
    if marker.get("phase") not in _PHASES:
        raise ValueError("legacy processing phase is unsupported")
    from scarecrow.session import session_is_live

    if session_is_live(directory):
        raise ValueError("recording is still owned by a live process")
    selection = runtime.component_selection_snapshot()
    processing_owner = runtime.component_processing_owner
    receipt = getattr(selection, "receipt", None)
    if (
        selection is None
        or getattr(selection, "asset", None) is None
        or not getattr(selection, "load_verified", False)
        or getattr(processing_owner, "owner_id", None)
        != getattr(receipt, "owner_id", None)
    ):
        raise ValueError(
            "Choose and connect a summarizer in Models before reprocessing"
        )
    cfg = owner._default_cfg()
    # The canonical parser checks bounded UTF-8, JSONL objects and entry schemas.
    load_source_entries(directory)
    events = [
        json.loads(line)
        for line in _read_file_safe(directory / "transcript.jsonl")
        .decode("utf-8")
        .splitlines()
        if line.strip()
    ]
    segments, system = legacy_audio_layout(directory)
    if segments != 1 + sum(event.get("type") == "segment_boundary" for event in events):
        raise ValueError("transcript and audio segment counts differ")
    session = Session.open_existing(directory)
    from scarecrow.native_runtime.summary_admission import capture_summary_job

    job = capture_summary_job(runtime, cfg, session, selection=selection)
    if (
        job is None
        or not job.selection.load_verified
        or getattr(processing_owner, "owner_id", None) != job.selection.receipt.owner_id
    ):
        raise ValueError(
            "Choose and connect a summarizer in Models before reprocessing"
        )
    with owner._lock:
        if owner._pipeline_thread is not None and owner._pipeline_thread.is_alive():
            raise ValueError("another processing worker is active")
        prior = (
            owner._session,
            owner._segment,
            owner._sys_audio,
            owner._post_processing_pending,
            owner._postprocessing_resumable,
            getattr(owner, "_component_job_binding", None),
            owner._skip_summary,
        )
        check_legacy_admission(owner)
        claimed = session.claim_legacy_reprocessing_marker(raw)
        if claimed is None:
            raise ValueError("recording ownership changed or is live")
        owner._legacy_reprocessing_start = (session, raw, claimed, prior, None)
        owner._session = session
        owner._segment, owner._sys_audio = segments, system
        owner._post_processing_pending = owner._postprocessing_resumable = True
        owner._skip_summary = False
        owner._component_job_binding = (
            str(directory),
            job,
            SimpleNamespace(OBSIDIAN_VAULT_DIR=cfg.OBSIDIAN_VAULT_DIR),
        )
        owner._sync_resource_projection(state=ResourceState.CLOSED)


def record_legacy_start_checkpoint(owner) -> None:
    """Record only the checkpoint this admission created before thread start."""
    pending = getattr(owner, "_legacy_reprocessing_start", None)
    if pending is not None:
        session, raw, claimed, prior, _ = pending
        path = NATIVE_PIPELINE.at(session.session_dir)
        checkpoint = _read_file_safe(path) if path.exists() else None
        owner._legacy_reprocessing_start = (session, raw, claimed, prior, checkpoint)
        check_legacy_admission(owner)


def rollback_legacy_start(owner) -> bool:
    """Restore refused startup only if no worker or subsequent owner changed it."""
    with owner._lock:
        pending = getattr(owner, "_legacy_reprocessing_start", None)
        if pending is None:
            return False
        if owner._pipeline_thread is not None and owner._pipeline_thread.is_alive():
            return False
        session, raw, claimed, prior, checkpoint = pending
        if not session.rollback_legacy_reprocessing_marker(raw, claimed, checkpoint):
            return False
        (
            owner._session,
            owner._segment,
            owner._sys_audio,
            owner._post_processing_pending,
            owner._postprocessing_resumable,
            owner._component_job_binding,
            owner._skip_summary,
        ) = prior
        owner._pipeline_thread = None
        owner._legacy_reprocessing_start = None
        return True


def publish_legacy_warning(owner, root: Path, session_name: str | None) -> None:
    """Publish actionable typed review metadata without changing maintenance prose."""
    candidates = (
        [(root / session_name, None)]
        if session_name is not None
        else find_interrupted_sessions(root)
    )
    legacy = [
        directory
        for directory, _ in candidates
        if (read_active_marker(directory) or {}).get("owner")
        not in {"local-capture", "native-import-supervisor"}
    ]
    count = len(legacy)
    pending = any(
        (read_active_marker(path) or {}).get("phase") == "awaiting-decision"
        for path in legacy
    )
    from scarecrow.session import session_is_live

    live = any(
        session_is_live(path) for path in legacy if read_active_marker(path) is not None
    )
    malformed = any(read_active_marker(path) is None for path in legacy)
    state = (
        "Legacy recording is still owned by a live process"
        if live
        else "Legacy marker unreadable; manual recovery required"
        if malformed
        else ("Decision pending" if pending else "Legacy processing interrupted")
    )
    text = (
        f"{state}: {count} legacy recording{'s' if count != 1 else ''} "
        f"{'need' if count != 1 else 'needs'} review. "
        "Open Recordings to choose what to reprocess. Originals remain protected."
    )
    owner._recovery_warning = text
    owner._legacy_recovery_published_message = text
    if owner._runtime is not None:
        owner._runtime.emit_status(
            text, warning=True, recovery_kind="legacy", recovery_count=count
        )
