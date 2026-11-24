"""Verified source and speaker projection for imported audio documents."""

from __future__ import annotations

import json
import math
import os
import stat
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

from .recording_document import (
    DocumentCorruptError,
    DocumentValidationError,
    RecordingDocumentError,
)
from .recording_document_io import ImportVerificationCache, _identity, _read_file_safe
from .session_layout import diarization_path


def _dependency_identity(session_dir: Path) -> tuple:
    """Open the fixed audio-import dependencies without following links."""
    from .audio_import_receipt import AUDIO_FILENAME, RECEIPT_FILENAME

    directory_fd = os.open(session_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        identity = [_identity(os.fstat(directory_fd))]
        for name in (RECEIPT_FILENAME, AUDIO_FILENAME, "transcript.jsonl"):
            fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise DocumentValidationError(
                        f"audio import dependency is not regular: {name}"
                    )
                identity.append((name, _identity(info)))
            finally:
                os.close(fd)
        return tuple(identity)
    finally:
        os.close(directory_fd)


def validate_audio_import_provenance(
    session_dir: Path, cache: ImportVerificationCache | None = None
) -> dict:
    """Validate the shared receipt and reuse only stable file identities."""
    from .audio_import_receipt import validate_audio_import

    session = Path(session_dir)
    if cache is None:
        try:
            receipt = validate_audio_import(session, include_transcript_events=True)
        except FileNotFoundError as exc:
            raise DocumentValidationError("audio import artifact is missing") from exc
        if receipt.get("recording_id") != session.name:
            raise DocumentValidationError("audio import recording address mismatch")
        return receipt

    key = session.name
    with cache.lock:
        try:
            dependencies = _dependency_identity(session)
            cached = cache.audio_proofs.get(key)
            if cached is not None and cached[0] == dependencies:
                cache.audio_proofs.move_to_end(key)
                return cached[1]
            cache.audio_proofs.pop(key, None)
            receipt = validate_audio_import(session, include_transcript_events=True)
            if receipt.get("recording_id") != session.name:
                raise DocumentValidationError("audio import recording address mismatch")
            if _dependency_identity(session) != dependencies:
                raise DocumentValidationError(
                    "audio import changed during provenance verification"
                )
            cache.audio_proofs[key] = (dependencies, receipt)
            while len(cache.audio_proofs) > cache.capacity:
                cache.audio_proofs.popitem(last=False)
            return receipt
        except FileNotFoundError as exc:
            cache.audio_proofs.pop(key, None)
            raise DocumentValidationError("audio import artifact is missing") from exc
        except Exception:
            cache.audio_proofs.pop(key, None)
            raise


def resolve_audio_import_receipt(
    session_dir: Path, receipt: dict | None = None
) -> dict | None:
    """Require reserved import addresses to carry the typed receipt."""
    from .audio_import_receipt import RECEIPT_FILENAME, is_audio_import_address

    reserved = is_audio_import_address(session_dir.name)
    receipt_path = session_dir / RECEIPT_FILENAME
    if receipt is not None:
        if not reserved or receipt.get("recording_id") != session_dir.name:
            raise DocumentValidationError("audio import recording address mismatch")
        return receipt
    if reserved:
        return validate_audio_import_provenance(session_dir)
    if receipt_path.exists() or receipt_path.is_symlink():
        raise DocumentValidationError("audio import receipt requires reserved address")
    return None


def _rows_by_line(transcript_bytes: bytes, receipt: dict) -> dict[int, dict]:
    """Join validator-approved events to immutable physical JSONL line indexes."""
    from .recording_document import compute_digest

    if compute_digest(transcript_bytes) != receipt.get("transcript_sha256"):
        raise DocumentValidationError(
            "audio import transcript changed after validation"
        )
    rows = receipt.get("transcript_events")
    if not isinstance(rows, list):
        raise DocumentValidationError("validated audio import events are unavailable")
    try:
        decoded = [
            json.loads(line) for line in transcript_bytes.decode("utf-8").splitlines()
        ]
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DocumentCorruptError("invalid validated audio import transcript") from exc
    if len(decoded) != len(rows) or any(
        type(event) is not dict or event != row
        for event, row in zip(decoded, rows, strict=True)
    ):
        raise DocumentValidationError("audio import events changed after validation")
    return dict(enumerate(rows))


def _diarization(session_dir: Path, receipt: dict):
    """Load only a sidecar tied to this imported WAV digest and channel."""
    path = diarization_path(session_dir, "sys", 1)
    try:
        sidecar = json.loads(_read_file_safe(path))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecordingDocumentError):
        return None
    if not isinstance(sidecar, dict):
        return None
    run_id, rows = sidecar.get("run_id"), sidecar.get("segments")
    if (
        type(sidecar.get("version")) is not int
        or sidecar["version"] != 1
        or sidecar.get("channel") != "sys"
        or type(sidecar.get("segment")) is not int
        or sidecar["segment"] != 1
        or sidecar.get("audio_sha256") != receipt.get("audio_sha256")
        or not isinstance(run_id, str)
        or not run_id
        or len(run_id) > 256
        or not isinstance(rows, list)
    ):
        return None
    from .audio_import_receipt import SAMPLE_RATE

    frames = receipt.get("frames")
    if type(frames) is not int or frames <= 0:
        return None
    spans: list[tuple[int, int, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        start, end, label = row.get("start"), row.get("end"), row.get("speaker")
        if (
            type(start) not in (int, float)
            or type(end) not in (int, float)
            or not math.isfinite(start)
            or not math.isfinite(end)
            or start < 0
            or end <= start
            or not isinstance(label, str)
            or not label
            or len(label) > 256
        ):
            return None
        start_frame = max(0, math.ceil(start * SAMPLE_RATE))
        end_frame = min(frames, math.floor(end * SAMPLE_RATE))
        if start_frame < frames and end_frame > start_frame:
            spans.append((start_frame, end_frame, label))
    return run_id, spans


def audio_import_display_evidence(session_dir: Path, receipt: dict) -> dict:
    """Expose import labels without consulting elapsed-time display fallbacks."""
    diarization = _diarization(session_dir, receipt)
    labels = sorted({span[2] for span in diarization[1]}) if diarization else []
    return {
        "display_segments": {},
        "sidecars": {},
        "segment_map_present": True,
        "imported_labels": labels,
        "imported_run_id": diarization[0] if diarization else None,
    }


def _speaker_for_range(
    audio_range: object, spans: list[tuple[int, int, str]]
) -> str | None:
    """Return one label only when it covers the entire half-open frame range."""
    if type(audio_range) is not dict:
        return None
    start, end = audio_range.get("start_frame"), audio_range.get("end_frame")
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        return None
    boundaries = {start, end}
    for span_start, span_end, _label in spans:
        if span_start < end and span_end > start:
            boundaries.add(max(start, span_start))
            boundaries.add(min(end, span_end))
    labels: set[str] = set()
    ordered = sorted(boundaries)
    for left, right in pairwise(ordered):
        if left == right:
            continue
        covering = {
            label
            for span_start, span_end, label in spans
            if span_start <= left and span_end >= right
        }
        if len(covering) != 1:
            return None
        labels.update(covering)
        if len(labels) > 1:
            return None
    return next(iter(labels)) if len(labels) == 1 else None


def bind_audio_import_memberships(
    session_dir: Path,
    transcript_bytes: bytes,
    entries: list,
    receipt: dict,
) -> list:
    """Bind imported lines only through receipt-bound diarization frame ranges."""
    receipt = resolve_audio_import_receipt(session_dir, receipt)
    rows = _rows_by_line(transcript_bytes, receipt)
    diarization = _diarization(session_dir, receipt)
    run_id, spans = diarization if diarization is not None else (None, [])
    result = []
    for entry in entries:
        if entry.entry_type != "transcript":
            result.append(entry)
            continue
        row = rows.get(entry.line_index)
        if row is None or row.get("type") != "transcript" or entry.source != "sys":
            raise DocumentValidationError("audio import entry binding mismatch")
        label = _speaker_for_range(row.get("import_audio_range"), spans)
        result.append(
            replace(
                entry,
                run_id=run_id if label is not None else None,
                segment_id="1",
                cluster_label=label,
                membership_proven=label is not None,
                is_audio_import=True,
            )
        )
    return result


__all__ = [
    "audio_import_display_evidence",
    "bind_audio_import_memberships",
    "resolve_audio_import_receipt",
    "validate_audio_import_provenance",
]
