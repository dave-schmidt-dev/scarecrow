"""Tests for the shell-based suite runner."""

from __future__ import annotations

import re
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
    # Only the WIRING is asserted textually, because only the wiring is
    # textual; the effects it wires up are executed in the test below.
    #
    # This previously read `assert "FAILED=1" in tail` and broke when that line
    # was folded into `native_leg_unmeasured` -- a refactor that preserved the
    # behaviour exactly. It pinned a spelling that happened to sit nearby
    # rather than anything the branch does.
    tail = stage[stage.index("xcodebuild unavailable") :]
    assert 'native_leg_unmeasured "$leg_dir"' in tail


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

    Every term is a `${#array[@]}` for that reason, including the static
    subject-in-target checks, which were briefly a written-down `+ 1` -- the
    exact shape this refuses.
    """
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "${#NATIVE_LEGS[@]}" in script
    assert (
        "TOTAL_UNITS=$(( ${#TEST_FILES[@]} + ${#NATIVE_LEGS[@]}"
        " + ${#SUBJECT_TARGET_CHECKS[@]} + ${#BUILT_PRODUCT_CHECKS[@]} ))" in script
    )
    # Every addend derives from a list; a bare integer among them is the defect.
    total = script.split("TOTAL_UNITS=$((", 1)[1].split("))", 1)[0]
    addends = [term.strip() for term in total.split("+")]
    assert addends, (
        "the expression did not parse; that is this test failing, not the gate passing"
    )
    for term in addends:
        assert term.startswith("${#") and term.endswith("[@]}"), (
            f"TOTAL_UNITS addend {term!r} is not the length of a list, so it "
            "keeps printing that unit's credit after the unit stops running"
        )


def test_a_subject_missing_from_a_test_target_fails_the_gate() -> None:
    """Every other counter in this gate counts *tests*.

    A production type absent from the test target can be named by no test file,
    so no test file declares a case about it, so declared and ran agree at a
    smaller number that reads as correct. Two iOS sources sat outside
    `ScarecrowiOSTests` on exactly that silence.
    """
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "native_subject_in_test_target.py" in script
    # Outside the native leg loop on purpose: gating a static fact on a dynamic
    # run means any other reason the leg failed also hides this one.
    _, _, after_legs = script.partition("NATIVE_LEGS=(")
    after_legs = after_legs.split('rm -rf "$TMPDIR_LOGS"', 1)[0]
    assert "native_subject_in_test_target.py" in after_legs
    loop_body = after_legs.split("SUBJECT_TARGET_CHECKS=(", 1)[1].split("done", 1)[0]
    assert "xcodebuild" not in loop_body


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


def _run_native_leg_unmeasured(leg: str) -> dict[str, str]:
    """Execute the gate's real ``native_leg_unmeasured`` body in a subshell.

    The gate cannot be run from a test, so its branches are otherwise pinned by
    string-matching the script -- which proves the text exists, not that it does
    anything, and which is exactly what rotted in the test above. This lifts the
    function body out of the script and runs it against initialised copies of
    the three globals it touches, so a change that keeps the spelling while
    dropping an effect is observable rather than merely unlikely.

    Two ways the extraction itself could lie, both guarded, because a probe that
    silently measures the wrong text is worse than no probe:

    * Getting nothing -- a rename makes ``index`` raise, so it fails loudly.
    * Getting too much -- ``index`` returns the FIRST ``\n}\n``, but a guard
      that only asked "did I find a fragment" would pass just as happily on one
      that ran to the end of the file. The bounds below are asserted, not
      assumed.
    """
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    start = script.index("native_leg_unmeasured() {")
    end = script.index("\n}\n", start) + len("\n}\n")
    body = script[start:end]
    # Bounds only -- deliberately NOT a check for any effect the tests below
    # assert. A guard that looked for `FAILED=1` would fire first when that
    # line was deleted and report "extracted the wrong block", which is a
    # false diagnosis: the extraction was fine and the behaviour was gone.
    # Structural checks here, behavioural ones there, and no overlap.
    assert body.startswith("native_leg_unmeasured() {")
    assert body.rstrip().endswith("}")
    # A shell function closes on a column-0 brace, so an over-long fragment
    # means the terminator moved, not that the function grew this much.
    assert len(body.splitlines()) <= 8, f"extracted too much:\n{body}"

    probe = (
        "FAILED=0; FAIL_FILES=(); NATIVE_SUMMARY=()\n"
        f"{body}\n"
        f'native_leg_unmeasured "{leg}"\n'
        'printf "FAILED=%s\\n" "$FAILED"\n'
        'printf "FAIL_FILES=%s\\n" "${FAIL_FILES[*]}"\n'
        'printf "SUMMARY=%s\\n" "${NATIVE_SUMMARY[*]}"\n'
    )
    out = subprocess.run(
        ["bash", "-c", probe], capture_output=True, text=True, check=True
    ).stdout
    return dict(line.split("=", 1) for line in out.strip().splitlines())


def test_an_unmeasured_leg_fails_the_run_and_still_names_itself() -> None:
    """A leg that measured nothing must not vanish from the summary line.

    Every failing branch in the native loop ``continue``s, so none of them reach
    the ``NATIVE_SUMMARY+=`` at the bottom of the iteration. A leg that hit
    contention, timed out, or found no simulator was named in ``FAIL:`` and then
    absent from the summary -- and a summary naming one leg is spelled
    identically to a gate with only one leg configured. The ``FAIL:`` line says
    otherwise, but the summary is the line that gets read.

    All three effects are asserted together. The helper sets them in one body,
    so a partial edit that keeps the summary append while dropping ``FAILED=1``
    would leave the run green while still printing the warning.
    """
    seen = _run_native_leg_unmeasured("native/ScarecrowiOSTests")

    assert seen["FAILED"] == "1", "an unmeasured leg must fail the run"
    assert seen["FAIL_FILES"] == "native/ScarecrowiOSTests"
    assert "ScarecrowiOSTests" in seen["SUMMARY"], "the leg must name itself"
    assert "not measured" in seen["SUMMARY"]
    # "0/0" would be a result. This is the absence of one, and it has to read
    # differently or it sails past a reader the same way the omission did.
    assert "0/0" not in seen["SUMMARY"]


def _manifest_files() -> set[str]:
    """The test files `TEST_FILES=( ... )` actually names.

    Scoped to the array rather than grepping the whole script: the runner
    mentions test paths in comments and in NATIVE_LEGS too, and a comment
    that happens to name a file would otherwise read as that file being
    wired in -- the same "the text exists, so the thing must be happening"
    mistake `scripts/native_case_counts.sh` was split out to avoid.
    """
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    start = script.index("TEST_FILES=(")
    end = script.index("\n)", start)
    body = script[start:end]
    return {
        line.strip()
        for line in body.splitlines()[1:]
        if line.strip().startswith("tests/")
    }


def _selects_no_cases(path: str) -> bool:
    """True if the gate's own pytest invocation would collect nothing here.

    This is the ONLY honest exemption from the manifest: `pyproject.toml`
    sets `addopts = "-m 'not integration'"`, so a file whose every case is
    marked `integration` contributes nothing to a default run and omitting
    it costs no coverage. Asking pytest -- with project config loaded --
    beats matching on a marker name or a filename, both of which claim the
    exemption for a file that also holds unmarked cases nobody is running.
    """
    proc = subprocess.run(
        ["uv", "run", "pytest", "--collect-only", "-q", path],
        capture_output=True,
        text=True,
    )
    # "no tests collected (N deselected)" is pytest's exact wording for the
    # deselected-everything case; a file with live cases says "N tests
    # collected" instead, so this discriminates rather than always exempting.
    return "no tests collected" in proc.stdout


def test_every_test_file_on_disk_is_wired_into_the_runner() -> None:
    """A test file absent from `TEST_FILES` never runs, and nothing says so.

    The gate reports "N passed (N units: N files, ...)" off the manifest's
    own length, so an unwired file leaves the count self-consistent and
    green while its cases sit unexecuted -- a total that is computed from
    the list of things measured can never report the thing it never looked
    at. That is the failure this whole file keeps circling, and until now
    the manifest itself was the one place it wasn't checked.

    Deliberately a set comparison against the filesystem, not a count: a
    count matches just as well when a file is added and another deleted in
    the same change, and this runs in a repo where three sessions edit the
    manifest concurrently.
    """
    on_disk = {str(p) for p in Path("tests").glob("test_*.py")}
    manifest = _manifest_files()

    missing = sorted(on_disk - manifest)
    unexempt = [path for path in missing if not _selects_no_cases(path)]
    assert not unexempt, (
        "test files exist but are not in TEST_FILES, so the gate never runs "
        f"them and its green count never saw them: {unexempt}. Add them to "
        "the array in scripts/run_test_suite.sh."
    )

    stale = sorted(manifest - on_disk)
    assert not stale, (
        f"TEST_FILES names files that no longer exist: {stale}. The gate "
        "counts these as units, so the total overstates what ran."
    )


_PROJECT = Path("native/ScarecrowMac.xcodeproj/project.pbxproj")


def _sources_phase_id(text: str, target: str) -> str:
    """The id of one native target's Compile Sources phase.

    Derived from the target rather than remembered, because the whole point
    below is that pointing a check at the wrong phase asks a question whose
    answer is confidently wrong rather than obviously missing.
    """
    tgt = re.search(
        r"[A-F0-9]{24}\s*/\* " + re.escape(target) + r" \*/\s*=\s*\{\s*isa = "
        r"PBXNativeTarget;[\s\S]*?buildPhases = \(([^)]*)\)",
        text,
    )
    assert tgt, f"no native target named {target} in {_PROJECT}"
    phases = set(re.findall(r"[A-F0-9]{24}", tgt.group(1)))
    sources = set(
        re.findall(
            r"([A-F0-9]{24})\s*/\* Sources \*/\s*=\s*\{\s*isa = "
            r"PBXSourcesBuildPhase;",
            text,
        )
    )
    found = sorted(phases & sources)
    assert len(found) == 1, f"{target} has {len(found)} Sources phases, expected 1"
    return found[0]


def _sources_phase_files(text: str, phase_id: str) -> set[str]:
    """The file names one Sources phase compiles.

    Asserts instead of returning an empty set when the parse misses. An empty
    set satisfies every membership question asked of it, so a regex that
    stopped matching after a project-format change would read as a clean tree.
    """
    phase = re.search(
        re.escape(phase_id) + r"\s*/\* Sources \*/\s*=\s*\{\s*isa = "
        r"PBXSourcesBuildPhase;[\s\S]*?files = \(([^)]*)\)",
        text,
    )
    assert phase, f"no Sources phase {phase_id} in {_PROJECT}"
    ids = re.findall(r"[A-F0-9]{24}", phase.group(1))
    assert ids, f"Sources phase {phase_id} holds no build files"
    names = dict(
        re.findall(
            r"([A-F0-9]{24})\s*/\* (\S+\.swift) in Sources \*/"
            r"\s*=\s*\{\s*isa = PBXBuildFile",
            text,
        )
    )
    return {names[i] for i in ids if i in names}


def _build_settings(text: str, target: str) -> str:
    """Every build configuration of one target, concatenated."""
    tgt = re.search(
        r"[A-F0-9]{24}\s*/\* " + re.escape(target) + r" \*/\s*=\s*\{\s*isa = "
        r"PBXNativeTarget;\s*buildConfigurationList = ([A-F0-9]{24})",
        text,
    )
    assert tgt, f"no native target named {target} in {_PROJECT}"
    lst = re.search(
        re.escape(tgt.group(1))
        + r"\s*/\*[^*]*\*/\s*=\s*\{\s*isa = XCConfigurationList;"
        + r"[\s\S]*?buildConfigurations = \(([^)]*)\)",
        text,
    )
    assert lst, f"no configuration list for {target}"
    ids = re.findall(r"[A-F0-9]{24}", lst.group(1))
    assert ids, f"{target} has no build configurations"
    bodies = []
    for cfg in ids:
        body = re.search(
            re.escape(cfg)
            + r"\s*/\* \S+ \*/\s*=\s*\{\s*isa = XCBuildConfiguration;"
            + r"[\s\S]*?buildSettings = \{([^}]*)\}",
            text,
        )
        assert body, f"no build settings for {target} configuration {cfg}"
        bodies.append(body.group(1))
    return "\n".join(bodies)


def _subject_check_phases() -> dict[str, str]:
    """sources-dir -> sources-phase-id, as the gate is actually configured."""
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "SUBJECT_TARGET_CHECKS=(" in script
    block = script.split("SUBJECT_TARGET_CHECKS=(", 1)[1].split(")", 1)[0]
    entries = re.findall(r'"([^"|]+)\|[^"|]+\|([A-F0-9]{24})"', block)
    assert entries, "SUBJECT_TARGET_CHECKS parsed as empty"
    return dict(entries)


def assert_bundle_topology(text: str) -> None:
    """Each subject check asks the question its target's topology makes true.

    `native_subject_in_test_target.py` asks whether a subject is compiled into
    a phase, and *which* phase is the right one is not a property of the
    checker. It follows from how the test bundle reaches its subjects, and the
    two bundles here differ:

    * `ScarecrowiOSTests` sets no `TEST_HOST`, so it is standalone and has to
      compile each subject into itself. Its own Sources phase is the question.
    * `ScarecrowMacTests` sets `TEST_HOST`/`BUNDLE_LOADER` and reaches its
      subjects through `@testable import ScarecrowMac`. The *app's* Sources
      phase is the question, and a subject additionally compiled into the test
      bundle is a defect: Swift name lookup prefers the current module, so the
      tests would bind to the test bundle's own copy and pass while exercising
      a type that is not the one that ships.

    That derivation existed only in the checker's docstring, in the file whose
    thesis is that prose explaining an absence is the last thing that makes
    anyone check the absence. A peer hitting `cannot find type X in scope` on a
    Mac test would reasonably apply the fix that worked on iOS -- add the
    subject to the test target -- and nothing in this gate would notice: the
    build is clean, declared still equals ran, and the ScarecrowCore check
    still passes because the sources are also still in the app.

    It cuts the other way too. If `ScarecrowiOSTests` ever gains a `TEST_HOST`
    -- plausible when the M8 UI target lands -- the iOS profile would start
    demanding the 22 memberships that would by then be the defect.

    Split from its test so the mutation proofs can drive it with a doctored
    project file rather than the real one.
    """
    hosted = _build_settings(text, "ScarecrowMacTests")
    standalone = _build_settings(text, "ScarecrowiOSTests")
    checks = _subject_check_phases()

    assert "TEST_HOST = " in hosted, (
        "ScarecrowMacTests no longer sets TEST_HOST, so it is not a hosted "
        "bundle and cannot reach ScarecrowMac through @testable import. The "
        "ScarecrowCore check in SUBJECT_TARGET_CHECKS is asking about the "
        "wrong target."
    )
    for setting in ("TEST_HOST = ", "BUNDLE_LOADER = "):
        assert setting not in standalone, (
            f"ScarecrowiOSTests now sets {setting.strip(' =')}, so it reaches "
            "its subjects through a host and must no longer compile them in. "
            "The ScarecrowiOS check in SUBJECT_TARGET_CHECKS now demands the "
            "memberships that are the defect."
        )

    assert checks["native/ScarecrowiOS"] == _sources_phase_id(
        text, "ScarecrowiOSTests"
    ), "the standalone iOS bundle is checked against some other target's phase."
    assert checks["native/ScarecrowCore"] == _sources_phase_id(text, "ScarecrowMac"), (
        "the hosted Mac bundle's subjects are checked against some other "
        "target's phase. Pointing this at ScarecrowMacTests reports all three "
        "as missing while they are correctly configured."
    )

    core = {p.name for p in Path("native/ScarecrowCore").glob("*.swift")}
    assert core, "no ScarecrowCore sources on disk; this test proved nothing."
    test_bundle = _sources_phase_files(
        text, _sources_phase_id(text, "ScarecrowMacTests")
    )
    both = sorted(core & test_bundle)
    assert not both, (
        f"compiled into both ScarecrowMac and ScarecrowMacTests: {both}. The "
        "test bundle gets its own copy and Swift resolves the unqualified name "
        "to that one, so the Mac tests pass against a type that is not the one "
        "that ships. Remove it from the test target; @testable import reaches "
        "it through the host."
    )


def test_each_subject_check_matches_how_its_bundle_finds_subjects() -> None:
    assert_bundle_topology(_PROJECT.read_text(encoding="utf-8"))
