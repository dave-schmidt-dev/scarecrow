"""A llama-cpp-python bump fails the suite until the host grammar tests rerun.

``tests/host_tested_versions.json`` records the version last verified with
``SCARECROW_HOST_TESTS=1``; only ``scripts/record_host_tested_version.py``
updates it. The record script is exercised in a synthetic project whose suite
runner and interpreter are fakes, so no host model or GGUF is needed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import record_host_tested_version as record

ROOT = Path(__file__).resolve().parents[1]
LOCKED = "0.3.33"
STALE = "0.3.30"

_LOCK = """version = 1

[[package]]
name = "llama-cpp-python"
version = "{version}"

[[package]]
name = "numpy"
version = "2.0.0"
"""

_GRAMMAR_TESTS = """import pytest

host_only = pytest.mark.skipif(True, reason="host-only")


def test_hermetic():
    pass


@host_only
@pytest.mark.parametrize("name", ["a", "b"])
def test_host_every_grammar(name):
    pass


@host_only
def test_host_old_cap():
    pass
"""

_FAKE_RUNNER = """#!/usr/bin/env bash
printf '%s|%s|%s\\n' "$SCARECROW_HOST_TESTS" "$SCARECROW_TEST_FILES" \\
  "$SCARECROW_PYTEST_REPORT" >> "$FAKE_RUNNER_LOG"
