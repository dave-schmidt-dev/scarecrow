"""The installer never stops a recording, and ties the app to its runtime.

Headless: every run uses temporary Applications, recordings and shim paths and
stubbed ``ps``/``osascript``/``kill``, so nothing real is quit or signalled.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from tests._mac_installer_support import (
    INSTALLER,
    LIBRARY,
    ROOT,
    _cleanup_production_bundles,
    _installer_env,
    _plant_bundle,
)

HELPER = ROOT / "scripts/active_recordings.py"


@pytest.fixture(autouse=True)
def _remove_planted_production_bundles(tmp_path: Path):
    yield
    _cleanup_production_bundles(tmp_path)


def _marker(session: Path, pid: int, **extra: object) -> None:
    session.mkdir(parents=True)
    data = {"pid": pid, "owner": "local-capture", **extra}
    (session / ".active").write_text(json.dumps(data), encoding="utf-8")


def _live_marker(session: Path, **extra: object) -> None:
    """A marker owned by this test process, which is alive by construction."""
    _marker(session, os.getpid(), create_time=psutil.Process().create_time(), **extra)


def _dead_pid() -> int:
    process = subprocess.Popen(["/usr/bin/true"])
    process.wait()
    return process.pid


def _running_app(tmp_path: Path, env: dict[str, str], osascript: str = "") -> Path:
    """Fake one running copy that never exits, and log quit/kill requests."""
    running = tmp_path / "running/ScarecrowMac.app"
    _plant_bundle(running, marker="running")
    signal_log = tmp_path / "signal-log"
    bin_dir = tmp_path / "bin"
    shims = {
        "ps": "printf '4242 %s\\n' \"$FAKE_RUNNING_EXECUTABLE\"\n",
        "osascript": "printf 'quit\\n' >> \"$FAKE_SIGNAL_LOG\"\n" + osascript,
        "sleep": "exit 0\n",
        "kill": 'printf \'%s %s\\n\' "$1" "$2" >> "$FAKE_SIGNAL_LOG"\n',
    }
    for name, body in shims.items():
        (bin_dir / name).write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    env.update(
        {
            "FAKE_RUNNING_EXECUTABLE": str(running / "Contents/MacOS/ScarecrowMac"),
            "FAKE_SIGNAL_LOG": str(signal_log),
            "SCARECROW_KILL_COMMAND": str(bin_dir / "kill"),
        }
    )
    return signal_log


def _setup(tmp_path: Path, **candidate: str) -> tuple[Path, Path, dict[str, str]]:
    applications = tmp_path / "Applications"
    applications.mkdir()
    target = applications / "ScarecrowMac.app"
    source = tmp_path / "candidate/ScarecrowMac.app"
    _plant_bundle(target, marker="old-target")
    _plant_bundle(source, marker="candidate", **candidate)
    ls_state = tmp_path / "registrations"
    ls_state.write_text(f"{target}\n", encoding="utf-8")
    return source, target, _installer_env(tmp_path, applications, ls_state)


def _install(
    candidate: Path, env: dict[str, str], *flags: str
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate), "--replace", *flags],
        env={**os.environ, **env},
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )


def _installed_marker(target: Path) -> str:
    return (target / "Contents/MacOS/build-marker").read_text(encoding="utf-8")


def test_live_recording_refuses_before_quitting_anything(tmp_path: Path) -> None:
    candidate, target, env = _setup(tmp_path)
    signal_log = _running_app(tmp_path, env)
    session = tmp_path / "recordings/2026-10-19_0900"
    _live_marker(session)

    result = _install(candidate, env)

    assert result.returncode == 1
    assert "install.error a recording is active" in result.stderr
    assert f"install.error active={session} state=recording" in result.stderr
    assert not signal_log.exists()
    assert _installed_marker(target) == "old-target"


def test_unknown_recording_state_refuses_without_stopping(tmp_path: Path) -> None:
    candidate, target, env = _setup(tmp_path)
    signal_log = _running_app(tmp_path, env)
    # The version check still runs; only the recording scan cannot answer.
    python = tmp_path / "python"
    python.write_text(
        "#!/bin/bash\n"
        '[[ "$1" != *active_recordings.py ]] || exit 1\n'
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    env["SCARECROW_INSTALL_PYTHON"] = str(python)

    result = _install(candidate, env)

    assert result.returncode == 1
    assert "cannot confirm that no recording is active" in result.stderr
    assert not signal_log.exists()
    assert _installed_marker(target) == "old-target"


def test_stale_marker_and_pending_decision_do_not_block(tmp_path: Path) -> None:
    candidate, target, env = _setup(tmp_path)
    _marker(tmp_path / "recordings/crashed", _dead_pid())
    _live_marker(tmp_path / "recordings/imported", phase="awaiting-decision")

    result = _install(candidate, env)

    assert result.returncode == 0, result.stderr
    assert _installed_marker(target) == "candidate"


def test_recording_started_after_quit_request_is_never_signalled(
    tmp_path: Path,
) -> None:
    """A recording that starts during the quit wait stops the escalation."""
    candidate, target, env = _setup(tmp_path)
    session = tmp_path / "recordings/late"
    create_time = psutil.Process().create_time()
    marker = json.dumps({"pid": os.getpid(), "create_time": create_time})
    write = f"printf '%s' '{marker}' > '{session}/.active'\n"
    signal_log = _running_app(
        tmp_path,
        env,
        osascript=f"mkdir -p '{session}'\n{write}",
    )

    result = _install(candidate, env, "--force-stop")

    assert result.returncode == 1
    assert "install.guard recordings stage=before-term" in result.stderr
    assert "install.error a recording is active" in result.stderr
    assert signal_log.read_text(encoding="utf-8").splitlines() == ["quit"]
    assert _installed_marker(target) == "old-target"


def test_app_that_declines_to_quit_is_not_signalled(tmp_path: Path) -> None:
    """A confirmation sheet may guard a state with no marker yet: refuse."""
    candidate, target, env = _setup(tmp_path)
    signal_log = _running_app(tmp_path, env)

    result = _install(candidate, env)

    assert result.returncode == 1
    assert "the app did not quit" in result.stderr
    assert signal_log.read_text(encoding="utf-8").splitlines() == ["quit"]
    assert _installed_marker(target) == "old-target"


def test_candidate_built_for_another_runtime_is_refused(tmp_path: Path) -> None:
    candidate, target, env = _setup(tmp_path, runtime="0.0.1")

    result = _install(candidate, env)

    assert result.returncode == 1
    assert "candidate was built for runtime '0.0.1'" in result.stderr
    assert _installed_marker(target) == "old-target"


def test_candidate_with_a_missing_launcher_is_refused(tmp_path: Path) -> None:
    candidate, target, env = _setup(tmp_path, launcher=str(tmp_path / "gone.sh"))

    result = _install(candidate, env)

    assert result.returncode == 1
    assert "bridge launcher is not executable" in result.stderr
    assert _installed_marker(target) == "old-target"


def test_installer_points_the_shim_at_this_checkout(tmp_path: Path) -> None:
    shim = tmp_path / "Application Support/Scarecrow/Launcher/native-bridge-launch"
    candidate, target, env = _setup(tmp_path, launcher=str(shim))

    result = _install(candidate, env)

    assert result.returncode == 0, result.stderr
    assert f"install.launcher shim={shim} checkout={ROOT}" in result.stderr
    assert _installed_marker(target) == "candidate"
    assert shim.stat().st_mode & 0o777 == 0o700
    assert shim.parent.stat().st_mode & 0o777 == 0o700
    socket = tmp_path / "runtime/native-bridge.sock"
    check = subprocess.run(
        [str(shim), "--check"],
        env={**os.environ, "SCARECROW_BRIDGE_SOCKET": str(socket)},
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert check.returncode == 0, check.stderr
    assert "launcher=ok" in check.stdout


def test_shim_write_failure_leaves_the_installed_app(tmp_path: Path) -> None:
    blocker = tmp_path / "Application Support"
    blocker.write_text("not a directory", encoding="utf-8")
    shim = blocker / "Scarecrow/Launcher/native-bridge-launch"
    candidate, target, env = _setup(tmp_path, launcher=str(shim))

    result = _install(candidate, env)

    assert result.returncode == 1
    assert "could not write the bridge launcher shim" in result.stderr
    assert _installed_marker(target) == "old-target"


def test_shim_preserves_arguments_and_stdin_through_awkward_paths(
    tmp_path: Path,
) -> None:
    """The owner token arrives on stdin, so exec must hand it straight through."""
    launcher = tmp_path / "moved checkout/it's/launch.sh"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(
        '#!/bin/bash\nprintf \'%s|\' "$@"\nprintf \'pid=%s stdin=%s\' "$$" "$(cat)"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    shim = tmp_path / "Application Support/shim"
    script = f'source "{LIBRARY}"\nscarecrow_write_bridge_shim "$1" "$2"\n'

    written = subprocess.run(
        ["/bin/bash", "-c", script, "_", str(shim), str(launcher)],
        capture_output=True,
        text=True,
        check=False,
    )
    run = subprocess.Popen(
        [str(shim), "--socket", "a b"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    output, _ = run.communicate("token-123\n", timeout=30)

    assert written.returncode == 0, written.stderr
    assert output == f"--socket|a b|pid={run.pid} stdin=token-123"


def test_active_recordings_exit_codes(tmp_path: Path) -> None:
    root = tmp_path / "recordings"
    env = {**os.environ, "SCARECROW_INSTALL_RECORDINGS_ROOTS": str(root)}

    def scan() -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(HELPER)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    assert scan().returncode == 0  # a missing root records nothing
    _live_marker(root / "a", phase="compress")
    active = scan()
    assert active.returncode == 3
    assert active.stdout == f"{root / 'a'}\tcompress\n"
    root.chmod(0)
    try:
        assert scan().returncode == 1  # unreadable root: cannot prove idle
    finally:
        root.chmod(0o755)


@pytest.mark.parametrize(
    "requirement",
    [
        'designated => cdhash H"0123456789abcdef0123456789abcdef01234567"',
        "",
    ],
)
def test_candidate_without_an_identity_requirement_is_refused(
    tmp_path: Path, requirement: str
) -> None:
    """An ad-hoc build would lose its Documents and microphone grants on rebuild."""
    candidate, target, env = _setup(tmp_path)
    env["FAKE_CODESIGN_REQUIREMENT"] = requirement or " "

    result = _install(candidate, env)

    assert result.returncode == 1
    assert "candidate is not identity-signed" in result.stderr
    assert _installed_marker(target) == "old-target"
