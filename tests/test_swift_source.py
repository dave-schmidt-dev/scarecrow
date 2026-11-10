"""Swift family readers (tests/swift_source.py) fail closed."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tests import swift_source

FAMILIES = (
    (swift_source.speech_engine_source, "IOS_DIR", swift_source.SPEECH_ENGINE_FILES),
    (
        swift_source.speech_engine_tests_source,
        "IOS_TESTS_DIR",
        swift_source.SPEECH_ENGINE_TEST_FILES,
    ),
    (
        swift_source.ios_app_tests_source,
        "IOS_TESTS_DIR",
        swift_source.IOS_APP_TEST_FILES,
    ),
    (
        swift_source.shared_nearby_source,
        "SHARED_DIR",
        swift_source.SHARED_NEARBY_FILES,
    ),
    (
        swift_source.shared_tests_source,
        "SHARED_TESTS_DIR",
        swift_source.SHARED_TEST_FILES,
    ),
    (swift_source.outbox_source, "IOS_DIR", swift_source.OUTBOX_FILES),
    (
        swift_source.outbox_tests_source,
        "IOS_TESTS_DIR",
        swift_source.OUTBOX_TEST_FILES,
    ),
    (swift_source.mac_tests_source, "MAC_TESTS_DIR", swift_source.MAC_TEST_FILES),
    (
        swift_source.mac_bridge_tests_source,
        "MAC_TESTS_DIR",
        swift_source.MAC_BRIDGE_TEST_FILES,
    ),
)


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in (
        "IOS_DIR",
        "IOS_TESTS_DIR",
        "MAC_TESTS_DIR",
        "SHARED_DIR",
        "SHARED_TESTS_DIR",
    ):
        monkeypatch.setattr(swift_source, name, tmp_path / name.lower())
    return tmp_path


@pytest.mark.parametrize("reader,attribute,files", FAMILIES)
def test_family_reader_scans_every_declared_file_in_family_order(
    root: Path,
    reader: Callable[[], str],
    attribute: str,
    files: tuple[str, ...],
) -> None:
    directory = getattr(swift_source, attribute)
    for index, name in enumerate(files):
        _write(directory, name, f"// file {index}\n")
    markers = [line for line in reader().splitlines() if line.startswith("// file ")]
    assert markers == [f"// file {index}" for index in range(len(files))]


@pytest.mark.parametrize("reader,attribute,files", FAMILIES)
def test_family_reader_fails_when_a_descendant_is_missing(
    root: Path,
    reader: Callable[[], str],
    attribute: str,
    files: tuple[str, ...],
) -> None:
    # A reader that scanned only the files that happen to exist would narrow
    # the contract domain back to the reduced original file.
    directory = getattr(swift_source, attribute)
    for name in files[:-1]:
        _write(directory, name, "// present\n")
    with pytest.raises(FileNotFoundError):
        reader()


def test_family_helpers_read_a_directory_in_declared_order(root: Path) -> None:
    _write(swift_source.IOS_DIR, "Second.swift", "second = 2")
    _write(swift_source.IOS_DIR, "First.swift", "first = 1")
    files = swift_source.family_files(
        swift_source.IOS_DIR, ("First.swift", "Second.swift")
    )
    assert [path.name for path in files] == ["First.swift", "Second.swift"]
    assert (
        swift_source.family_text(swift_source.IOS_DIR, ("First.swift", "Second.swift"))
        == "first = 1\nsecond = 2"
    )


def test_unique_index_fails_on_missing_or_ambiguous_matches() -> None:
    assert swift_source.unique_index("func go() {}", "func go(") == 0
    with pytest.raises(AssertionError):
        swift_source.unique_index("func go() {}", "func stop(")
    with pytest.raises(AssertionError):
        swift_source.unique_index("func go() {}\nfunc go() {}", "func go(")


def test_member_body_keeps_ordering_inside_the_owning_member() -> None:
    family = (
        "func caller() {\n"
        "    commit()\n"
        "    stage()\n"
        "}\n"
        "\n"
        "func owner() {\n"
        "    stage()\n"
        "    commit()\n"
        "}\n"
    )
    owner = swift_source.member_body(family, "func owner(", "\n}\n")
    # The raw family answers `commit` before `stage` from caller()'s call
    # sites; the owning member must not be satisfied by them.
    assert owner.index("stage()") < owner.index("commit()")


def test_member_body_fails_on_missing_or_duplicate_declarations() -> None:
    with pytest.raises(AssertionError):
        swift_source.member_body("func other() {\n}\n", "func owner(", "\n}\n")
    with pytest.raises(AssertionError):
        swift_source.member_body(
            "func owner() {\n}\nfunc owner() {\n}\n", "func owner(", "\n}\n"
        )
