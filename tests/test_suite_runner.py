"""Tests for the shell-based suite runner."""

from __future__ import annotations

import re
from pathlib import Path


def test_runner_script_runs_isolated_processes_for_files() -> None:
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "env -i" in script
    assert "DYLD_FALLBACK_LIBRARY_PATH" in script
    assert "/opt/homebrew/lib" in script
    assert '"$(uname -s)" = "Darwin"' in script
    assert "run_pytest_file.py" in script
    assert "tests/test_app.py" in script
    assert "tests/test_native_runtime.py" in script
    assert "tests/test_native_bridge.py" in script
    assert "tests/test_app_recording.py" in script
    assert "tests/test_setup.py" in script
    assert "tests/test_transcriber.py" in script
    assert "tests/test_suite_runner.py" in script
    # Parallel execution: files run as background jobs
    assert "PIDS" in script
    assert "wait" in script
    # No SIGSEGV suppression — segfaults are real failures
    assert "139" not in script


# Files deliberately kept out of the gate. Every entry needs a reason here,
# because the drift guard below is otherwise the only thing standing between a
# new test file and never being run.
MANIFEST_ALLOWLIST = {
    # preload_batch_model() is scarecrow's daemon readiness probe and raises
    # RuntimeError when nothing is listening. Gating on this file would make a
    # running speech daemon a prerequisite of the entire suite.
    "tests/test_integration.py",
}


def _manifest_entries(script: str) -> set[str]:
    """Return the test paths listed in the runner's TEST_FILES array.

    Parsed from the array body rather than by substring search so that
    reordering entries or annotating them with comments does not silently
    disable the drift guard.
    """
    match = re.search(r"^TEST_FILES=\(\n(.*?)^\)$", script, re.DOTALL | re.MULTILINE)
    assert match is not None, "TEST_FILES array not found in scripts/run_test_suite.sh"
    entries = set()
    for raw in match.group(1).splitlines():
        entry = raw.split("#", 1)[0].strip()
        if entry:
            entries.add(entry)
    return entries


def _test_files_on_disk() -> set[str]:
    """Every collectable test file under tests/, at any depth.

    rglob, not glob: a non-recursive glob would skip ``tests/unit/test_x.py``
    entirely, so the file would be absent from both sides of the comparison and
    the guard would pass while the file never ran -- the exact gap this exists
    to close. __pycache__ is excluded because pytest does not collect it.
    """
    return {
        path.as_posix()
        for path in Path("tests").rglob("test_*.py")
        if "__pycache__" not in path.parts
    }


def test_manifest_lists_every_test_file_on_disk() -> None:
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    manifest = _manifest_entries(script)
    assert manifest, "parsed an empty TEST_FILES array"
    unlisted = sorted(_test_files_on_disk() - manifest - MANIFEST_ALLOWLIST)
    assert not unlisted, (
        "test files are missing from the scripts/run_test_suite.sh manifest and "
        "therefore never run in the gate: " + ", ".join(unlisted)
    )


def test_manifest_has_no_entries_for_deleted_files() -> None:
    """A stale entry fails the runner with pytest's exit-4 usage error.

    That surfaces as a confusing "file or directory not found" rather than as
    the rename or deletion that caused it, so name it here instead.
    """
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    missing = sorted(e for e in _manifest_entries(script) if not Path(e).is_file())
    assert not missing, (
        "scripts/run_test_suite.sh lists test files that no longer exist: "
        + ", ".join(missing)
    )


def test_manifest_allowlist_does_not_rot() -> None:
    """An allowlisted file that no longer exists hides a real gap."""
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    manifest = _manifest_entries(script)
    for entry in sorted(MANIFEST_ALLOWLIST):
        assert Path(entry).is_file(), f"allowlisted file no longer exists: {entry}"
        # Allowlist is subtracted unconditionally, so an entry that is also in
        # the manifest would sit there forever claiming to exclude something
        # that in fact runs.
        assert entry not in manifest, (
            f"{entry} is allowlisted out of the gate but is listed in "
            "scripts/run_test_suite.sh; drop it from one of the two"
        )


def test_pre_push_uses_shell_test_runner() -> None:
    config = Path(".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert "bash scripts/run_test_suite.sh" in config
    # Tests run on pre-push, not pre-commit (lint-only on commit)
    assert "pre-push" in config


def test_conftest_registers_portaudio_cleanup() -> None:
    conftest = Path("tests/conftest.py").read_text(encoding="utf-8")
    assert "atexit" in conftest
    assert "_terminate" in conftest
    assert "sounddevice" in conftest
