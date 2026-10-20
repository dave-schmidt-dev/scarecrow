"""Bounded no-follow artifact IO inside a caller-guarded summary staging folder.

R2 must add encode_artifact output to the existing immutable bundle publisher's
artifact map and manifest. This module never changes published bundle manifests,
creates directories, resolves recordings or selects summaries. The optional
staging writer uses the caller's existing recording/address/publication guard;
it is not an independent sidecar lifecycle or a post-publication mutator.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from contextlib import AbstractContextManager

from scarecrow.atomic_io import atomic_write_bytes, fsync_directory

from .evidence import AdmissionEvidence, validate_artifact
from .models import MAX_ARTIFACT_BYTES, CitationArtifact, CitationError, VersionIdentity
from .schema import decode_artifact, encode_artifact

ARTIFACT_FILENAME = "citations.json"


def _read_regular(directory_fd: int) -> bytes:
    if not stat.S_ISDIR(os.fstat(directory_fd).st_mode):
        raise CitationError("artifact_parent_not_directory")
    try:
        fd = os.open(
            ARTIFACT_FILENAME,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise CitationError("unsafe_artifact") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CitationError("artifact_not_regular")
        chunks = []
        size = 0
        while chunk := os.read(fd, min(65536, MAX_ARTIFACT_BYTES + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_ARTIFACT_BYTES:
                raise CitationError("artifact_capacity")
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_artifact(
    directory_fd: int,
    *,
    expected: VersionIdentity,
    evidence: AdmissionEvidence,
    summary_bytes: bytes,
) -> CitationArtifact | None:
    """Return None only for absence (legacy/human/unknown text is uncited).

    Callers must verify the existing bundle manifest before reading its artifact.
    Malformed, stale or unsafe artifacts raise; they never silently downgrade.
    """
    try:
        raw = _read_regular(directory_fd)
    except FileNotFoundError:
        return None
    artifact = decode_artifact(raw)
    validate_artifact(
        artifact, expected=expected, evidence=evidence, summary_bytes=summary_bytes
    )
    return artifact


def write_staged_artifact(
    directory_fd: int,
    artifact: CitationArtifact,
    *,
    expected: VersionIdentity,
    evidence: AdmissionEvidence,
    summary_bytes: bytes,
    publication_guard: Callable[[], AbstractContextManager],
) -> None:
    """Write complete bytes in a pinned private staging directory atomically.

    The required guard serializes staging publishers and rechecks recording,
    Trash/address, input and output identities under their existing locks. It
    must reject published/frozen directories. Identical retries are idempotent;
    any different existing bytes are refused. No permissions are inferred from
    the directory descriptor or from a previously verified input.
    """
    validate_artifact(
        artifact, expected=expected, evidence=evidence, summary_bytes=summary_bytes
    )
    raw = encode_artifact(artifact)
    if not callable(publication_guard):
        raise CitationError("publication_guard_required")
    with publication_guard():
        try:
            existing = _read_regular(directory_fd)
        except FileNotFoundError:
            pass
        else:
            if existing != raw:
                raise CitationError("artifact_already_exists")
            # A previous atomic rename may have succeeded before directory sync
            # failed. An identical retry must establish durability before success.
            fsync_directory(dir_fd=directory_fd)
            return
        atomic_write_bytes(ARTIFACT_FILENAME, raw, mode=0o600, dir_fd=directory_fd)
