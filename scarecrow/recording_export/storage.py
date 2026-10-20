"""Contained, bounded, idempotent export bundles under recording ownership."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import stat
import uuid

from scarecrow.atomic_io import full_fsync
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    DocumentCorruptError,
    DocumentReadOnlyError,
    DocumentValidationError,
    validate_fields,
)
from scarecrow.recording_document_mutations import require_guards
from scarecrow.recording_effective_snapshot import effective_snapshot_for_document

from .render import (
    MAX_EXPORT_BYTES,
    SCHEMA_VERSION,
    ExportOptions,
    canonical,
    render_export,
    sha256,
)

MAX_EXPORTS = 64
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_RECEIPT_BYTES = 8192


def _snapshot(store, address, revision, source, projection):
    doc = store.load_document(address)
    if doc.has_conflict:
        raise DocumentConflictError("export source conflict")
    if doc.is_read_only:
        raise DocumentReadOnlyError("export requires released recording ownership")
    require_guards(doc, revision, source)
    snapshot = effective_snapshot_for_document(doc, store.validate_address(address))
    if snapshot.projection_digest != projection:
        raise DocumentConflictError("export projection changed; reload recording")
    return snapshot


def _regular(fd, name, limit):
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise DocumentCorruptError("invalid export artifact")
        data = bytearray()
        while len(data) <= limit:
            chunk = os.read(handle, min(65536, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > limit:
            raise DocumentCapacityError("export artifact exceeds byte budget")
        after = os.fstat(handle)
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise DocumentConflictError("export artifact changed while reading")
        return bytes(data)
    finally:
        os.close(handle)


def _write_file(fd, name, content):
    handle = os.open(
        name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd
    )
    try:
        remaining = memoryview(content)
        while remaining:
            count = os.write(handle, remaining)
            if count <= 0:
                raise OSError("export write made no progress")
            remaining = remaining[count:]
        full_fsync(handle)
    finally:
        os.close(handle)


def _budget(root_fd, additional):
    total, count = additional, 0
    for index, entry in enumerate(os.scandir(root_fd)):
        if index > MAX_EXPORTS:
            raise DocumentCapacityError("export directory entry budget exceeded")
        info = entry.stat(follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            raise DocumentValidationError("symlink in export storage")
        if stat.S_ISDIR(info.st_mode):
            count += 1
            child = os.open(
                entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
            )
            try:
                for item_index, item in enumerate(os.scandir(child)):
                    if item_index > 2:
                        raise DocumentCapacityError(
                            "export bundle entry budget exceeded"
                        )
                    item_info = item.stat(follow_symlinks=False)
                    if not stat.S_ISREG(item_info.st_mode):
                        raise DocumentValidationError("invalid derived export layout")
                    total += item_info.st_size
            finally:
                os.close(child)
        elif stat.S_ISREG(info.st_mode):
            total += info.st_size
        else:
            raise DocumentValidationError("invalid export storage entry")
        if total > MAX_TOTAL_BYTES or count >= MAX_EXPORTS:
            raise DocumentCapacityError(
                "recording export storage is full; prior output retained"
            )


def _existing(root_fd, export_id, name, content, manifest):
    try:
        fd = os.open(
            export_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
        )
    except FileNotFoundError:
        return False
    try:
        if (
            _regular(fd, "manifest.json", MAX_RECEIPT_BYTES) != manifest
            or _regular(fd, name, MAX_EXPORT_BYTES) != content
        ):
            raise DocumentCorruptError(
                "export identity collision or damaged prior artifact"
            )
        return True
    finally:
        os.close(fd)


def _publish(store, session, artifact, receipt, *, revalidate=lambda: None):
    root_fd = lock_fd = stage_fd = None
    stage = None
    name = f"recording.{artifact.format}"
    manifest = canonical(receipt) + b"\n"
    if len(manifest) > MAX_RECEIPT_BYTES:
        raise DocumentCapacityError("export receipt exceeds byte budget")
    session_fd = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.mkdir("exports", mode=0o700, dir_fd=session_fd)
            full_fsync(session_fd)
        except FileExistsError:
            pass
        root_fd = os.open(
            "exports", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=session_fd
        )
        lock_fd = os.open(
            ".lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=root_fd,
        )
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise DocumentValidationError("invalid export publication lock")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DocumentCapacityError(
                "export publication busy; retry unchanged intent"
            ) from exc
        if _existing(root_fd, artifact.export_id, name, artifact.content, manifest):
            revalidate()
            return receipt
        _budget(root_fd, len(artifact.content) + len(manifest))
        stage = ".stage-" + uuid.uuid4().hex
        os.mkdir(stage, mode=0o700, dir_fd=root_fd)
        stage_fd = os.open(
            stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
        )
        _write_file(stage_fd, name, artifact.content)
        _write_file(stage_fd, "manifest.json", manifest)
        full_fsync(stage_fd)
        with store._publish():
            revalidate()
            # A cooperating publisher holds this same root lock; existing good
            # bundles are nonempty and never replaced by a directory rename.
            if _existing(root_fd, artifact.export_id, name, artifact.content, manifest):
                return receipt
            os.rename(stage, artifact.export_id, src_dir_fd=root_fd, dst_dir_fd=root_fd)
            stage = None
            full_fsync(root_fd)
        return receipt
    finally:
        if stage_fd is not None:
            if stage is not None:
                for filename in (name, "manifest.json"):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(filename, dir_fd=stage_fd)
            os.close(stage_fd)
        if stage is not None and root_fd is not None:
            os.rmdir(stage, dir_fd=root_fd)
        for fd in (lock_fd, root_fd, session_fd):
            if fd is not None:
                os.close(fd)


def _evidence(store, session, snapshot, options):
    """Freeze exact optional evidence without rendering or creating enrichment state."""
    references = recovered = None
    if options.format not in {"srt", "vtt"}:
        from scarecrow.recording_recovered_intervals import (
            read_recording_recovered_intervals,
        )

        recovered = read_recording_recovered_intervals(session)
        if options.uses_references:
            from scarecrow.enrichment.export_snapshot import freeze_export_references

            references = freeze_export_references(store, session, snapshot)
    return references, recovered


def create_export(
    store,
    recording_id: str,
    *,
    expected_revision: int,
    expected_source_sha256: str,
    expected_projection_digest: str,
    options: ExportOptions,
) -> dict:
    """Freeze, render off lock, revalidate authority, then publish one bundle.

    No caller-supplied filename or path reaches storage. The response is proven
    durable only after bundle and parent directory synchronization complete.
    """
    if not isinstance(options, ExportOptions):
        raise DocumentValidationError("typed export options required")
    if (
        not isinstance(expected_projection_digest, str)
        or len(expected_projection_digest) != 64
    ):
        raise DocumentValidationError("expected export projection digest required")
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        snapshot = _snapshot(
            store,
            recording_id,
            expected_revision,
            expected_source_sha256,
            expected_projection_digest,
        )
        references, recovered = _evidence(store, session, snapshot, options)
    artifact = render_export(
        snapshot,
        options,
        session_dir=session,
        references=references,
        recovered=recovered,
    )
    value = snapshot.to_dict()
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "recording_id": recording_id,
        "revision": expected_revision,
        "source_sha256": expected_source_sha256,
        "input_digest": value["input_digest"],
        "projection_digest": expected_projection_digest,
        "options_digest": artifact.options_digest,
        "export_id": artifact.export_id,
        "format": artifact.format,
        "relative_path": f"exports/{artifact.export_id}/recording.{artifact.format}",
        "byte_count": len(artifact.content),
        "sha256": sha256(artifact.content),
        "warnings": list(artifact.warnings),
    }
    if artifact.gap_fill_state is not None:
        receipt["gap_fill_sidecar"] = {
            "state": artifact.gap_fill_state,
            "sha256": artifact.gap_fill_sha256,
        }
    if artifact.references_identity_json is not None:
        receipt["enrichment"] = json.loads(artifact.references_identity_json)

    def revalidate():
        current = _snapshot(
            store,
            recording_id,
            expected_revision,
            expected_source_sha256,
            expected_projection_digest,
        )
        if current.canonical_json != snapshot.canonical_json:
            raise DocumentConflictError(
                "effective export snapshot changed during rendering"
            )
        if _evidence(store, session, current, options) != (references, recovered):
            raise DocumentConflictError(
                "reference or recovered text changed during rendering"
            )
        if (
            options.format in {"srt", "vtt"}
            and render_export(current, options, session_dir=session) != artifact
        ):
            raise DocumentConflictError("archive proof changed during rendering")

    try:
        with store._lock_session(session):
            revalidate()
            return _publish(store, session, artifact, receipt, revalidate=revalidate)
    except OSError as exc:
        raise DocumentValidationError(
            "export publication failed; prior output retained"
        ) from exc


def export_response(store, command, state):
    """Validate and execute the existing archive export leaf inside its error map."""
    from scarecrow.runtime_protocol import RuntimeResponse

    payload = command.payload
    validate_fields(
        payload,
        {
            "recording_id": str,
            "expected_revision": int,
            "expected_source_sha256": str,
            "expected_projection_digest": str,
            "options": dict,
        },
    )
    result = create_export(
        store,
        payload["recording_id"],
        expected_revision=payload["expected_revision"],
        expected_source_sha256=payload["expected_source_sha256"],
        expected_projection_digest=payload["expected_projection_digest"],
        options=ExportOptions.from_dict(payload["options"]),
    )
    return RuntimeResponse(
        command.request_id,
        True,
        state,
        payload=result,
        command=command.name.value,
    )
