"""Native Mac gate detects newly leaked XCTest scratch directories."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts" / "native_mvp_gate.py"
GATE_SPEC = importlib.util.spec_from_file_location("native_mvp_gate_temp_tested", GATE)
assert GATE_SPEC is not None and GATE_SPEC.loader is not None
NATIVE_GATE = importlib.util.module_from_spec(GATE_SPEC)
GATE_SPEC.loader.exec_module(NATIVE_GATE)


def test_gate_fails_when_mac_xctest_leaves_new_temp_directories(tmp_path: Path) -> None:
    """Existing scratch paths are baseline; new matching directories fail the gate."""
    existing = tmp_path / "scarecrow-import-00000000-0000-0000-0000-000000000001"
    existing.mkdir()
    (tmp_path / "scarecrow-mac-00000000-0000-0000-0000-000000000003").write_text(
        "not a directory", encoding="utf-8"
    )

    def leave_scratch_directory() -> None:
        (tmp_path / "scarecrow-mac-00000000-0000-0000-0000-000000000002").mkdir()

    with pytest.raises(SystemExit, match="TEMP_DIRECTORY_LEAK") as caught:
        NATIVE_GATE.run_with_native_temp_hygiene(
            leave_scratch_directory, temp_root=tmp_path
        )

    assert "scarecrow-mac-00000000-0000-0000-0000-000000000002" in str(caught.value)
    assert "scarecrow-import-00000000-0000-0000-0000-000000000001" not in str(
        caught.value
    )


def test_hygiene_report_preserves_original_xctest_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A simultaneous temp leak is diagnostic and does not replace XCTest's error."""
    original_failure = "native gate COMMAND_FAILED exit=1: xcodebuild"

    def fail_and_leave_scratch_directory() -> None:
        (tmp_path / "scarecrow-import-00000000-0000-0000-0000-000000000004").mkdir()
        raise SystemExit(original_failure)

    with pytest.raises(SystemExit) as caught:
        NATIVE_GATE.run_with_native_temp_hygiene(
            fail_and_leave_scratch_directory, temp_root=tmp_path
        )

    assert str(caught.value) == original_failure
    diagnostic = capsys.readouterr().err
    assert "TEMP_DIRECTORY_LEAK" in diagnostic
    assert "scarecrow-import-00000000-0000-0000-0000-000000000004" in diagnostic


def test_swift_source_discovery_is_recursive_and_skips_build_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested-only sources count; empty or build-output-only trees do not."""
    monkeypatch.setattr(NATIVE_GATE, "ROOT", tmp_path)
    nested = tmp_path / "native" / "Nested" / "Views" / "Deep"
    nested.mkdir(parents=True)
    (nested / "View.swift").write_text("", encoding="utf-8")
    (tmp_path / "native" / "Empty").mkdir()
    for build_dir in ("build", "DerivedData"):
        generated = tmp_path / "native" / "BuildOnly" / build_dir / "Sources"
        generated.mkdir(parents=True)
        (generated / "Generated.swift").write_text("", encoding="utf-8")

    assert NATIVE_GATE.has_swift_sources("Nested")
    assert not NATIVE_GATE.has_swift_sources("Empty")
    assert not NATIVE_GATE.has_swift_sources("BuildOnly")
    assert not NATIVE_GATE.has_swift_sources("Nested", "Missing")
