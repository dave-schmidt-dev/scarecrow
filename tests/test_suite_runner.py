"""Tests for the shell-based suite runner."""

from __future__ import annotations

from pathlib import Path


def test_runner_script_runs_isolated_processes_for_files() -> None:
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "env -i" in script
    assert "DYLD_FALLBACK_LIBRARY_PATH" in script
    assert "/opt/homebrew/lib" in script
    assert '"$(uname -s)" = "Darwin"' in script
    assert "run_pytest_file.py" in script
    assert "tests/test_app.py" in script
    assert "tests/test_app_recording.py" in script
    assert "tests/test_setup.py" in script
    assert "tests/test_transcriber.py" in script
    assert "tests/test_suite_runner.py" in script
    # Parallel execution: files run as background jobs
    assert "PIDS" in script
    assert "wait" in script
    # No SIGSEGV suppression — segfaults are real failures
    assert "139" not in script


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


def test_runner_gates_on_the_native_swift_tests() -> None:
    """The Mac XCTest bundle is in the gate, not run by hand.

    Dies to deleting the native stage, to pointing it at another scheme, and to
    the summary line that would still print a clean count while the stage was
    gone.
    """
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "xcodebuild test" in script
    assert "native/ScarecrowMac.xcodeproj" in script
    assert "-scheme ScarecrowMac" in script
    assert "native/ScarecrowMacTests" in script
    # The verdict comes from the process, not from its log: the whole invocation
    # from `if` to `then` must contain no pipe, so the exit status belongs to
    # xcodebuild and not to whatever was downstream of it. Pinning only the
    # opening of the command let `... 2>&1 | tail -1; then` survive.
    condition = script[script.index("  if perl -e") :]
    condition = condition[: condition.index("; then")]
    assert "xcodebuild test" in condition
    assert "|" not in condition, f"verdict read through a pipe: {condition!r}"
    assert '> "$native_log" 2>&1' in condition


def test_runner_does_not_build_the_test_host_under_documents() -> None:
    """A project-local `-derivedDataPath` hangs the gate.

    The test host is a real .app. Built under ~/Documents it lands in a
    TCC-protected directory and launching it blocks on a system prompt no
    unattended run can answer. Observed twice as an indefinite hang against
    sources that pass in seconds from Xcode's default DerivedData.
    """
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "-derivedDataPath" not in script


def test_missing_xcodebuild_fails_the_gate_rather_than_skipping_it() -> None:
    """A skip that reads as a pass is the failure mode this whole file exists for."""
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    stage = script[script.index("--- Native (Swift) tests ---") :]
    assert "xcodebuild unavailable" in stage
    # The else-branch marks the run failed; it does not fall through quietly.
    tail = stage[stage.index("xcodebuild unavailable") :]
    assert "FAILED=1" in tail
