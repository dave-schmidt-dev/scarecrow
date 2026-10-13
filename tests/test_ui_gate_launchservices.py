"""The milestone UI gate unregisters its staged apps before deleting them.

A fake ``SCARECROW_LSREGISTER`` records each call and whether the bundle still
existed, so these tests never touch the host's LaunchServices database.
"""

from __future__ import annotations

import logging
import plistlib
import shlex
from pathlib import Path

import pytest

from scripts import launchservices
from scripts import native_mac_ui_gate as ui
from tests._native_mac_ui_permissions import seed_products

STAGED_APPS = (
    "Debug/ScarecrowMacUIFixture.app",
    "Debug/ScarecrowMacUITests-Runner.app",
)


def _fake_lsregister(path: Path, log: Path, *, status: int = 0, delay: float = 0):
    """Record ``<args> exists|missing`` per call, then exit with ``status``.

    A ``delay`` execs sleep so a timeout kill leaves no child holding the pipes.
    """
    path.write_text(
        "#!/bin/bash\n"
        'state=missing; [[ -e "$2" ]] && state=exists\n'
        f'printf "%s %s %s\\n" "$1" "$2" "$state" >> {shlex.quote(str(log))}\n'
        + (f"exec sleep {delay}\n" if delay else "")
        + f"exit {status}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _calls(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _staged_run(tmp_path, monkeypatch, outcome: BaseException | None):
    """Drive the real gate with synthetic products; return staging and progress."""
    seed_products(tmp_path, ui)
    monkeypatch.setattr(ui, "runner_temp_root", lambda _: tmp_path / "runner-tmp")
    monkeypatch.setattr(ui, "collect_run_evidence", lambda *_a, **_k: [])
    staged: list[Path] = []
    progress: list[str] = []

    def run(command, *, timeout):
        if "test-without-building" not in command:
            return
        descriptor = Path(command[command.index("-xctestrun") + 1])
        target = plistlib.loads(descriptor.read_bytes())[ui.SCHEME]
        staged.append(Path(target["EnvironmentVariables"]["SCARECROW_UI_DERIVED_DATA"]))
        if outcome is not None:
            raise outcome

    def gate():
        ui.run_mac_ui_tests(
            tmp_path, run=run, progress=progress.append, xcode_timeout=1
        )

    if outcome is None:
        gate()
    else:
        with pytest.raises(type(outcome)):
            gate()
    assert len(staged) == 1, "the synthetic run never reached the staged launch"
    return staged[0], progress


@pytest.mark.parametrize(
    "outcome",
    [None, SystemExit("synthetic UI failure"), KeyboardInterrupt()],
    ids=["success", "failure", "interrupt"],
)
def test_each_staged_app_is_unregistered_once_before_deletion(
    tmp_path, monkeypatch, outcome
) -> None:
    log = tmp_path / "lsregister.log"
    tool = _fake_lsregister(tmp_path / "lsregister", log)
    monkeypatch.setenv("SCARECROW_LSREGISTER", str(tool))
    staging, progress = _staged_run(tmp_path, monkeypatch, outcome)
    apps = [staging / "Build/Products" / name for name in STAGED_APPS]
    assert sorted(_calls(log)) == sorted(f"-u {app} exists" for app in apps)
    assert not staging.exists(), "staged products outlived the gate"
    unregister_lines = [line for line in progress if "LaunchServices" in line]
    assert len(unregister_lines) == len(apps)
    for app in apps:
        assert sum(app.name in line for line in unregister_lines) == 1


@pytest.mark.parametrize(
    "raised",
    [
        [KeyboardInterrupt()],
        [SystemExit(143)],
        [SystemExit(130), KeyboardInterrupt()],
    ],
    ids=["interrupt", "terminate", "both raise"],
)
def test_interrupt_during_unregister_still_attempts_every_staged_app(
    tmp_path, monkeypatch, raised
) -> None:
    bundles = [tmp_path / "Build/Products" / name for name in STAGED_APPS]
    for bundle in bundles:
        bundle.mkdir(parents=True)
    attempted: list[Path] = []

    def unregister(path):
        attempted.append(path)
        if len(attempted) <= len(raised):
            raise raised[len(attempted) - 1]
        return True

    monkeypatch.setattr(ui.launchservices, "unregister", unregister)

    with (
        pytest.raises(type(raised[0])) as caught,
        ui.unregistered_on_exit(tmp_path, lambda _message: None),
    ):
        pass

    assert caught.value is raised[0], "the first interruption propagates"
    assert attempted == bundles, "an interruption stopped the remaining unregistrations"


@pytest.mark.parametrize("broken", ["missing", "failing"])
def test_broken_lsregister_warns_and_cleanup_continues(
    tmp_path, monkeypatch, caplog, broken
) -> None:
    log = tmp_path / "lsregister.log"
    tool = tmp_path / "absent-lsregister"
    if broken == "failing":
        _fake_lsregister(tool, log, status=1)
    monkeypatch.setenv("SCARECROW_LSREGISTER", str(tool))
    with caplog.at_level(logging.WARNING, logger=launchservices.log.name):
        staging, _ = _staged_run(tmp_path, monkeypatch, None)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == len(STAGED_APPS)
    assert all("lsregister" in r.getMessage() for r in warnings)
    assert not staging.exists(), "a broken lsregister stopped staging cleanup"
    assert len(_calls(log)) == (len(STAGED_APPS) if broken == "failing" else 0)


def test_unregister_reports_outcome_and_never_raises(
    tmp_path, monkeypatch, caplog
) -> None:
    log = tmp_path / "lsregister.log"
    bundle = tmp_path / "Owned.app"
    bundle.mkdir()
    monkeypatch.setenv(
        "SCARECROW_LSREGISTER", str(_fake_lsregister(tmp_path / "ok", log))
    )
    assert launchservices.unregister(bundle) is True
    assert _calls(log) == [f"-u {bundle} exists"]

    monkeypatch.setattr(launchservices, "UNREGISTER_TIMEOUT_SECONDS", 0.2)
    slow = _fake_lsregister(tmp_path / "slow", log, delay=5)
    monkeypatch.setenv("SCARECROW_LSREGISTER", str(slow))
    with caplog.at_level(logging.WARNING, logger=launchservices.log.name):
        assert launchservices.unregister(bundle) is False
    assert "did not complete" in caplog.text

    monkeypatch.setenv("SCARECROW_LSREGISTER", str(tmp_path))
    assert launchservices.unregister(bundle) is False

    monkeypatch.delenv("SCARECROW_LSREGISTER")
    assert launchservices.lsregister_path() == launchservices.LSREGISTER


def test_suite_jobs_cannot_reach_host_launchservices(monkeypatch) -> None:
    """The runner points lsregister at an absent path for every test job."""
    configured = Path(launchservices.lsregister_path())
    assert configured.name == "lsregister-unavailable-in-tests"
    assert not configured.exists()

    def no_spawn(*_args, **_kwargs):
        raise AssertionError("unregister spawned a process without a fake tool")

    monkeypatch.setattr(launchservices.subprocess, "run", no_spawn)
    assert launchservices.unregister("/Applications/Unrelated.app") is False
