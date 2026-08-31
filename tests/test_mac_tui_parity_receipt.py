from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts.check_mac_tui_parity_receipt import current_revision, validate_receipt


def revision() -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def make_executable(path: Path, contents: bytes = b"candidate executable") -> Path:
    path.write_bytes(contents)
    path.chmod(0o755)
    return path.resolve()


def write_receipt(
    path: Path,
    *,
    candidate: Path,
    status: str = "accepted",
    git_revision: str | None = None,
    build: str = "ScarecrowMac 0.1.0 (1)",
    candidate_path: str | None = None,
    candidate_sha256: str | None = None,
) -> None:
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    path.write_text(
        "\n".join(
            (
                f"status: {status}",
                f"git_revision: {git_revision or revision()}",
                f"app_build_identity: {build}",
                f"candidate_executable_path: {candidate_path or candidate}",
                f"candidate_executable_sha256: {candidate_sha256 or digest}",
                "",
            )
        ),
        encoding="utf-8",
    )


def test_missing_receipt_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="missing"):
        validate_receipt(tmp_path / "missing.md", Path.cwd())


def test_rejected_stale_and_empty_build_receipts_fail(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    write_receipt(receipt, candidate=candidate, status="rejected")
    with pytest.raises(ValueError, match="not accepted"):
        validate_receipt(receipt, Path.cwd())
    write_receipt(receipt, candidate=candidate, git_revision="0" * 40)
    with pytest.raises(ValueError, match="does not match"):
        validate_receipt(receipt, Path.cwd())
    write_receipt(receipt, candidate=candidate, build="")
    with pytest.raises(ValueError, match="empty or missing"):
        validate_receipt(receipt, Path.cwd())


def test_exact_accepted_receipt_passes(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    write_receipt(receipt, candidate=candidate)
    validate_receipt(receipt, Path.cwd())


def test_substituted_executable_is_rejected_with_matching_metadata(
    tmp_path: Path,
) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac", b"accepted bytes")
    write_receipt(receipt, candidate=candidate)
    candidate.write_bytes(b"substituted bytes")
    candidate.chmod(0o755)

    with pytest.raises(ValueError, match="SHA-256 does not match"):
        validate_receipt(receipt, Path.cwd())


def test_symlink_candidate_path_is_rejected_as_noncanonical(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    symlink = tmp_path / "candidate-link"
    symlink.symlink_to(candidate)
    write_receipt(receipt, candidate=candidate, candidate_path=str(symlink))

    with pytest.raises(ValueError, match="path is not canonical"):
        validate_receipt(receipt, Path.cwd())


def test_nonexecutable_candidate_is_rejected(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    write_receipt(receipt, candidate=candidate)
    candidate.chmod(0o644)

    with pytest.raises(ValueError, match="not an executable file"):
        validate_receipt(receipt, Path.cwd())


@pytest.mark.parametrize(
    ("path_transform", "digest", "message"),
    (
        (lambda candidate: candidate.name, None, "not absolute and canonical"),
        (
            lambda candidate: str(candidate),
            "not-a-digest",
            "SHA-256 is malformed",
        ),
        (lambda candidate: str(candidate.parent / "missing"), None, "does not exist"),
    ),
)
def test_invalid_candidate_evidence_fails_closed(
    tmp_path: Path,
    path_transform: Callable[[Path], str],
    digest: str | None,
    message: str,
) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    transformed = path_transform(candidate)
    write_receipt(
        receipt,
        candidate=candidate,
        candidate_path=transformed,
        candidate_sha256=digest,
    )
    with pytest.raises(ValueError, match=message):
        validate_receipt(receipt, Path.cwd())


def test_missing_candidate_fields_fail_closed(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    receipt.write_text(
        f"status: accepted\ngit_revision: {revision()}\napp_build_identity: build\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="candidate_executable_path"):
        validate_receipt(receipt, Path.cwd())


def test_revision_check_emits_progress_only_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert current_revision(Path.cwd())
    streams = capsys.readouterr()
    assert "Checking current Git revision" in streams.err
    assert streams.out == ""
