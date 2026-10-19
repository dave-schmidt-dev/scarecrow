"""Package, runtime, Mac app and CHANGELOG versions are checked together."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from check_versions import check  # noqa: E402

UNRELEASED = "## [Unreleased]\n\n### Added\n- Mac 0.6.0 prepares this.\n\n"


def _checkout(
    tmp_path: Path,
    *,
    package: str = "3.1.0",
    runtime: str = "3.1.0",
    mac: tuple[str, str] = ("0.6.0", "0.6.0"),
    changelog: str = UNRELEASED + "## [3.0.0] - 2026-10-08\n- Mac 0.5.0\n",
) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "scarecrow"\nversion = "{package}"\n'
    )
    (tmp_path / "scarecrow").mkdir()
    (tmp_path / "scarecrow/__init__.py").write_text(f'__version__ = "{runtime}"\n')
    project = tmp_path / "native/ScarecrowMVP.xcodeproj/project.pbxproj"
    project.parent.mkdir(parents=True)
    project.write_text(
        f"/* Mac Debug */ = {{MARKETING_VERSION = {mac[0]};}};\n"
        f"/* Mac Release */ = {{MARKETING_VERSION = {mac[1]};}};\n"
    )
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n" + changelog)
    return tmp_path


def test_repository_versions_are_tied() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/check_versions.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("package=")


def test_prepared_version_with_unreleased_entries_passes(tmp_path: Path) -> None:
    assert check(_checkout(tmp_path)) == ([], "3.1.0", "0.6.0")


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"runtime": "3.0.0"}, "pyproject 3.1.0 != scarecrow.__version__ 3.0.0"),
        ({"mac": ("0.6.0", "0.5.0")}, "Mac Debug 0.6.0 != Release 0.5.0"),
        ({"package": "2.9.0"}, "package 2.9.0 is older than released 3.0.0"),
        (
            {"changelog": "## [Unreleased]\n\n## [3.0.0] - 2026-10-08\n- Mac 0.6.0\n"},
            "package 3.1.0 has no CHANGELOG release and [Unreleased] is empty",
        ),
        (
            {"changelog": "## [Unreleased]\n- x\n\n## [3.0.0] - 2026-10-08\n"},
            "CHANGELOG does not mention Mac 0.6.0",
        ),
    ],
)
def test_untied_versions_are_reported(
    tmp_path: Path, overrides: dict, error: str
) -> None:
    errors, _, _ = check(_checkout(tmp_path, **overrides))
    assert error in errors


def test_released_package_version_passes_without_unreleased_entries(
    tmp_path: Path,
) -> None:
    changelog = "## [Unreleased]\n\n## [3.1.0] - 2026-10-20\n- Mac 0.6.0\n"
    assert check(_checkout(tmp_path, changelog=changelog))[0] == []
