#!/usr/bin/env python3
"""Check that the package, runtime, Mac app and CHANGELOG versions agree.

The Mac app and the Python package keep separate version numbers on purpose
(CHANGELOG 3.0.0). "Tied together" means each is declared once, they are
cross-checked, and the installed app records the runtime version it was built
against. Rules:

1. ``pyproject.toml`` and ``scarecrow.__version__`` declare the same version.
2. The Mac Debug and Release configurations share one ``MARKETING_VERSION``.
3. The package version is a CHANGELOG release heading, or is newer than the
   newest release and ``[Unreleased]`` has entries (a prepared version).
4. The CHANGELOG names the Mac version (``Mac X.Y.Z``).

On success prints ``package=<v> mac=<v>`` for the build script; on failure
prints one ``versions.error`` line per problem and exits 1.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

RELEASE_HEADING = re.compile(r"^## \[(\d+\.\d+\.\d+)\] - \d{4}-\d{2}-\d{2}\s*$", re.M)
UNRELEASED = re.compile(r"^## \[Unreleased\]\s*$(.*?)(?=^## \[|\Z)", re.M | re.S)


def _semver(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def package_version(root: Path) -> str:
    """The version declared in ``pyproject.toml``."""
    metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    return str(metadata["project"]["version"])


def runtime_version(root: Path) -> str | None:
    """``__version__`` from the package source, read without importing it."""
    text = (root / "scarecrow/__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"$', text, re.M)
    return match[1] if match else None


def mac_versions(root: Path) -> list[str]:
    """``MARKETING_VERSION`` of the Mac Debug and Release configurations."""
    text = (root / "native/ScarecrowMVP.xcodeproj/project.pbxproj").read_text(
        encoding="utf-8"
    )
    values = []
    for name in ("Mac Debug", "Mac Release"):
        match = re.search(
            r"/\*\s*"
            + name
            + r"\s*\*/\s*=\s*\{[^}]*?MARKETING_VERSION\s*=\s*([^;\s]+);",
            text,
            re.S,
        )
        values.append(match[1] if match else "")
    return values


def check(root: Path) -> tuple[list[str], str, str]:
    """Return ``(errors, package, mac)`` for the checkout at *root*."""
    errors: list[str] = []
    package = package_version(root)
    runtime = runtime_version(root)
    if runtime != package:
        errors.append(f"pyproject {package} != scarecrow.__version__ {runtime}")
    debug, release = mac_versions(root)
    if not debug or debug != release:
        errors.append(
            f"Mac Debug {debug or 'missing'} != Release {release or 'missing'}"
        )
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    released = RELEASE_HEADING.findall(changelog)
    if package not in released:
        newest = max(released, key=_semver) if released else None
        unreleased = UNRELEASED.search(changelog)
        prepared = unreleased is not None and re.search(r"^- ", unreleased[1], re.M)
        if newest is not None and _semver(package) <= _semver(newest):
            errors.append(f"package {package} is older than released {newest}")
        elif not prepared:
            errors.append(
                f"package {package} has no CHANGELOG release and [Unreleased] is empty"
            )
    if debug and f"Mac {debug}" not in changelog:
        errors.append(f"CHANGELOG does not mention Mac {debug}")
    return errors, package, debug


def main() -> int:
    """Print the tied versions, or every disagreement."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--repo-root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    args = parser.parse_args()
    try:
        errors, package, mac = check(args.repo_root)
    except (OSError, KeyError, ValueError, tomllib.TOMLDecodeError) as exc:
        print(f"versions.error cannot read version metadata: {exc}", file=sys.stderr)
        return 1
    for error in errors:
        print(f"versions.error {error}", file=sys.stderr)
    if errors:
        return 1
    print(f"package={package} mac={mac}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
