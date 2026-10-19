"""Sliding-window scheduling and test discovery in scripts/run_test_suite.sh."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from tests.helpers import ROOT, suite_test_files

# Each synthetic job appends "<event> <file> <monotonic>" to events.log in the
# fixture root, which is the runner's working directory.
_EVENT_WORKER = """
import os, sys, time
name = os.path.basename(sys.argv[-1])
def mark(event):
    with open("events.log", "a", encoding="utf-8") as log:
        log.write(f"{event} {name} {time.monotonic()}\\n")
mark("start")
if "slow" in name:
    time.sleep(3)
with open("env.log", "a", encoding="utf-8") as log:
    log.write(os.environ.get("SCARECROW_TEST_TIMEOUT_SCALE", "-") + "\\n")
mark("end")
"""


def _repo(tmp_path: Path, *tests: str, excludes: str | None = None) -> Path:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / ".venv/bin").mkdir(parents=True)
    (root / "tests").mkdir()
    runner = (ROOT / "scripts/run_test_suite.sh").read_text(encoding="utf-8")
    (root / "scripts/run_test_suite.sh").write_text(runner, encoding="utf-8")
    (root / "scripts/run_pytest_file.py").write_text(_EVENT_WORKER, encoding="utf-8")
    (root / ".venv/bin/python").symlink_to(sys.executable)
    for relative in tests:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    if excludes is not None:
        (root / "tests/suite_excludes.txt").write_text(excludes, encoding="utf-8")
    return root


def _run(root: Path, **extra_env: str) -> subprocess.CompletedProcess[str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("SCARECROW_TEST_")
    }
    env.update({"TMPDIR": str(root), "SCARECROW_TEST_JOBS": "2", **extra_env})
    return subprocess.run(
        ["bash", "scripts/run_test_suite.sh"],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )


def _events(root: Path) -> dict[tuple[str, str], float]:
    events = {}
    for line in (root / "events.log").read_text(encoding="utf-8").splitlines():
        event, name, stamp = line.split()
        events[(event, name)] = float(stamp)
    return events


def _ran(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [
        line.split()[1]
        for line in result.stdout.splitlines()
        if line.startswith("RUN: ")
    ]


def test_freed_slot_starts_next_file_while_slow_file_still_runs(tmp_path: Path) -> None:
    root = _repo(
        tmp_path, "tests/test_a_slow.py", "tests/test_b_fast.py", "tests/test_c_fast.py"
    )
    result = _run(root)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "3 passed (3 files)" in result.stdout
    events = _events(root)
    # A batch of two would hold test_c until the slow test_a finished.
    assert events[("start", "test_c_fast.py")] < events[("end", "test_a_slow.py")]


def test_window_never_exceeds_the_job_cap(tmp_path: Path) -> None:
    names = [f"tests/test_{index}_slow.py" for index in range(3)]
    root = _repo(tmp_path, *names)
    result = _run(root)
    assert result.returncode == 0, result.stdout + result.stderr
    events = _events(root)
    third_start = max(stamp for (event, _), stamp in events.items() if event == "start")
    first_end = min(stamp for (event, _), stamp in events.items() if event == "end")
    assert third_start >= first_end


def test_discovery_finds_nested_files_and_honors_excludes(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        "tests/test_b.py",
        "tests/unit/test_nested.py",
        "tests/test_skip.py",
        "tests/__pycache__/test_cached.py",
        "tests/helper_not_a_test.py",
        excludes="# reason comments are ignored\n\ntests/test_skip.py  # why\n",
    )
    result = _run(root)
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(_ran(result)) == ["tests/test_b.py", "tests/unit/test_nested.py"]
    assert "2 passed (2 files)" in result.stdout


def test_list_mode_prints_the_selection_and_runs_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path, "tests/test_b.py", "tests/test_a.py")
    result = _run(root, SCARECROW_TEST_LIST="1")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["tests/test_a.py", "tests/test_b.py"]
    assert not (root / "events.log").exists()

    result = _run(root, SCARECROW_TEST_LIST="1", SCARECROW_TEST_FILES="tests/test_b.py")
    assert result.stdout.splitlines() == ["tests/test_b.py"]


def test_excluded_file_cannot_be_selected(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        "tests/test_a.py",
        "tests/test_skip.py",
        excludes="tests/test_skip.py\n",
    )
    result = _run(root, SCARECROW_TEST_FILES="tests/test_skip.py")
    assert result.returncode == 2
    assert "unregistered file 'tests/test_skip.py'" in result.stderr


def test_stale_exclude_fails_before_launch(tmp_path: Path) -> None:
    root = _repo(tmp_path, "tests/test_a.py", excludes="tests/test_gone.py  # old\n")
    result = _run(root)
    assert result.returncode == 2
    assert "'tests/test_gone.py' does not exist" in result.stderr
    assert "RUN:" not in result.stdout


def test_empty_discovery_fails_closed(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    result = _run(root)
    assert result.returncode == 2
    assert "No test files discovered" in result.stderr
    assert "passed" not in result.stdout


def test_invalid_job_cap_is_rejected(tmp_path: Path) -> None:
    root = _repo(tmp_path, "tests/test_a.py")
    for value in ("0", "-1", "two"):
        result = _run(root, SCARECROW_TEST_JOBS=value)
        assert result.returncode == 2
        assert "Invalid SCARECROW_TEST_JOBS" in result.stderr


def test_timeout_scale_reaches_the_isolated_job(tmp_path: Path) -> None:
    root = _repo(tmp_path, "tests/test_a.py")
    result = _run(root, SCARECROW_TEST_TIMEOUT_SCALE="2.5")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "env.log").read_text(encoding="utf-8") == "2.5\n"


def _excludes() -> dict[str, str]:
    entries = {}
    text = (ROOT / "tests/suite_excludes.txt").read_text(encoding="utf-8")
    for line in text.splitlines():
        path, _, reason = line.partition("#")
        if path.strip():
            entries[path.strip()] = reason.strip()
    return entries


def test_every_exclude_exists_and_states_a_reason() -> None:
    for path, reason in _excludes().items():
        assert (ROOT / path).is_file(), f"excluded file no longer exists: {path}"
        assert reason, f"{path} is excluded from the gate without a reason"


def test_gate_runs_every_test_file_on_disk_except_excludes() -> None:
    """rglob, not glob: a nested tests/unit/test_x.py must still run."""
    on_disk = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").rglob("test_*.py")
        if "__pycache__" not in path.parts
    }
    gate = suite_test_files()
    assert len(gate) == len(set(gate))
    assert set(gate) == on_disk - set(_excludes())
