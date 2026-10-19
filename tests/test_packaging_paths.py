"""Packaging carries no checkout-absolute paths.

The speech-stack dependency is named by a repo-relative link that
``scripts/setup.py`` creates, and the signed Mac app names a per-user launcher
shim and the runtime version instead of this checkout's launcher.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import setup  # noqa: E402


def test_dependency_sources_and_lock_are_checkout_relative() -> None:
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    source = metadata["tool"]["uv"]["sources"]["speech-stack"]
    assert source == {"path": "vendor/speech-stack", "editable": True}
    assert not Path(source["path"]).is_absolute()
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    assert 'source = { editable = "vendor/speech-stack" }' in lock
    assert "/Users/" not in lock
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/vendor/" in ignored


def test_setup_links_speech_stack_once_and_keeps_an_existing_link(
    tmp_path: Path,
) -> None:
    project = tmp_path / "scarecrow"
    project.mkdir()
    stack = tmp_path / "elsewhere/speech-stack"
    stack.mkdir(parents=True)
    (stack / "pyproject.toml").write_text("[project]\nname = 'speech-stack'\n")

    assert setup.link_speech_stack(project, stack)
    link = project / "vendor/speech-stack"
    assert link.is_symlink() and link.resolve() == stack.resolve()
    other = tmp_path / "other"
    other.mkdir()
    assert setup.link_speech_stack(project, other)  # idempotent: keeps owner's link
    assert link.resolve() == stack.resolve()


def test_setup_refuses_a_missing_speech_stack(tmp_path: Path) -> None:
    project = tmp_path / "scarecrow"
    project.mkdir()
    assert not setup.link_speech_stack(project, tmp_path / "absent")
    assert not (project / "vendor/speech-stack").exists()


def test_default_speech_stack_root_honours_override(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SCARECROW_SPEECH_STACK_ROOT", str(tmp_path / "ss"))
    assert setup.default_speech_stack_root() == tmp_path / "ss"


def test_default_speech_stack_root_is_the_canonical_checkouts_sibling(
    monkeypatch,
) -> None:
    """From any linked worktree, the sibling of the main checkout, not the worktree."""
    monkeypatch.delenv("SCARECROW_SPEECH_STACK_ROOT", raising=False)
    import subprocess

    common = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    expected = Path(common).parent.parent / "speech-stack"
    assert setup.default_speech_stack_root() == expected


def test_signed_plist_names_the_runtime_version_setting() -> None:
    plist = (ROOT / "native/ScarecrowMac-Info.plist").read_text(encoding="utf-8")
    assert "<key>ScarecrowRuntimeVersion</key>" in plist
    assert "$(SCARECROW_RUNTIME_VERSION)" in plist
    assert "<key>ScarecrowBridgeLauncher</key>" in plist
