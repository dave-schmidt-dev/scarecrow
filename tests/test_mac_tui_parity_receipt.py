from __future__ import annotations

import hashlib
import plistlib
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts.check_mac_tui_parity_receipt import current_revision, validate_receipt

SIGNING_FLAGS = frozenset({"-s", "--sign", "-f", "--force", "--remove-signature"})


def revision() -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def sealed_stamp(rev: str | None = None) -> str:
    """A stamp in the shape build_install_mac_app.sh seals into the bundle."""
    return f"v0.1.0-3-g{(rev or revision())[:12]}"


def runner(*, signature_ok: bool = True) -> Callable[..., object]:
    """Real git, faked codesign — and an assertion that it stays read-only.

    A unit test cannot produce a real signature, but it can prove the checker
    never asks codesign to write one: any signing flag here is a defect in the
    checker, not in the fixture.
    """

    def run(command: list[str], **kwargs: object) -> object:
        if command[0] == "git":
            return subprocess.run(command, **kwargs)
        assert command[0] == "codesign"
        assert not SIGNING_FLAGS.intersection(command), f"not read-only: {command}"
        assert "--verify" in command
        return subprocess.CompletedProcess(
            command,
            0 if signature_ok else 1,
            "",
            "" if signature_ok else "test.app: code object is not signed at all",
        )

    return run


def make_executable(
    path: Path,
    contents: bytes = b"candidate executable",
    *,
    stamp: str | None = None,
    omit_stamp: bool = False,
) -> Path:
    """Build a minimal signed-shape .app around ``path`` and return the binary.

    The receipt binds a *sealed* stamp, so the fixture has to be a bundle: the
    stamp lives in Contents/Info.plist, under the signature, not in the receipt.
    """
    bundle = path.parent / f"{path.name}.app"
    macos = bundle / "Contents" / "MacOS"
    macos.mkdir(parents=True, exist_ok=True)
    info: dict[str, object] = {"CFBundleExecutable": path.name}
    if not omit_stamp:
        info["ScarecrowBuildStamp"] = sealed_stamp() if stamp is None else stamp
    with (bundle / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump(info, handle)
    executable = macos / path.name
    executable.write_bytes(contents)
    executable.chmod(0o755)
    return executable.resolve()


def write_receipt(
    path: Path,
    *,
    candidate: Path,
    status: str = "accepted",
    git_revision: str | None = None,
    build: str | None = None,
    candidate_path: str | None = None,
    candidate_sha256: str | None = None,
) -> None:
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    path.write_text(
        "\n".join(
            (
                f"status: {status}",
                f"git_revision: {git_revision or revision()}",
                f"app_build_identity: {sealed_stamp() if build is None else build}",
                f"candidate_executable_path: {candidate_path or candidate}",
                f"candidate_executable_sha256: {candidate_sha256 or digest}",
                "",
            )
        ),
        encoding="utf-8",
    )


def test_missing_receipt_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="missing"):
        validate_receipt(tmp_path / "missing.md", Path.cwd(), run=runner())


