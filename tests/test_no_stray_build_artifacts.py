"""The working tree must not accumulate orphaned build output or dead caches.

Two shapes of debris had collected in this repository by 2026-09-04, both
invisible to ``git status`` and so to every review that relied on it:

``native/build`` and ``native/native/build`` (1.9 GB)
    Output from ``xcodebuild`` invocations given a *relative* ``SYMROOT`` or
    ``-derivedDataPath`` while the shell sat inside ``native/`` -- which is how
    a second ``native/`` came to exist at all.  ``.gitignore`` carries a bare
    ``build/`` rule that matches at any depth, so neither tree ever appeared as
    untracked.  Builds belong in a temporary directory that is removed with the
    work, never inside the source tree; see
    ``tests/test_xcodebuild_derived_data_policy.py`` for the scripted half of
    that rule, which this test complements by checking the result on disk.

``spikes/native-live-bridge`` holding nothing but ``__pycache__``
    The ``cc25c30`` revert deleted the spike's sources.  Python had already
    written bytecode beside them, git does not remove directories, and a
    directory whose entire contents are compiled artifacts of files that no
    longer exist is dead by definition.

Both are cheap to detect and expensive to notice by eye, which is the whole
argument for a test.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Directories that own their own contents and are none of our business.
SKIP_DIRECTORIES = {".git", ".venv", "node_modules", ".ruff_cache", ".pytest_cache"}

#: Build output must never live inside the native source tree.  ``native/native``
#: is not a build directory by name, but it can only ever have been created by an
#: invocation that resolved a relative path from the wrong working directory.
FORBIDDEN_NATIVE_PATHS = ("build", "native")


def _walk(root: Path):
    """Yield every directory under ``root``, skipping the tool-owned ones."""
    for path in root.rglob("*"):
        if not path.is_dir():
            continue
        if set(path.relative_to(root).parts) & SKIP_DIRECTORIES:
            continue
        yield path


def holds_only_a_pycache(directory: Path) -> bool:
    """True when a directory's sole content is a ``__pycache__``.

    A directory like this cannot be reached by any import: whatever the bytecode
    was compiled from is gone.
    """
    entries = sorted(child.name for child in directory.iterdir())
    return entries == ["__pycache__"]


def stray_pycache_directories(root: Path) -> list[Path]:
    return [
        directory
        for directory in _walk(root)
        if directory.name != "__pycache__" and holds_only_a_pycache(directory)
    ]


def stray_native_build_paths(root: Path) -> list[Path]:
    native = root / "native"
    if not native.is_dir():
        return []
    return [
        native / name for name in FORBIDDEN_NATIVE_PATHS if (native / name).exists()
    ]


def test_no_build_output_inside_the_native_source_tree() -> None:
    """1.9 GB hid here for a fortnight behind a bare ``build/`` ignore rule."""
    strays = [
        path.relative_to(ROOT).as_posix() for path in stray_native_build_paths(ROOT)
    ]
    assert not strays, (
        f"build output inside the native source tree: {strays}. Point OBJROOT, "
        "SYMROOT and -derivedDataPath at an absolute path in a temporary "
        "directory that is removed with the build, and run xcodebuild from the "
        "repository root so a relative path cannot land inside native/."
    )


def test_no_directory_holds_only_a_dead_pycache() -> None:
    """A directory whose only content is bytecode has lost its sources."""
    strays = [
        path.relative_to(ROOT).as_posix() for path in stray_pycache_directories(ROOT)
    ]
    assert not strays, (
        f"directories holding nothing but __pycache__: {strays}. The sources "
        "they were compiled from are gone; remove the directory."
    )


def test_the_pycache_scan_catches_an_orphan(tmp_path: Path) -> None:
    """Proves the scan above is not passing merely by seeing nothing."""
    orphan = tmp_path / "dead_spike"
    (orphan / "__pycache__").mkdir(parents=True)
    (orphan / "__pycache__" / "proof.cpython-314.pyc").write_bytes(b"")
    assert stray_pycache_directories(tmp_path) == [orphan]

    # A package that still has its source is not a finding.
    (orphan / "proof.py").write_text("", encoding="utf-8")
    assert stray_pycache_directories(tmp_path) == []


def test_the_pycache_scan_ignores_tool_owned_directories(tmp_path: Path) -> None:
    """A virtualenv is full of this shape and none of it is ours to police."""
    buried = tmp_path / ".venv" / "lib" / "dead"
    (buried / "__pycache__").mkdir(parents=True)
    assert stray_pycache_directories(tmp_path) == []


def test_the_native_scan_catches_a_stray_build_tree(tmp_path: Path) -> None:
    """The complement: the scan must report a build tree that is really there."""
    assert stray_native_build_paths(tmp_path) == []
    (tmp_path / "native").mkdir()
    assert stray_native_build_paths(tmp_path) == []
    (tmp_path / "native" / "build").mkdir()
    (tmp_path / "native" / "native").mkdir()
    assert stray_native_build_paths(tmp_path) == [
        tmp_path / "native" / "build",
        tmp_path / "native" / "native",
    ]
