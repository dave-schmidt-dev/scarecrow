"""The gate's native helpers, exercised rather than read.

`scripts/run_test_suite.sh` cannot run itself from a test, so everything written
inline in it can only be checked by asserting that a string appears -- which
proves the text exists, not that it behaves. These three helpers are separate
programs for that reason, and this file is the part that observes them.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def _module(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exclusive(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "exclusive.py"), *args],
        capture_output=True,
        text=True,
    )


# --- exclusive.py -----------------------------------------------------------


def test_the_lock_wrapper_passes_the_command_status_through(tmp_path: Path) -> None:
    lock = str(tmp_path / "lock")

    assert _exclusive(lock, "5", "5", "true").returncode == 0
    assert _exclusive(lock, "5", "5", "sh", "-c", "exit 3").returncode == 3


def test_a_command_that_overruns_is_a_no_verdict_not_a_failure(tmp_path: Path) -> None:
    """124 rather than 1.

    A gate that cannot tell "the tests failed" from "the tests never finished"
    sends someone to debug a phantom. `sh -c "exit 1"` and a hung xcodebuild
    would otherwise be the same observation.
    """
    result = _exclusive(str(tmp_path / "lock"), "5", "1", "sh", "-c", "sleep 20")

    assert result.returncode == 124
    assert result.returncode != 1


def test_contention_is_reported_as_contention(tmp_path: Path) -> None:
    """75, and distinct from both a failure and a timeout.

    Several agents share this machine. Two pushes landing together must not
    produce a red leg that reads like a broken test in someone's own change.

    The holder announces itself by creating a file, and this waits for that
    rather than for a duration. An earlier version slept one second and assumed
    the lock was taken by then; under load it was not, the contender acquired
    the lock immediately and reported success -- a test whose pass and whose
    race are the same observation.
    """
    lock = str(tmp_path / "lock")
    held = tmp_path / "held"
    holder = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPTS / "exclusive.py"),
            lock,
            "30",
            "30",
            "sh",
            "-c",
            f"touch {held}; sleep 10",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        while not held.exists():
            assert time.monotonic() < deadline, "the holder never took the lock"
            assert holder.poll() is None, "the holder exited before taking the lock"
            time.sleep(0.05)
        # The command here would exit 0 if it ever ran, so a 0 would mean the
        # lock did nothing rather than that the wait succeeded.
        result = _exclusive(lock, "1", "30", "true")
    finally:
        holder.terminate()
        holder.wait(timeout=10)

    assert result.returncode == 75
    assert result.returncode not in (0, 1, 124)


def test_the_lock_is_released_when_a_run_is_killed(tmp_path: Path) -> None:
    """No staleness rule, because there is nothing stale to reason about.

    A `mkdir` lock outlives the process that made it, so it needs an age rule --
    and an age rule is a second thing that can be wrong. This is the property
    that buys the simpler design, so it is the property that gets a test.
    """
    lock = str(tmp_path / "lock")
    holder = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPTS / "exclusive.py"),
            lock,
            "30",
            "30",
            "sh",
            "-c",
            "sleep 60",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    holder.kill()
    holder.wait(timeout=10)

    assert _exclusive(lock, "10", "10", "true").returncode == 0


# --- native_declared_vs_ran.py ----------------------------------------------


def test_declarations_are_qualified_by_their_class(tmp_path: Path) -> None:
    """`Class.method`, not `method`.

    Bare names agreed for a structural reason nobody had written down: no two
    classes happened to declare the same method name. Two that do would let a
    class which never ran read as complete.
    """
    (tmp_path / "A.swift").write_text(
        "final class Alpha: XCTestCase {\n"
        "    func testShared() {}\n"
        "}\n"
        "final class Beta: XCTestCase {\n"
        "    func testShared() {}\n"
        "}\n"
    )

    declared = _module("native_declared_vs_ran").declared(tmp_path)

    assert declared == {"Alpha.testShared", "Beta.testShared"}


def test_a_helper_taking_arguments_is_not_counted_as_a_case(tmp_path: Path) -> None:
    """`testHelper(for:)` never runs, so counting it fails the gate forever."""
    (tmp_path / "A.swift").write_text(
        "final class Alpha: XCTestCase {\n"
        "    func testReal() {}\n"
        "    func testHelper(for name: String) {}\n"
        "}\n"
    )

    assert _module("native_declared_vs_ran").declared(tmp_path) == {"Alpha.testReal"}


@pytest.mark.parametrize(
    ("source", "why"),
    [
        (
            "import Testing\n@Test func somethingNew() {}\n",
            "swift-testing is invisible to both sides at once",
        ),
        (
            "func testOrphan() {}\n",
            "a case outside a class is attributed to nothing",
        ),
    ],
)
def test_it_refuses_what_it_cannot_count(tmp_path: Path, source: str, why: str) -> None:
    """Refusal, not a quiet zero.

    Both shapes would leave the declared side smaller and the comparison still
    agreeing, so the new cases would go unmeasured while the gate stayed green.
    """
    (tmp_path / "A.swift").write_text(source)

    with pytest.raises(SystemExit) as exit_info:
        _module("native_declared_vs_ran").declared(tmp_path)

    assert "FAIL" in str(exit_info.value), why


def test_an_unreadable_result_bundle_is_refused_rather_than_read_as_empty() -> None:
    """An empty set would read as "nothing ran" -- a verdict about the tests
    drawn from a failure to look at them."""
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "native_declared_vs_ran.py"),
            "native/ScarecrowMacTests",
            "/nonexistent.xcresult",
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )

    assert result.returncode != 0
    assert "FAIL" in result.stdout + result.stderr


# --- native_ios.sh ----------------------------------------------------------


def _classify(log: Path) -> str:
    return subprocess.run(
        [
            "bash",
            "-c",
            f'. "{SCRIPTS}/native_ios.sh"; native_ios_infrastructure_failure "{log}"',
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
    ).stdout.strip()


def test_a_simulator_that_would_not_boot_is_not_reported_as_a_broken_test(
    tmp_path: Path,
) -> None:
    log = tmp_path / "boot.log"
    log.write_text(
        "2026-08-22 xcodebuild[1]: Unable to boot device in current state: Booted\n"
    )

    assert _classify(log) == "1"


def test_an_ordinary_test_failure_is_not_blamed_on_the_machine(tmp_path: Path) -> None:
    """The direction that matters.

    Classifying a real failure as contention would let a broken test through
    with a message telling the author it was not their problem.
    """
    log = tmp_path / "fail.log"
    log.write_text(
        "SessionModelTests.swift:42: error: -[SessionModelTests testThing] : "
        'XCTAssertEqual failed: ("a") is not equal to ("b")\n'
        "** TEST FAILED **\n"
    )

    assert _classify(log) == "0"


def _unreadable(log: Path) -> str:
    return subprocess.run(
        [
            "bash",
            "-c",
            f'. "{SCRIPTS}/native_ios.sh"; native_unreadable_project "{log}"',
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
    ).stdout.strip()


def test_a_project_xcodebuild_cannot_read_is_not_blamed_on_the_change(
    tmp_path: Path,
) -> None:
    """The line a real run produced when macOS revoked Documents access."""
    log = tmp_path / "gone.log"
    log.write_text(
        "xcodebuild: error: 'native/ScarecrowMac.xcodeproj' does not exist.\n"
    )

    assert _unreadable(log) == "1"


def test_a_test_that_prints_a_permission_error_is_still_a_test_failure(
    tmp_path: Path,
) -> None:
    """The direction that would do real damage.

    Scarecrow's own suite asserts on unreadable paths, so "Operation not
    permitted" appears in the log of a genuinely failing test.  Matching the
    words alone would answer "this is about the machine, not your change" to
    somebody whose change is exactly the problem -- and unlike a missed
    classification, that one is believed.
    """
    log = tmp_path / "fail.log"
    log.write_text(
        "SessionArchiveTests.swift:88: error: -[SessionArchiveTests testStaging] : "
        'XCTAssertNil failed: "Operation not permitted" -- '
        "the archive root does not exist\n** TEST FAILED **\n"
    )

    assert _unreadable(log) == "0"
    assert _classify(log) == "0"


def test_a_simulator_failure_is_not_reported_as_an_unreadable_project(
    tmp_path: Path,
) -> None:
    """The two classifiers are asked in order, so they must not both answer."""
    log = tmp_path / "boot.log"
    log.write_text(
        "2026-08-22 xcodebuild[1]: Unable to boot device in current state: Booted\n"
    )

    assert _unreadable(log) == "0"
    assert _classify(log) == "1"


def test_the_simulator_destination_is_resolved_rather_than_written_down() -> None:
    """A literal device name is a push-blocker for everyone the day Xcode drops
    it. Resolution may legitimately find nothing on a machine with no iOS
    runtime, so an empty answer is allowed -- a malformed one is not."""
    resolved = subprocess.run(
        ["bash", "-c", f'. "{SCRIPTS}/native_ios.sh"; native_ios_destination'],
        capture_output=True,
        text=True,
        cwd=ROOT,
    ).stdout.strip()

    if resolved:
        assert resolved.startswith("platform=iOS Simulator,id=")
        assert len(resolved.split("id=")[1]) >= 36


# --- the summary line -------------------------------------------------------
#
# This file's docstring says the gate script cannot run itself from a test, and
# that is still true of the whole script.  Individual blocks of it can be lifted
# out and run, though, and that is worth more than asserting a string appears:
# the defect these two tests pin was a control-flow one, and it was invisible in
# the text of any single line.


def _fragment(pattern: str, *, across_lines: bool = False) -> str:
    """Lift a block out of the real gate script, or say which one is missing.

    Pasting the lines into the test would prove a copy behaves, which is the
    thing this file exists to stop doing.

    `across_lines` is opt-in rather than always on.  With `DOTALL` set for every
    pattern, a single-line one ending in `.*$` matches to the end of the file
    and lifts most of the script -- and because it still *matches*, the "is it
    there" assertion below passes and the wrong block runs.  A search that can
    silently return too much is the same hazard as a fallback that succeeds.
    """
    text = (SCRIPTS / "run_test_suite.sh").read_text()
    flags = re.MULTILINE | (re.DOTALL if across_lines else 0)
    found = re.search(pattern, text, flags)
    assert found is not None, f"the gate script no longer contains {pattern!r}"
    return found.group(0)


def _names_of(legs: list[tuple[str, str | None]]) -> str:
    """The gate's own summary construction, run over a given set of legs.

    `None` is a leg that produced no measurement -- contention, a timeout, no
    simulator, no toolchain.
    """
    body = [
        f'native_leg_unmeasured "native/{name}"'
        if measured is None
        else f'NATIVE_SUMMARY+=("{name} {measured}")'
        for name, measured in legs
    ]
    script = "\n".join(
        [
            "set -u",
            "NATIVE_SUMMARY=()",
            "FAIL_FILES=()",
            "FAILED=0",
            _fragment(r"^native_leg_unmeasured\(\) \{.*?^\}$", across_lines=True),
            *body,
            _fragment(r"^NATIVE_NAMES=.*$"),
            'echo "$NATIVE_NAMES"',
        ]
    )
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_a_leg_that_measured_nothing_still_names_itself_in_the_summary() -> None:
    both = _names_of([("ScarecrowMacTests", "11/11"), ("ScarecrowiOSTests", None)])
    assert "ScarecrowiOSTests not measured" in both

    # The wording is not the point.  The point is that this line cannot be read
    # as the line a gate prints when the iOS leg is not configured at all --
    # which is what it said before, because every failing branch `continue`d
    # past the append and the leg simply vanished from the summary.
    assert both != _names_of([("ScarecrowMacTests", "11/11")])

    # And not "0/0".  A count of zero is a measurement that came back empty;
    # this is the absence of a measurement, and the two have different fixes.
    assert "0/0" not in both


def test_a_run_that_measured_nothing_at_all_still_names_both_legs() -> None:
    """The no-toolchain branch, where the summary array used to stay empty."""
    names = _names_of([("ScarecrowMacTests", None), ("ScarecrowiOSTests", None)])
    assert "ScarecrowMacTests not measured" in names
    assert "ScarecrowiOSTests not measured" in names


def test_no_leg_leaves_the_loop_without_naming_itself() -> None:
    """The shape that caused it: a `continue` that skips the summary append.

    Checked structurally because the failing branches need a real simulator
    failure, a real timeout or a real contending run to reach, and a test that
    can only be driven by those would not be run.
    """
    lines = (SCRIPTS / "run_test_suite.sh").read_text().splitlines()
    continues = [i for i, line in enumerate(lines) if line.strip() == "continue"]
    assert len(continues) >= 2, "the native loop's failing branches have gone"
    for i in continues:
        before = next(
            lines[j].strip() for j in range(i - 1, -1, -1) if lines[j].strip()
        )
        assert before == 'native_leg_unmeasured "$leg_dir"', (
            f"line {i + 1}: a branch leaves the leg loop without naming the leg, "
            f"so the summary omits it. The line before it is {before!r}"
        )
