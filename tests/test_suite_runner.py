"""Tests for the shell-based suite runner."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest


def test_runner_script_runs_isolated_processes_for_files() -> None:
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "env -i" in script
    assert "DYLD_FALLBACK_LIBRARY_PATH" in script
    assert "/opt/homebrew/lib" in script
    assert '"$(uname -s)" = "Darwin"' in script
    assert "run_pytest_file.py" in script
    assert "tests/test_app.py" in script
    assert "tests/test_native_runtime_liveness.py" in script
    assert "tests/test_native_bridge_close_and_teardown.py" in script
    assert "tests/test_app_recording_lifecycle.py" in script
    assert "tests/test_setup.py" in script
    assert "tests/test_transcriber.py" in script
    assert "tests/test_suite_runner.py" in script
    # Parallel execution: files run as background jobs
    assert "PIDS" in script
    assert "wait" in script
    # No SIGSEGV suppression — segfaults are real failures
    assert "139" not in script


def _suite_fixture(tmp_path: Path, worker_source: str) -> Path:
    """Run the real shell runner against one synthetic test file."""
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / ".venv/bin").mkdir(parents=True)
    (root / "tests").mkdir()
    script = Path("scripts/run_test_suite.sh").read_text(encoding="utf-8")
    script = re.sub(
        r"^TEST_FILES=\(\n.*?^\)$",
        "TEST_FILES=(\n  tests/test_synthetic.py\n)",
        script,
        count=1,
        flags=re.DOTALL | re.MULTILINE,
    )
    (root / "scripts/run_test_suite.sh").write_text(script, encoding="utf-8")
    (root / "scripts/run_pytest_file.py").write_text(worker_source, encoding="utf-8")
    (root / "tests/test_synthetic.py").write_text("", encoding="utf-8")
    (root / ".venv/bin/python").symlink_to(sys.executable)
    return root


def _run_suite_fixture(
    root: Path, timeout: str | None, **extra_env: str
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "TMPDIR": str(root), "SCARECROW_TEST_JOBS": "1"}
    env.pop("SCARECROW_TEST_FILES", None)
    env.update(extra_env)
    if timeout is not None:
        env["SCARECROW_TEST_FILE_TIMEOUT_SECONDS"] = timeout
    else:
        env.pop("SCARECROW_TEST_FILE_TIMEOUT_SECONDS", None)
    return subprocess.run(
        ["bash", "scripts/run_test_suite.sh"],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=12,
        check=False,
    )


def _process_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_suite_timeout_kills_test_process_and_descendant(tmp_path: Path) -> None:
    root = _suite_fixture(
        tmp_path,
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "root = Path(os.environ['TMPDIR'])\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(30)'])\n"
        "(root / 'test_pid').write_text(str(os.getpid()))\n"
        "(root / 'child_pid').write_text(str(child.pid))\n"
        "time.sleep(30)\n",
    )
    result = _run_suite_fixture(root, "5")
    assert result.returncode != 0
    assert "TIMEOUT: tests/test_synthetic.py (>5s)" in result.stdout
    assert "1 failed, 0 passed" in result.stdout
    assert not list(root.glob("scarecrow-test-*")), "failed run left its log directory"
    for name in ("test_pid", "child_pid"):
        pid = int((root / name).read_text(encoding="utf-8"))
        for _ in range(20):
            if not _process_running(pid):
                break
            time.sleep(0.1)
        assert not _process_running(pid), f"{name} survived timeout: {pid}"


@pytest.mark.parametrize("timeout", ["0", "-1", "abc", "1.5", "01"])
def test_suite_rejects_invalid_timeout_before_launch(
    tmp_path: Path, timeout: str
) -> None:
    root = _suite_fixture(
        tmp_path,
        "from pathlib import Path\n"
        "import os\n"
        "(Path(os.environ['TMPDIR']) / 'started').write_text('yes')\n",
    )
    result = _run_suite_fixture(root, timeout)
    assert result.returncode == 2
    assert "expected a positive integer" in result.stderr
    assert not (root / "started").exists()


def test_suite_uses_240_second_default(tmp_path: Path) -> None:
    root = _suite_fixture(tmp_path, "print('done')\n")
    result = _run_suite_fixture(root, None)
    assert result.returncode == 0, result.stderr
    assert "RUN: tests/test_synthetic.py (timeout 240s)" in result.stdout
    assert "PASS: tests/test_synthetic.py" in result.stdout


def test_suite_signal_removes_its_temp_log_directory(tmp_path: Path) -> None:
    """An interrupted runner removes its own log directory through EXIT cleanup."""
    root = _suite_fixture(
        tmp_path,
        "import os, time\n"
        "from pathlib import Path\n"
        "(Path(os.environ['TMPDIR']) / 'worker_pid').write_text(str(os.getpid()))\n"
        "time.sleep(30)\n",
    )
    env = {**os.environ, "TMPDIR": str(root), "SCARECROW_TEST_JOBS": "1"}
    env.pop("SCARECROW_TEST_FILE_TIMEOUT_SECONDS", None)
    env.pop("SCARECROW_TEST_FILES", None)
    runner = subprocess.Popen(
        ["bash", "scripts/run_test_suite.sh"],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    log_directory = root / f"scarecrow-test-{runner.pid}"
    worker_marker = root / "worker_pid"
    worker_pid: int | None = None
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not worker_marker.exists():
            if runner.poll() is not None:
                break
            time.sleep(0.05)
        assert worker_marker.exists(), "synthetic test worker did not start"
        worker_pid = int(worker_marker.read_text(encoding="utf-8"))
        assert log_directory.is_dir()

        runner.send_signal(signal.SIGTERM)
        stdout, stderr = runner.communicate(timeout=8)
        assert runner.returncode == 143, (stdout, stderr)
        assert not log_directory.exists()
        assert not _process_running(worker_pid), "test worker survived runner signal"
    finally:
        if runner.poll() is None:
            runner.send_signal(signal.SIGTERM)
            runner.wait(timeout=8)
        if worker_pid is not None:
            with suppress(ProcessLookupError):
                os.killpg(worker_pid, signal.SIGTERM)


def test_suite_job_scratch_is_inside_its_run_directory(tmp_path: Path) -> None:
    """Jobs start under ``env -i``; the runner hands them scratch it removes."""
    root = _suite_fixture(
        tmp_path,
        "import json, os\n"
        "from pathlib import Path\n"
        "scratch = os.environ.get('SCARECROW_TEST_SCRATCH', '')\n"
        "seen = {'scratch': scratch, 'is_dir': os.path.isdir(scratch),\n"
        "        'tmpdir': os.environ['TMPDIR']}\n"
        "(Path(os.environ['TMPDIR']) / 'seen.json').write_text(json.dumps(seen))\n",
    )
    result = _run_suite_fixture(root, None)
    assert result.returncode == 0, result.stderr
    seen = json.loads((root / "seen.json").read_text(encoding="utf-8"))
    scratch = Path(seen["scratch"])
    assert seen["tmpdir"] == str(root), "the runner must not redirect TMPDIR"
    assert seen["is_dir"], "scratch must exist before the job starts"
    assert scratch.name == "scratch"
    assert scratch.parent.parent == root
    assert re.fullmatch(r"scarecrow-test-[1-9][0-9]*", scratch.parent.name)
    assert not scratch.parent.exists(), "runner left its per-run directory"


@pytest.mark.parametrize("host_tests", [True, False])
def test_summary_gguf_env_reaches_jobs_only_for_host_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_tests: bool
) -> None:
    """``env -i`` must not hide a GGUF configured by environment from host tests."""
    monkeypatch.delenv("SCARECROW_HOST_TESTS", raising=False)
    root = _suite_fixture(
        tmp_path,
        "import json, os\n"
        "from pathlib import Path\n"
        "names = ('SCARECROW_HOST_TESTS', 'SCARECROW_LIVE_SUMMARY_GGUF',\n"
        "         'LOCAL_MODELS_DIR', 'SCARECROW_SUMMARIZER_GGUF_STD_FILENAME')\n"
        "seen = {name: os.environ.get(name) for name in names}\n"
        "(Path(os.environ['TMPDIR']) / 'seen.json').write_text(json.dumps(seen))\n",
    )
    forwarded = {
        "SCARECROW_LIVE_SUMMARY_GGUF": "/synthetic/live.gguf",
        "LOCAL_MODELS_DIR": "/synthetic/models",
        "SCARECROW_SUMMARIZER_GGUF_STD_FILENAME": "synthetic.gguf",
    }
    caller_env = {**forwarded, **({"SCARECROW_HOST_TESTS": "1"} if host_tests else {})}
    result = _run_suite_fixture(root, None, **caller_env)
    assert result.returncode == 0, result.stderr
    seen = json.loads((root / "seen.json").read_text(encoding="utf-8"))
    if host_tests:
        assert seen == {**forwarded, "SCARECROW_HOST_TESTS": "1"}
    else:
        assert set(seen.values()) == {None}


def test_killed_job_leaves_no_pipeline_scratch_outside_its_run_directory(
    tmp_path: Path,
) -> None:
    """Regression: a TERM-killed pipeline test leaked its directory into TMPDIR.

    The worker enters the real harness scratch context and is then killed by
    the runner's group TERM, so its own TemporaryDirectory cleanup never runs.
    """
    repository = Path(__file__).resolve().parents[1]
    root = _suite_fixture(
        tmp_path,
        "import os, sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(repository)!r})\n"
        "from tests.native_pipeline_harness import pipeline_session_root\n"
        # Hold the context: a collected TemporaryDirectory finalizes itself.
        "scope = pipeline_session_root()\n"
        "session = scope.__enter__()\n"
        "(Path(os.environ['TMPDIR']) / 'session_root').write_text(session)\n"
        "time.sleep(30)\n",
    )
    env = {
        **os.environ,
        "TMPDIR": str(root),
        "SCARECROW_TEST_JOBS": "1",
        # The fixture's symlinked interpreter cannot see the venv's packages.
        "SCARECROW_TEST_PYTHON": sys.executable,
    }
    env.pop("SCARECROW_TEST_FILE_TIMEOUT_SECONDS", None)
    env.pop("SCARECROW_TEST_FILES", None)
    runner = subprocess.Popen(
        ["bash", "scripts/run_test_suite.sh"],
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    log_directory = root / f"scarecrow-test-{runner.pid}"
    marker = root / "session_root"
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not marker.exists():
            if runner.poll() is not None:
                break
            time.sleep(0.05)
        if not marker.exists():
            exited = runner.poll() is not None
            output = runner.communicate(timeout=8) if exited else "still running"
            pytest.fail(f"harness worker did not start: {output}")
        session = Path(marker.read_text(encoding="utf-8"))
        assert session.parent == log_directory / "scratch"
        assert session.name.startswith("scarecrow-native-pipeline-")
        assert session.is_dir()

        runner.send_signal(signal.SIGTERM)
        stdout, stderr = runner.communicate(timeout=15)
        assert runner.returncode == 143, (stdout, stderr)
        assert not log_directory.exists()
        assert not list(root.rglob("scarecrow-native-pipeline-*"))
    finally:
        if runner.poll() is None:
            os.killpg(runner.pid, signal.SIGTERM)
            runner.wait(timeout=8)


def test_pipeline_session_root_uses_scratch_only_without_recordings_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.native_pipeline_harness import pipeline_session_root

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("SCARECROW_TEST_SCRATCH", str(scratch))
    recordings = tmp_path / "recordings"
    with pipeline_session_root(recordings) as session:
        assert session == str(recordings)
        assert not any(scratch.iterdir()), "caller-owned recordings need no scratch"
    with pipeline_session_root() as session:
        assert Path(session).parent == scratch
        assert Path(session).name.startswith("scarecrow-native-pipeline-")
    assert not any(scratch.iterdir())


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
    assert config.count("stages: [pre-push]") == 1
    assert "bash scripts/run_native_publication_gate.sh" in config
    # Tests run on pre-push, not pre-commit (lint-only on commit)
    assert "pre-push" in config


def _publication_fixture(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / ".venv/bin").mkdir(parents=True)
    (root / "scripts/run_native_publication_gate.sh").write_text(
        Path("scripts/run_native_publication_gate.sh").read_text(encoding="utf-8")
    )
    log = root / "calls.log"
    (root / "scripts/check_sensitive_content_pre_push.sh").write_text(
        '#!/usr/bin/env bash\ncat >"$CALL_LOG.stdin"\necho sensitive >>"$CALL_LOG"\n'
    )
    (root / "scripts/run_test_suite.sh").write_text(
        '#!/usr/bin/env bash\necho python >>"$CALL_LOG"\n'
    )
    (root / ".venv/bin/python").write_text(
        '#!/usr/bin/env bash\necho "native:${@: -1}" >>"$CALL_LOG"\n'
        '[[ "${FAIL_MODE:-}" != "${@: -1}" ]]\n'
    )
    (root / "ui-lock").write_text(
        '#!/usr/bin/env bash\necho lock >>"$CALL_LOG"\n'
        '[[ "$3" == -- ]] && shift 3\nexec "$@"\n'
    )
    for path in (
        root / "scripts/check_sensitive_content_pre_push.sh",
        root / "scripts/run_test_suite.sh",
        root / ".venv/bin/python",
        root / "ui-lock",
    ):
        path.chmod(0o755)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "fixture@example.test"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.name", "Fixture"], check=True
    )
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    return root, log


def _commit_fixture_path(root: Path, relative: str) -> tuple[str, str]:
    before = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("changed\n")
    subprocess.run(["git", "-C", str(root), "add", relative], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "change"], check=True)
    after = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    return before, after


def _run_publication_fixture(
    root: Path, log: Path, refs: str, **extra_env: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "scripts/run_native_publication_gate.sh"],
        cwd=root,
        input=refs,
        text=True,
        env={
            **os.environ,
            "CALL_LOG": str(log),
            "APPLE_UI_TEST_LOCK": str(root / "ui-lock"),
            **extra_env,
        },
        capture_output=True,
        check=False,
    )


def test_publication_hook_replays_refs_and_selects_mac_only(tmp_path: Path) -> None:
    root, log = _publication_fixture(tmp_path)
    before, after = _commit_fixture_path(root, "native/ScarecrowMac/View.swift")
    refs = f"refs/heads/main {after} refs/heads/main {before}\n"
    result = _run_publication_fixture(root, log, refs)
    assert result.returncode == 0
    assert (Path(str(log) + ".stdin")).read_text() == refs
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        "native:mac",
    ]


def test_publication_hook_first_push_propagates_injected_swift_gate_failure(
    tmp_path: Path,
) -> None:
    root, log = _publication_fixture(tmp_path)
    after = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    refs = f"refs/heads/main {after} refs/heads/main {'0' * 40}\n"
    result = _run_publication_fixture(root, log, refs, FAIL_MODE="ios")
    assert result.returncode != 0
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        "native:shared",
        "native:ios",
    ]


@pytest.mark.parametrize(
    ("changed_path", "native_calls"),
    [
        ("scarecrow/session.py", []),
        (
            "native/ScarecrowShared/Model.swift",
            ["native:shared", "native:ios", "native:mac"],
        ),
        ("native/ScarecrowiOS/View.swift", ["native:ios"]),
        ("native/ScarecrowMac/View.swift", ["native:mac"]),
        ("native/ScarecrowMac-Info.plist", ["native:mac"]),
        ("scripts/native_defaults_guard.py", ["native:mac"]),
        ("companion/Info.plist", ["native:companion"]),
        (
            "native/ScarecrowMVP.xcodeproj/project.pbxproj",
            ["native:shared", "native:ios", "native:mac"],
        ),
        (
            "native/UnexpectedBuildConfig.xcconfig",
            ["native:shared", "native:ios", "native:mac"],
        ),
        (
            ".pre-commit-config.yaml",
            ["native:shared", "native:ios", "native:mac", "native:companion"],
        ),
    ],
)
def test_publication_hook_path_map(
    tmp_path: Path, changed_path: str, native_calls: list[str]
) -> None:
    root, log = _publication_fixture(tmp_path)
    before, after = _commit_fixture_path(root, changed_path)
    refs = f"refs/heads/main {after} refs/heads/main {before}\n"
    result = _run_publication_fixture(root, log, refs)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        *native_calls,
    ]


def test_publication_hook_selects_deleted_paths_and_rejects_partial_refs(
    tmp_path: Path,
) -> None:
    root, log = _publication_fixture(tmp_path)
    _, with_mac = _commit_fixture_path(root, "native/ScarecrowMac/Deleted.swift")
    (root / "native/ScarecrowMac/Deleted.swift").unlink()
    subprocess.run(["git", "-C", str(root), "commit", "-qam", "delete"], check=True)
    after = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    refs = f"refs/heads/main {after} refs/heads/main {with_mac}\n"
    result = _run_publication_fixture(root, log, refs)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        "native:mac",
    ]

    log.unlink()
    partial = _run_publication_fixture(
        root, log, "", PRE_COMMIT_FROM_REF=with_mac, PRE_COMMIT_TO_REF=""
    )
    assert partial.returncode == 2
    assert "incomplete pre-commit ref environment" in partial.stderr
    assert log.read_text().splitlines() == ["sensitive"]


def test_publication_hook_uses_complete_pre_commit_ref_fallback(
    tmp_path: Path,
) -> None:
    root, log = _publication_fixture(tmp_path)
    before, after = _commit_fixture_path(root, "native/ScarecrowiOS/View.swift")
    result = _run_publication_fixture(
        root,
        log,
        "",
        PRE_COMMIT_FROM_REF=before,
        PRE_COMMIT_TO_REF=after,
    )
    assert result.returncode == 0, result.stderr
    assert Path(str(log) + ".stdin").read_bytes() == b""
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        "native:ios",
    ]


def test_publication_hook_branch_deletion_skips_native_build_lanes(
    tmp_path: Path,
) -> None:
    root, log = _publication_fixture(tmp_path)
    after = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    refs = f"refs/heads/main {'0' * 40} refs/heads/main {after}\n"
    result = _run_publication_fixture(root, log, refs)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
    ]


def test_conftest_registers_portaudio_cleanup() -> None:
    conftest = Path("tests/conftest.py").read_text(encoding="utf-8")
    assert "atexit" in conftest
    assert "_terminate" in conftest
    assert "sounddevice" in conftest


def test_suite_focused_files_selection_and_validation(tmp_path: Path) -> None:
    root = _suite_fixture(tmp_path, "print('done')\n")
    (root / "tests/test_synthetic_2.py").write_text("", encoding="utf-8")
    script = (root / "scripts/run_test_suite.sh").read_text(encoding="utf-8")
    script = script.replace(
        "TEST_FILES=(\n  tests/test_synthetic.py\n)",
        "TEST_FILES=(\n  tests/test_synthetic.py\n  tests/test_synthetic_2.py\n)",
    )
    (root / "scripts/run_test_suite.sh").write_text(script, encoding="utf-8")

    # Valid subset selection
    res = _run_suite_fixture(root, None, SCARECROW_TEST_FILES="tests/test_synthetic.py")
    assert res.returncode == 0, res.stderr
    assert "RUN: tests/test_synthetic.py" in res.stdout
    assert "tests/test_synthetic_2.py" not in res.stdout
    assert "1 passed (1 files)" in res.stdout

    # Reject unknown file
    res = _run_suite_fixture(root, None, SCARECROW_TEST_FILES="tests/test_unknown.py")
    assert res.returncode == 2
    assert "unregistered file" in res.stderr

    # Reject duplicate file
    res = _run_suite_fixture(
        root,
        None,
        SCARECROW_TEST_FILES="tests/test_synthetic.py,tests/test_synthetic.py",
    )
    assert res.returncode == 2
    assert "duplicate file" in res.stderr

    # Reject empty list
    res = _run_suite_fixture(root, None, SCARECROW_TEST_FILES="")
    assert res.returncode == 2
    assert "expected non-empty list" in res.stderr


def test_suite_custom_python_executable(tmp_path: Path) -> None:
    root = _suite_fixture(tmp_path, "print('done')\n")
    custom_python = root / "custom_python"
    custom_python.symlink_to(sys.executable)

    # Valid custom python
    res = _run_suite_fixture(
        root, None, SCARECROW_TEST_PYTHON=str(custom_python.resolve())
    )
    assert res.returncode == 0, res.stderr

    # Reject non-absolute path
    res = _run_suite_fixture(root, None, SCARECROW_TEST_PYTHON="python3")
    assert res.returncode == 2
    assert "expected an absolute executable path" in res.stderr

    # Reject non-executable path
    res = _run_suite_fixture(
        root, None, SCARECROW_TEST_PYTHON="/nonexistent/bin/python"
    )
    assert res.returncode == 2
    assert "expected an absolute executable path" in res.stderr