def test_rejected_stale_and_empty_build_receipts_fail(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    write_receipt(receipt, candidate=candidate, status="rejected")
    with pytest.raises(ValueError, match="not accepted"):
        validate_receipt(receipt, Path.cwd(), run=runner())
    write_receipt(receipt, candidate=candidate, git_revision="0" * 40)
    with pytest.raises(ValueError, match="does not match"):
        validate_receipt(receipt, Path.cwd(), run=runner())
    write_receipt(receipt, candidate=candidate, build="")
    with pytest.raises(ValueError, match="empty or missing"):
        validate_receipt(receipt, Path.cwd(), run=runner())


def test_exact_accepted_receipt_passes(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    write_receipt(receipt, candidate=candidate)
    validate_receipt(receipt, Path.cwd(), run=runner())


def test_substituted_executable_is_rejected_with_matching_metadata(
    tmp_path: Path,
) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac", b"accepted bytes")
    write_receipt(receipt, candidate=candidate)
    candidate.write_bytes(b"substituted bytes")
    candidate.chmod(0o755)

    with pytest.raises(ValueError, match="SHA-256 does not match"):
        validate_receipt(receipt, Path.cwd(), run=runner())


def test_symlink_candidate_path_is_rejected_as_noncanonical(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    symlink = tmp_path / "candidate-link"
    symlink.symlink_to(candidate)
    write_receipt(receipt, candidate=candidate, candidate_path=str(symlink))

    with pytest.raises(ValueError, match="path is not canonical"):
        validate_receipt(receipt, Path.cwd(), run=runner())


def test_nonexecutable_candidate_is_rejected(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    write_receipt(receipt, candidate=candidate)
    candidate.chmod(0o644)

    with pytest.raises(ValueError, match="not an executable file"):
        validate_receipt(receipt, Path.cwd(), run=runner())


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
        validate_receipt(receipt, Path.cwd(), run=runner())


def test_missing_candidate_fields_fail_closed(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    receipt.write_text(
        f"status: accepted\ngit_revision: {revision()}\napp_build_identity: build\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="candidate_executable_path"):
        validate_receipt(receipt, Path.cwd(), run=runner())


def test_revision_check_emits_progress_only_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert current_revision(Path.cwd())
    streams = capsys.readouterr()
    assert "Checking current Git revision" in streams.err
    assert streams.out == ""


def test_unknown_dirty_and_mismatched_stamps_are_rejected(tmp_path: Path) -> None:
    """Reject every candidate whose sealed stamp cannot name exact source.

    "unknown" is what an Xcode build with no stamp argument seals; "-dirty" and
    "+untracked" are what build_install_mac_app.sh seals when the tree carried
    uncommitted or untracked changes. None of the three describes bytes any
    commit can reproduce, so an acceptance pass against them means nothing.
    """
    receipt = tmp_path / "receipt.md"
    cases = (
        ("unknown", "build stamp is unknown"),
        ("$(SCARECROW_BUILD_STAMP)", "build stamp is unknown"),
        (f"{sealed_stamp()}-dirty", r"build stamp is dirty \(-dirty\)"),
        (f"{sealed_stamp()}+untracked", r"build stamp is dirty \(\+untracked\)"),
        ("v0.1.0-3-g" + "0" * 12, "names a different Git revision"),
        ("v0.1.0-3-no-revision-here", "names no Git revision"),
    )
    for index, (stamp, message) in enumerate(cases):
        candidate = make_executable(tmp_path / f"ScarecrowMac{index}", stamp=stamp)
        write_receipt(receipt, candidate=candidate, build=stamp)
        with pytest.raises(ValueError, match=message):
            validate_receipt(receipt, Path.cwd(), run=runner())


def test_receipt_identity_must_match_the_sealed_stamp(tmp_path: Path) -> None:
    """A receipt typed by hand cannot out-vote the bundle it claims to accept."""
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    write_receipt(receipt, candidate=candidate, build="ScarecrowMac 0.1.0 (1)")
    with pytest.raises(ValueError, match="does not match the sealed candidate stamp"):
        validate_receipt(receipt, Path.cwd(), run=runner())


def test_missing_stamp_and_missing_plist_fail_closed(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac", omit_stamp=True)
    write_receipt(receipt, candidate=candidate)
    with pytest.raises(ValueError, match="build stamp is unknown"):
        validate_receipt(receipt, Path.cwd(), run=runner())

    (candidate.parents[2] / "Contents" / "Info.plist").unlink()
    with pytest.raises(ValueError, match=r"no Info\.plist"):
        validate_receipt(receipt, Path.cwd(), run=runner())


def test_candidate_outside_an_app_bundle_is_rejected(tmp_path: Path) -> None:
    """A loose binary has no sealed stamp and no signature to verify."""
    receipt = tmp_path / "receipt.md"
    loose = tmp_path / "ScarecrowMac"
    loose.write_bytes(b"candidate executable")
    loose.chmod(0o755)
    write_receipt(receipt, candidate=loose.resolve())
    with pytest.raises(ValueError, match=r"not inside a \.app bundle"):
        validate_receipt(receipt, Path.cwd(), run=runner())


def test_unverifiable_signature_is_rejected(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.md"
    candidate = make_executable(tmp_path / "ScarecrowMac")
    write_receipt(receipt, candidate=candidate)
    with pytest.raises(ValueError, match="signature failed verification"):
        validate_receipt(receipt, Path.cwd(), run=runner(signature_ok=False))
