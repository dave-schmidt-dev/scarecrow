"""Native gates unregister their temporary apps before deleting them.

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
from scripts import native_mvp_gate as mvp
from tests._native_mac_ui_permissions import seed_products

STAGED_APPS = (
    "Debug/ScarecrowMacUIFixture.app",
    "Debug/ScarecrowMacUITests-Runner.app",
)


def _fake_lsregister(
    path: Path, log: Path, *, status: int = 0, delay: float = 0, stderr: str = ""
):
    """Record ``<args> exists|missing`` per call, then exit with ``status``.

    A ``delay`` execs sleep so a timeout kill leaves no child holding the pipes.
    """
    path.write_text(
        "#!/bin/bash\n"
        'state=missing; [[ -e "$2" ]] && state=exists\n'
        f'printf "%s %s %s\\n" "$1" "$2" "$state" >> {shlex.quote(str(log))}\n'
        + (f"printf %s {shlex.quote(stderr)} >&2\n" if stderr else "")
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


def _build_output(command) -> Path:
    """Return the temporary product directory a gate command builds into."""
    for value in command:
        if value.startswith("CONFIGURATION_BUILD_DIR="):
            return Path(value.removeprefix("CONFIGURATION_BUILD_DIR="))
    return Path(command[command.index("--output-root") + 1])


@pytest.mark.parametrize(
    "outcome",
    [None, SystemExit("synthetic xcodebuild failure"), KeyboardInterrupt()],
    ids=["success", "failure", "interrupt"],
)
@pytest.mark.parametrize("lane", ["mac", "companion"])
def test_mvp_gate_unregisters_each_temp_app_before_deletion(
    tmp_path, monkeypatch, lane, outcome
) -> None:
    """The leak was ``scarecrow-native-xcresult-*/Debug/ScarecrowMac.app``."""
    log = tmp_path / "lsregister.log"
    monkeypatch.setenv(
        "SCARECROW_LSREGISTER", str(_fake_lsregister(tmp_path / "lsregister", log))
    )
    installed = tmp_path / "Applications/ScarecrowMac.app"
    installed.mkdir(parents=True)
    built: list[Path] = []

    def run(command, *, timeout):
        output = _build_output(command)
        name = "ScarecrowMac.app" if lane == "mac" else "Scarecrow Companion.app"
        output.mkdir(parents=True, exist_ok=True)
        (output / name).mkdir()
        (output / "Linked.app").symlink_to(installed)
        built.append(output / name)
        if outcome is not None:
            raise outcome

    monkeypatch.setattr(mvp, "run", run)
    monkeypatch.setattr(mvp, "require_tools", lambda *_names: None)
    lines: list[str] = []
    monkeypatch.setattr(mvp, "progress", lines.append)

    def gate():
        if lane == "mac":
            mvp.run_tests(
                "ScarecrowMacTests",
                "platform=macOS",
                derived_data="dd",
                xcode_timeout=1,
            )
        else:
            mvp.run_companion_gate(timeout=1)

    if outcome is None:
        gate()
    else:
        with pytest.raises(type(outcome)):
            gate()
    assert len(built) == 1
    assert _calls(log) == [f"-u {built[0]} exists"], "symlinked app was unregistered"
    assert not built[0].exists(), "temporary product outlived the gate"
    assert installed.is_dir()
    assert [line for line in lines if "LaunchServices" in line] == [
        f"unregistering temporary {built[0].name} from LaunchServices"
    ]


def test_unregister_apps_in_attempts_every_app_then_raises_first_interrupt(
    tmp_path, monkeypatch
) -> None:
    bundles = [tmp_path / name for name in ("A.app", "B.app", "C.app")]
    for bundle in bundles:
        bundle.mkdir()
    (tmp_path / "notes.txt").write_text("not a bundle", encoding="utf-8")
    attempted: list[Path] = []
    first = KeyboardInterrupt()

    def unregister(path):
        attempted.append(path)
        if len(attempted) == 1:
            raise first
        if len(attempted) == 2:
            raise SystemExit(143)
        return True

    monkeypatch.setattr(launchservices, "unregister", unregister)
    with pytest.raises(KeyboardInterrupt) as caught:
        launchservices.unregister_apps_in(tmp_path, lambda _message: None)
    assert caught.value is first
    assert attempted == bundles
    launchservices.unregister_apps_in(tmp_path / "absent", lambda _message: None)


@pytest.mark.parametrize(
    ("stderr", "expected", "warns"),
    [
        # Real macOS 27 output for a bundle LaunchServices never registered.
        ("failed to scan {bundle}: -10814\n from spotlight\n", True, False),
        ("lsregister: some other failure\n", False, True),
    ],
    ids=["never-registered", "other-failure"],
)
def test_never_registered_bundle_is_not_a_failed_unregister(
    tmp_path, monkeypatch, caplog, stderr, expected, warns
) -> None:
    """The swiftc-built companion is never registered, so -u exits 1 (-10814)."""
    log = tmp_path / "lsregister.log"
    bundle = tmp_path / "Scarecrow Companion.app"
    bundle.mkdir()
    tool = _fake_lsregister(
        tmp_path / "lsregister", log, status=1, stderr=stderr.format(bundle=bundle)
    )
    monkeypatch.setenv("SCARECROW_LSREGISTER", str(tool))
    with caplog.at_level(logging.DEBUG, logger=launchservices.log.name):
        assert launchservices.unregister(bundle) is expected
    assert _calls(log) == [f"-u {bundle} exists"]
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert bool(warnings) is warns