[[ -n "${FAKE_JUNIT:-}" ]] && cp "$FAKE_JUNIT" "$SCARECROW_PYTEST_REPORT"
exit "${FAKE_RUNNER_EXIT:-0}"
"""

PASSING = [
    ("test_hermetic", "passed"),
    ("test_host_every_grammar[a]", "passed"),
    ("test_host_every_grammar[b]", "passed"),
    ("test_host_old_cap", "passed"),
]


def _junit(cases: list[tuple[str, str]]) -> str:
    body = {"passed": "", "skipped": '<skipped message="host-only"/>'}
    rows = "".join(
        f'<testcase classname="tests.test_live_summary_grammar" name="{name}">'
        f"{body[outcome]}</testcase>"
        for name, outcome in cases
    )
    return (
        f'<?xml version="1.0"?><testsuites><testsuite>{rows}</testsuite></testsuites>'
    )


def test_recorded_version_matches_uv_lock() -> None:
    message = record.version_mismatch(ROOT)
    assert message is None, message


def test_version_check_fails_for_a_mismatched_lock(tmp_path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / record.RECORD).write_text(json.dumps({record.PACKAGE: LOCKED}))
    (tmp_path / "uv.lock").write_text(_LOCK.format(version=LOCKED))
    assert record.version_mismatch(tmp_path) is None
    (tmp_path / "uv.lock").write_text(_LOCK.format(version="0.3.99"))
    message = record.version_mismatch(tmp_path)
    assert message is not None
    for expected in (
        "0.3.99",
        LOCKED,
        "scripts/record_host_tested_version.py",
        "SCARECROW_HOST_TESTS=1",
        "SCARECROW_TEST_FILES=tests/test_live_summary_grammar.py",
    ):
        assert expected in message


def test_host_only_tests_are_found_in_the_real_grammar_file() -> None:
    assert record.host_only_tests(ROOT / record.HOST_TEST_FILE) == {
        "test_host_llama_cpp_accepts_every_production_grammar",
        "test_host_precheck_rejects_the_old_overview_cap",
    }


def _project(tmp_path: Path, *, installed: str) -> tuple[Path, dict[str, str]]:
    """Synthetic checkout running the real record script against fakes."""
    root = tmp_path / "repo"
    for directory in ("scripts", "tests", ".venv/bin"):
        (root / directory).mkdir(parents=True)
    shutil.copy2(ROOT / "scripts/record_host_tested_version.py", root / "scripts")
    (root / "scripts/run_test_suite.sh").write_text(_FAKE_RUNNER)
    python = root / ".venv/bin/python"
    python.write_text(f"#!/usr/bin/env bash\necho {installed}\n")
    python.chmod(0o755)
    (root / "uv.lock").write_text(_LOCK.format(version=LOCKED))
    (root / record.RECORD).write_text(json.dumps({record.PACKAGE: STALE}) + "\n")
    (root / record.HOST_TEST_FILE).write_text(_GRAMMAR_TESTS)
    scratch_parent = tmp_path / "tmp"
    scratch_parent.mkdir()
    env = {**os.environ, "TMPDIR": str(scratch_parent)}
    env["FAKE_RUNNER_LOG"] = str(tmp_path / "runner.log")
    for name in ("SCARECROW_TEST_PYTHON", "SCARECROW_TEST_FILES", "FAKE_JUNIT"):
        env.pop(name, None)
    return root, env


def _record(root: Path, env: dict[str, str], tmp_path: Path, cases=None, **extra):
    if cases is not None:
        junit = tmp_path / "canned.xml"
        junit.write_text(_junit(cases))
        env = {**env, "FAKE_JUNIT": str(junit)}
    result = subprocess.run(
        [sys.executable, str(root / "scripts/record_host_tested_version.py")],
        cwd=root,
        env={**env, **extra},
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert not any((tmp_path / "tmp").iterdir()), "record script left its scratch"
    recorded = json.loads((root / record.RECORD).read_text())[record.PACKAGE]
    return result, recorded


def test_record_writes_the_lock_version_after_a_clean_host_run(tmp_path) -> None:
    root, env = _project(tmp_path, installed=LOCKED)
    result, recorded = _record(root, env, tmp_path, PASSING)
    assert result.returncode == 0, result.stderr
    assert recorded == LOCKED
    host, files, report = (tmp_path / "runner.log").read_text().strip().split("|")
    assert (host, files) == ("1", record.HOST_TEST_FILE)
    assert Path(report).is_relative_to(tmp_path / "tmp")


@pytest.mark.parametrize(
    ("cases", "runner_exit"),
    [
        (
            [
                (name, "passed" if name == "test_hermetic" else "skipped")
                for name, _ in PASSING
            ],
            "0",
        ),
        ([case for case in PASSING if case[0] != "test_host_old_cap"], "0"),
        (PASSING, "1"),
        (None, "0"),
    ],
    ids=["all-host-skipped", "host-test-absent", "runner-failed", "no-report"],
)
def test_record_refuses_unattested_runs(tmp_path, cases, runner_exit) -> None:
    root, env = _project(tmp_path, installed=LOCKED)
    result, recorded = _record(root, env, tmp_path, cases, FAKE_RUNNER_EXIT=runner_exit)
    assert result.returncode != 0
    assert recorded == STALE
    assert "unchanged" in result.stdout + result.stderr


def test_record_refuses_an_interpreter_without_the_locked_version(tmp_path) -> None:
    root, env = _project(tmp_path, installed="0.3.32")
    result, recorded = _record(root, env, tmp_path, PASSING)
    assert result.returncode != 0
    assert recorded == STALE
    assert "uv sync" in result.stderr
    assert not (tmp_path / "runner.log").exists(), "host tests ran on a stale venv"


def test_real_runner_leaves_a_junit_report_at_the_requested_path(tmp_path) -> None:
    report = tmp_path / "report.xml"
    env = {**os.environ}
    for name in ("SCARECROW_HOST_TESTS", "SCARECROW_TEST_PYTHON"):
        env.pop(name, None)
    env["SCARECROW_TEST_FILES"] = record.HOST_TEST_FILE
    env["SCARECROW_PYTEST_REPORT"] = str(report)
    result = subprocess.run(
        ["bash", "scripts/run_test_suite.sh"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=200,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outcomes = record.junit_outcomes(report)
    assert ("test_missing_private_attributes_skip_the_precheck", "passed") in outcomes
    # Without SCARECROW_HOST_TESTS the host tests skip, so this run cannot attest.
    host = record.host_only_tests(ROOT / record.HOST_TEST_FILE)
    assert record.attestation_problems(outcomes, host)


@pytest.mark.parametrize(
    "overrides",
    [
        {"SCARECROW_PYTEST_REPORT": "relative/report.xml"},
        {
            "SCARECROW_TEST_FILES": (
                "tests/test_host_tested_versions.py,tests/test_live_summary_grammar.py"
            )
        },
    ],
    ids=["relative-path", "several-files"],
)
def test_runner_rejects_an_ambiguous_report_request(tmp_path, overrides) -> None:
    env = {
        **os.environ,
        "SCARECROW_TEST_FILES": record.HOST_TEST_FILE,
        "SCARECROW_PYTEST_REPORT": str(tmp_path / "report.xml"),
        **overrides,
    }
    result = subprocess.run(
        ["bash", "scripts/run_test_suite.sh"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert "Invalid SCARECROW_PYTEST_REPORT" in result.stderr
    assert not (tmp_path / "report.xml").exists()
