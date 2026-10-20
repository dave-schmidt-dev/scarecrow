"""No-follow staging IO, explicit absence, identity refusal and atomic failures."""

import contextlib
import os
from dataclasses import replace

import pytest

from scarecrow.rich_transcript.models import MAX_ARTIFACT_BYTES, CitationError
from scarecrow.rich_transcript.schema import encode_artifact
from scarecrow.rich_transcript.storage import (
    ARTIFACT_FILENAME,
    read_artifact,
    write_staged_artifact,
)
from tests.test_rich_transcript_contract import admission_case, artifact_case


@pytest.fixture
def staging(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield tmp_path, fd
    finally:
        os.close(fd)


def store_case(fd, artifact=None, *, publication_guard=contextlib.nullcontext):
    """Use a synthetic caller-owned stage; no recording/app lifecycle is started."""
    evidence = admission_case()
    original, summary = artifact_case(evidence)
    artifact = original if artifact is None else artifact
    write_staged_artifact(
        fd,
        artifact,
        expected=original.version,
        evidence=evidence,
        summary_bytes=summary,
        publication_guard=publication_guard,
    )
    return original, evidence, summary


def load_case(fd):
    evidence = admission_case()
    artifact, summary = artifact_case(evidence)
    return read_artifact(
        fd, expected=artifact.version, evidence=evidence, summary_bytes=summary
    )


def test_absence_is_explicit_for_legacy_human_unknown_and_no_text_is_rewritten(staging):
    directory, fd = staging
    markdown = directory / "summary.md"
    markdown.write_text("Owner's unknown-origin **Markdown**.")
    before = markdown.read_bytes()
    assert load_case(fd) is None
    assert markdown.read_bytes() == before
    assert sorted(path.name for path in directory.iterdir()) == ["summary.md"]


def test_atomic_roundtrip_idempotence_private_permissions_and_guard(staging):
    directory, fd = staging
    calls = []

    @contextlib.contextmanager
    def guard():
        calls.append("enter")
        try:
            yield
        finally:
            calls.append("exit")

    artifact, _, _ = store_case(fd, publication_guard=guard)
    path = directory / ARTIFACT_FILENAME
    before = path.stat()
    store_case(fd, publication_guard=guard)
    assert path.stat().st_ino == before.st_ino
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_bytes() == encode_artifact(artifact)
    assert load_case(fd) == artifact
    assert calls == ["enter", "exit", "enter", "exit"]
    assert sorted(path.name for path in directory.iterdir()) == [ARTIFACT_FILENAME]


@pytest.mark.parametrize("unsafe", ["symlink", "directory", "fifo"])
def test_unsafe_existing_artifact_never_read_written_or_followed(staging, unsafe):
    directory, fd = staging
    path = directory / ARTIFACT_FILENAME
    target = directory / "target"
    target.write_bytes(b"untouched")
    if unsafe == "symlink":
        path.symlink_to(target)
    elif unsafe == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    for operation in (lambda: load_case(fd), lambda: store_case(fd)):
        with pytest.raises(CitationError, match=r"unsafe_artifact|not_regular"):
            operation()
    assert target.read_bytes() == b"untouched"


def test_rejects_non_directory_descriptor(staging):
    directory, _ = staging
    path = directory / "file"
    path.write_bytes(b"")
    fd = os.open(path, os.O_RDONLY)
    try:
        with pytest.raises(CitationError, match="parent_not_directory"):
            load_case(fd)
    finally:
        os.close(fd)


@pytest.mark.parametrize("raw", [b"bad json", b"{}", b" " * (MAX_ARTIFACT_BYTES + 1)])
def test_invalid_or_oversized_artifacts_never_downgrade_to_absent(staging, raw):
    directory, fd = staging
    path = directory / ARTIFACT_FILENAME
    path.write_bytes(raw)
    with pytest.raises(CitationError):
        load_case(fd)
    with pytest.raises(CitationError):
        store_case(fd)
    assert path.read_bytes() == raw


def test_wrong_identity_read_and_write_leave_existing_valid_bytes_intact(staging):
    directory, fd = staging
    artifact, evidence, summary = store_case(fd)
    path = directory / ARTIFACT_FILENAME
    before = path.read_bytes()
    expected = replace(artifact.version, version_id="wrong-version")
    with pytest.raises(CitationError, match="version_identity_mismatch"):
        read_artifact(fd, expected=expected, evidence=evidence, summary_bytes=summary)
    with pytest.raises(CitationError, match="version_identity_mismatch"):
        store_case(fd, replace(artifact, version=expected))
    assert path.read_bytes() == before


def test_different_existing_bytes_are_not_overwritten(staging):
    directory, fd = staging
    artifact, _, _ = store_case(fd)
    path = directory / ARTIFACT_FILENAME
    # Whitespace is parseable but not the byte-identical artifact of a retry.
    path.write_bytes(encode_artifact(artifact) + b" ")
    before = path.read_bytes()
    with pytest.raises(CitationError, match="already_exists"):
        store_case(fd)
    assert path.read_bytes() == before


def test_missing_or_refusing_guard_blocks_publication_without_touching_files(staging):
    directory, fd = staging
    with pytest.raises(CitationError, match="publication_guard_required"):
        store_case(fd, publication_guard=None)
    artifact, _, _ = store_case(fd)
    before = (directory / ARTIFACT_FILENAME).read_bytes()

    @contextlib.contextmanager
    def refuse():
        raise CitationError("recording_or_stage_changed")
        yield

    with pytest.raises(CitationError, match="recording_or_stage_changed"):
        store_case(fd, publication_guard=refuse)
    assert (
        (directory / ARTIFACT_FILENAME).read_bytes()
        == before
        == encode_artifact(artifact)
    )


@pytest.mark.parametrize("failure", ["flush", "rename"])
def test_atomic_failure_cleans_temporary_and_never_publishes_partial_bytes(
    staging, monkeypatch, failure
):
    directory, fd = staging

    def fail(*_args, **_kwargs):
        raise OSError("synthetic disk failure")

    monkeypatch.setattr(
        "scarecrow.atomic_io." + ("full_fsync" if failure == "flush" else "os.replace"),
        fail,
    )
    with pytest.raises(OSError, match="synthetic disk failure"):
        store_case(fd)
    assert list(directory.iterdir()) == []


def test_pinned_directory_fd_cannot_be_retargeted_by_parent_rename(staging):
    directory, fd = staging
    moved = directory.with_name(directory.name + "-moved")
    directory.rename(moved)
    try:
        directory.mkdir()
        artifact, _, _ = store_case(fd)
        assert (moved / ARTIFACT_FILENAME).read_bytes() == encode_artifact(artifact)
        assert list(directory.iterdir()) == []
    finally:
        # Restore pytest's owned test directory; no owner recording is involved.
        directory.rmdir()
        moved.rename(directory)


def test_directory_sync_failure_reports_error_but_final_bytes_are_complete(
    staging, monkeypatch
):
    directory, fd = staging

    def fail(*_args, **_kwargs):
        raise OSError("synthetic directory sync failure")

    monkeypatch.setattr("scarecrow.atomic_io.fsync_directory", fail)
    with pytest.raises(OSError, match="synthetic directory sync failure"):
        store_case(fd)
    # Atomic visibility survived; durability was not falsely reported as success.
    assert load_case(fd) is not None
    assert sorted(path.name for path in directory.iterdir()) == [ARTIFACT_FILENAME]


def test_identical_retry_does_not_claim_durability_if_directory_sync_fails(
    staging, monkeypatch
):
    _, fd = staging
    store_case(fd)

    def fail(*_args, **_kwargs):
        raise OSError("synthetic retry sync failure")

    monkeypatch.setattr("scarecrow.rich_transcript.storage.fsync_directory", fail)
    with pytest.raises(OSError, match="synthetic retry sync failure"):
        store_case(fd)


def test_existing_immutable_publisher_binds_citation_artifact_without_source_changes(
    tmp_path,
):
    from scarecrow.summarizer.versions import (
        publish_summary_version,
        read_summary_version,
    )

    session = tmp_path / "recording-1"
    session.mkdir()
    evidence = admission_case()
    artifact, summary = artifact_case(evidence)
    version = publish_summary_version(
        session,
        version_id=artifact.version.version_id,
        recording_id=session.name,
        input_digest=evidence.identity.input_digest,
        binding_digest=evidence.identity.admission_digest,
        artifacts={
            "summary.md": summary,
            "input.json": evidence.canonical_json,
            "requests.json": b"[]",
            ARTIFACT_FILENAME: encode_artifact(artifact),
        },
        provenance={},  # Synthetic publisher seam; no model call is claimed.
    )
    assert ARTIFACT_FILENAME in version.manifest["artifacts"]
    bundle = session / "summary_versions" / version.version_id
    fd = os.open(bundle, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        assert (
            read_artifact(
                fd,
                expected=artifact.version,
                evidence=evidence,
                summary_bytes=version.summary_bytes,
            )
            == artifact
        )
    finally:
        os.close(fd)
    (bundle / ARTIFACT_FILENAME).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="artifact_drift"):
        read_summary_version(session, version.version_id)
