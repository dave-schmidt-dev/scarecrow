"""Tests for the shell-based suite runner."""

from __future__ import annotations

import subprocess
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
    # Both targets, by name. The legs are a list now, so a target silently
    # dropped from it is the failure this has to die to -- and a list makes
    # that a one-line deletion no count would notice.
    for leg in (
        "native/ScarecrowMacTests|ScarecrowMac|",
        "native/ScarecrowiOSTests|ScarecrowiOSTests|",
    ):
        assert leg in script, f"leg missing from NATIVE_LEGS: {leg}"
    # The verdict comes from the process, not from its log: the whole invocation
    # up to the status capture must contain no pipe, so the exit status belongs
    # to xcodebuild and not to whatever was downstream of it. Pinning only the
    # opening of the command let `... 2>&1 | tail -1; then` survive.
    condition = script[script.index('    python3 "$ROOT/scripts/exclusive.py"') :]
    condition = condition[: condition.index("|| leg_status=$?")]
    assert "xcodebuild test" in condition
    assert "|" not in condition, f"verdict read through a pipe: {condition!r}"
    assert '> "$leg_log" 2>&1' in condition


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


# --- the native leg's case counters -------------------------------------
#
# These run the shell functions rather than asserting that their text appears
# in a script. The gate itself cannot be executed from a test, so everything
# written inline in it can only be checked by string matching -- which proves
# the text exists, not that it counts correctly. Pulling the counting into
# scripts/native_case_counts.sh is what makes a wrong count observable.


def _count(function: str, argument: str) -> int:
    result = subprocess.run(
        [
            "bash",
            "-c",
            f'. scripts/native_case_counts.sh; {function} "$1"',
            "_",
            argument,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(result.stdout.strip())


def test_declared_counter_ignores_helpers_that_merely_start_with_test(tmp_path) -> None:
    (tmp_path / "T.swift").write_text(
        "final class T: XCTestCase {\n"
        "    func testOne() {}\n"
        "    func testTwo() throws {}\n"
        "    func testHelper(for value: Int) -> Int { value }\n"
        "    func notATest() {}\n"
        "}\n",
        encoding="utf-8",
    )
    # A helper counted as a case would make the gate fail every run against a
    # shortfall that does not exist -- a red verdict from the wrong cause.
    assert _count("native_declared_cases", str(tmp_path)) == 2


def test_declared_counter_sees_decorated_and_overridden_declarations(tmp_path) -> None:
    (tmp_path / "T.swift").write_text(
        "final class T: XCTestCase {\n"
        "    @MainActor func testDecorated() {}\n"
        "    override func testOverridden() {}\n"
        "    func testPlain() async throws {}\n"
        "}\n",
        encoding="utf-8",
    )
    # Anchoring the pattern to the start of the line would silently report
    # these as absent, and the gate would then accept a run that skipped them.
    assert _count("native_declared_cases", str(tmp_path)) == 3


def test_declared_counter_counts_occurrences_not_distinct_names(tmp_path) -> None:
    (tmp_path / "A.swift").write_text(
        "final class A: XCTestCase { func testShared() {} }\n", encoding="utf-8"
    )
    (tmp_path / "B.swift").write_text(
        "final class B: XCTestCase { func testShared() {} }\n", encoding="utf-8"
    )
    # Two classes may legitimately declare the same case name; de-duplicating
    # would under-count the declarations and hide a whole class going unrun.
    assert _count("native_declared_cases", str(tmp_path)) == 2


def test_ran_counter_is_outcome_agnostic(tmp_path) -> None:
    log = tmp_path / "native.log"
    log.write_text(
        "Testing started\n"
        "Test suite 'T' started on 'My Mac'\n"
        "Test case 'T.testA()' passed on 'My Mac' (0.001 seconds)\n"
        "Test case 'T.testB()' skipped on 'My Mac' (0.000 seconds)\n"
        "Test case 'T.testC()' failed on 'My Mac' (0.002 seconds)\n"
        "Test suite 'T' failed on 'My Mac'\n",
        encoding="utf-8",
    )
    # The question this answers is "did the runner reach the case", not "did it
    # pass" -- xcodebuild's exit status already covers the verdict. Counting
    # only ` passed` would treat a skipped case as one that was never declared,
    # which is the exact confusion the declared-vs-ran check exists to break.
    assert _count("native_ran_cases", str(log)) == 3
    assert _count("native_ran_cases", str(tmp_path / "absent.log")) == 0


def test_swift_testing_is_detected_because_neither_counter_can_see_it(tmp_path) -> None:
    xctest_only = tmp_path / "xctest"
    xctest_only.mkdir()
    (xctest_only / "T.swift").write_text(
        "final class T: XCTestCase { func testOne() {} }\n", encoding="utf-8"
    )
    swift_testing = tmp_path / "swifttesting"
    swift_testing.mkdir()
    (swift_testing / "T.swift").write_text(
        "@Test func somethingIsTrue() { #expect(true) }\n", encoding="utf-8"
    )

    lookalike = tmp_path / "lookalike"
    lookalike.mkdir()
    (lookalike / "T.swift").write_text(
        "@TestScoped final class T: XCTestCase { func testOne() {} }\n",
        encoding="utf-8",
    )

    assert _count("native_uses_swift_testing", str(xctest_only)) == 0
    # This branch is a hard push-blocker, so a macro that merely shares the
    # prefix must not trip it -- stopping someone's work over a name that looks
    # like the thing is a worse failure than the one being guarded against.
    assert _count("native_uses_swift_testing", str(lookalike)) == 0
    # Both counters would stay consistent while the @Test cases went entirely
    # unmeasured, so the gate has to refuse rather than report a pass it
    # cannot substantiate.
    assert _count("native_uses_swift_testing", str(swift_testing)) == 1


def test_the_mac_target_declares_exactly_what_the_gate_will_demand() -> None:
    # Guards the counter against the real sources, so a Swift declaration form
    # this project actually adopts -- and that the pattern cannot match -- is
    # caught here rather than as a mysterious shortfall in the native leg.
    declared = _count("native_declared_cases", "native/ScarecrowMacTests")
    assert declared > 0
    swift_files = list(Path("native/ScarecrowMacTests").rglob("*.swift"))
    assert swift_files, "the counter would report 0 against an empty directory"


def test_the_unit_total_counts_the_legs_rather_than_a_written_down_number() -> None:
    """A leg skipped by `continue` has to change the total, not vanish into it.

    The summary line is where a multi-leg gate quietly loses one: a literal
    `+ 2` keeps printing two legs' worth of units after one stops running.
    """
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "${#NATIVE_LEGS[@]}" in script
    assert "TOTAL_UNITS=$(( ${#TEST_FILES[@]} + ${#NATIVE_LEGS[@]} ))" in script


def test_the_gate_requires_the_run_to_account_for_every_declared_case() -> None:
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "native_case_counts.sh" in script
    assert "native_declared_cases" in script
    assert "native_ran_cases" in script
    assert "native_uses_swift_testing" in script
    # A floor of one still passes a suite that shrank from eleven cases to one.
    assert '"$leg_cases" -ne "$leg_declared"' in script
    # The counters must be per-leg. A surviving scalar would report the last
    # leg's numbers as if they were every leg's, and a leg that never ran would
    # read exactly like two that passed.
    for scalar in ("NATIVE_CASES", "NATIVE_DECLARED"):
        assert scalar not in script, f"{scalar} is a scalar shared across legs"
    # Equal totals are not the same cases: one class running twice while another
    # never runs at all leaves both counts intact.
    assert "native_declared_vs_ran.py" in script
