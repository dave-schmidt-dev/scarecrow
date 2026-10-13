#!/usr/bin/env python3
"""Record the llama-cpp-python version that passed the host grammar tests.

``tests/test_host_tested_versions.py`` fails while ``uv.lock`` resolves a
llama-cpp-python version other than the one in ``tests/host_tested_versions.json``.
Only this script updates that record, and only when the suite runner's
interpreter has the locked version installed, the host-only grammar tests ran
against the configured summary GGUF, and every host-only test passed with no
test skipped. Otherwise it exits non-zero and leaves the record unchanged.
"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "llama-cpp-python"
RECORD = "tests/host_tested_versions.json"
HOST_TEST_FILE = "tests/test_live_summary_grammar.py"
HOST_DECORATOR = "host_only"
RECORD_COMMAND = ".venv/bin/python scripts/record_host_tested_version.py"


def locked_version(lock_path: Path, package: str = PACKAGE) -> str:
    """Return the single version ``uv.lock`` resolves for ``package``."""
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    versions = {
        entry["version"]
        for entry in lock.get("package", [])
        if entry.get("name") == package and "version" in entry
    }
    if len(versions) != 1:
        raise ValueError(f"{lock_path} resolves {package} as {sorted(versions)}")
    return versions.pop()


def version_mismatch(root: Path) -> str | None:
    """Return the failure message when the lock and the host record disagree."""
    locked = locked_version(root / "uv.lock")
    recorded = json.loads((root / RECORD).read_text(encoding="utf-8")).get(PACKAGE)
    if recorded == locked:
        return None
    return (
        f"uv.lock resolves {PACKAGE} {locked}, but the host grammar tests last "
        f"passed with {recorded}. With the summary GGUF configured, run "
        f"`{RECORD_COMMAND}`; it runs `SCARECROW_HOST_TESTS=1 "
        f"SCARECROW_TEST_FILES={HOST_TEST_FILE} bash scripts/run_test_suite.sh` "
        f"and records {locked} only if every host-only test passes."
    )


def host_only_tests(test_file: Path, decorator: str = HOST_DECORATOR) -> set[str]:
    """Return the module-level tests carrying ``@<decorator>``, found by AST."""
    tree = ast.parse(test_file.read_text(encoding="utf-8"))
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(
            isinstance(item, ast.Name) and item.id == decorator
            for item in node.decorator_list
        )
    }


def junit_outcomes(report: Path) -> list[tuple[str, str]]:
    """Return ``(test name, outcome)`` for each testcase in a pytest JUnit report.

    The report is pytest's own output in this script's private ``mkdtemp``
    scratch, not external input; stdlib expat never fetches external entities.
    """
    outcomes = []
    for case in ElementTree.parse(report).getroot().iter("testcase"):
        if case.find("skipped") is not None:
            outcome = "skipped"
        elif case.find("failure") is not None or case.find("error") is not None:
            outcome = "failed"
        else:
            outcome = "passed"
        outcomes.append((case.get("name", ""), outcome))
    return outcomes


def attestation_problems(
    outcomes: list[tuple[str, str]], host_tests: set[str]
) -> list[str]:
    """Explain why a run cannot attest the version; empty means it can."""
    problems = [
        f"{name} {outcome}" for name, outcome in outcomes if outcome != "passed"
    ]
    for test in sorted(host_tests):
        runs = [
            outcome
            for name, outcome in outcomes
            if name == test or name.startswith(f"{test}[")
        ]
        if not runs or any(outcome != "passed" for outcome in runs):
            problems.append(f"host-only test {test} did not pass")
    return problems


def installed_version(python: str) -> str | None:
    """Return ``PACKAGE``'s version as the suite runner's interpreter sees it."""
    probe = f"import importlib.metadata as m; print(m.version({PACKAGE!r}))"
    try:
        result = subprocess.run(
            [python, "-I", "-c", probe],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _run_host_tests(report: Path) -> int:
    """Run the host grammar file through the suite runner with a JUnit report."""
    env = {
        **os.environ,
        "SCARECROW_HOST_TESTS": "1",
        "SCARECROW_TEST_FILES": HOST_TEST_FILE,
        "SCARECROW_PYTEST_REPORT": str(report),
    }
    runner = subprocess.Popen(
        ["bash", str(ROOT / "scripts/run_test_suite.sh")], cwd=ROOT, env=env
    )
    try:
        return runner.wait()
    except BaseException:
        # TERM lets the runner's trap stop its test groups and remove its logs.
        runner.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            runner.wait(timeout=15)
        raise


def _exit_on_signal(signum, _frame) -> None:
    raise SystemExit(128 + signum)


def main() -> int:
    """Attest and record the locked version; return a process exit status."""
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _exit_on_signal)
    locked = locked_version(ROOT / "uv.lock")
    python = os.environ.get("SCARECROW_TEST_PYTHON") or str(ROOT / ".venv/bin/python")
    installed = installed_version(python)
    if installed != locked:
        print(
            f"record: {python} has {PACKAGE} {installed}, but uv.lock resolves "
            f"{locked}; run `uv sync` first. {RECORD} is unchanged.",
            file=sys.stderr,
        )
        return 1
    host_tests = host_only_tests(ROOT / HOST_TEST_FILE)
    if not host_tests:
        print(
            f"record: no @{HOST_DECORATOR} tests in {HOST_TEST_FILE}", file=sys.stderr
        )
        return 1
    scratch = Path(tempfile.mkdtemp(prefix="scarecrow-host-version-"))
    try:
        report = scratch / "host-tests.xml"
        print(
            f"record: running {len(host_tests)} host-only tests in {HOST_TEST_FILE} "
            f"against {PACKAGE} {locked}",
            flush=True,
        )
        status = _run_host_tests(report)
        if status != 0:
            print(f"record: host test run exited {status}; {RECORD} is unchanged")
            return 1
        if not report.is_file():
            print(f"record: the runner wrote no JUnit report; {RECORD} is unchanged")
            return 1
        problems = attestation_problems(junit_outcomes(report), host_tests)
        if problems:
            print("record: not attested; " + "; ".join(problems), file=sys.stderr)
            print(f"record: {RECORD} is unchanged", file=sys.stderr)
            return 1
        record_path = ROOT / RECORD
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record[PACKAGE] = locked
        record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        print(f"record: {PACKAGE} {locked} recorded in {RECORD}")
        return 0
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
