"""Hermetic coverage for native-gate simulator ownership and cleanup."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts" / "native_mvp_gate.py"
RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"


def _device(
    udid: str, name: str, state: str, data_path: Path | None = None
) -> dict[str, object]:
    row: dict[str, object] = {
        "udid": udid,
        "name": name,
        "state": state,
        "isAvailable": True,
        "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-16",
    }
    if data_path is not None:
        row["dataPath"] = str(data_path)
    return row


def _write_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temporary, path)


def _make_fake_tools(
    tmp_path: Path,
    *,
    xcode_status: int = 0,
    block: bool = False,
    boot_mode: str = "normal",
    stale_after: str | None = "0",
    command_timeout: str | None = None,
):
    tools = tmp_path / "bin"
    tools.mkdir()
    xctest_root = tmp_path / "XCTestDevices"
    xctest_root.mkdir()
    state_path = tmp_path / "simulators.json"
    log_path = tmp_path / "commands.jsonl"
    boot_started = tmp_path / "boot-started"

    stale_path = xctest_root / "registered-old" / "data"
    peer_path = xctest_root / "peer-old" / "data"
    unrelated_path = tmp_path / "outside-set" / "data"
    old_gate_path = tmp_path / "default-set" / "old-gate" / "data"
    live_gate_path = tmp_path / "default-set" / "live-gate" / "data"
    for path in (stale_path, peer_path, unrelated_path, old_gate_path, live_gate_path):
        path.mkdir(parents=True)

    state = {
        "default": {
            "devices": {
                RUNTIME: [
                    _device("selected", "iPhone 18 Pro", "Shutdown"),
                    _device("other-booted", "iPhone 15", "Booted"),
                    _device(
                        "old-scarecrow",
                        "scarecrow-gate-99999999-old",
                        "Shutdown",
                        old_gate_path,
                    ),
                    _device(
                        "active-scarecrow",
                        "scarecrow-gate-99999999-active",
                        "Booted",
                        old_gate_path,
                    ),
                    _device(
                        "live-scarecrow",
                        f"scarecrow-gate-{os.getpid()}-live",
                        "Shutdown",
                        live_gate_path,
                    ),
                ]
            }
        },
        "xctest": {
            "devices": {
                RUNTIME: [
                    _device(
                        "registered-old",
                        "Clone 9 of iPhone 16",
                        "Booted",
                        stale_path,
                    ),
                    _device("peer-old", "Clone 2 of iPhone 17", "Shutdown", peer_path),
                    _device(
                        "outside-set",
                        "Clone 4 of iPhone 16",
                        "Shutdown",
                        unrelated_path,
                    ),
                ]
            }
        },
        "actions": [],
    }
    _write_json(state_path, state)

    fake_xcrun = tools / "xcrun"
    fake_xcrun.write_text(
        "#!"
        + sys.executable
        + "\n"
        + r"""import json, os, sys
from pathlib import Path

state_path = Path(os.environ["FAKE_SIM_STATE"])
log_path = Path(os.environ["FAKE_SIM_LOG"])
state = json.loads(state_path.read_text())
args = sys.argv[1:]
if not args or args.pop(0) != "simctl":
    raise SystemExit(2)
device_set = None
if args[:1] == ["--set"]:
    device_set = args[1]
    del args[:2]
inventory_key = "xctest" if device_set else "default"

def save():
    temporary = state_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state))
    os.replace(temporary, state_path)

def log(action, udid=""):
    with log_path.open("a") as stream:
        stream.write(json.dumps([action, inventory_key, udid]) + "\n")

if args[:2] == ["list", "devices"]:
    print(json.dumps(state[inventory_key]))
    raise SystemExit(0)
if args[:1] in (["boot"], ["shutdown"], ["delete"]):
    action, udid = args[:2]
    rows = state[inventory_key]["devices"]
    found = False
    for devices in rows.values():
        for device in devices:
            if device["udid"] == udid:
                found = True
                if action == "boot":
                    boot_mode = os.environ.get("FAKE_BOOT_MODE", "normal")
                    device["state"] = "Booting" if boot_mode != "normal" else "Booted"
                elif action == "shutdown":
                    device["state"] = "Shutdown"
    log(action, udid)
    if action == "delete" and found:
        for runtime, devices in list(rows.items()):
            rows[runtime] = [device for device in devices if device["udid"] != udid]
    save()
    if action == "boot":
        boot_mode = os.environ.get("FAKE_BOOT_MODE", "normal")
        if boot_mode == "fail":
            raise SystemExit(1)
        if boot_mode in ("hang", "signal_hang"):
            Path(os.environ["FAKE_BOOT_STARTED"]).touch()
            import time
            while True:
                time.sleep(1)
    raise SystemExit(0 if found else 1)
raise SystemExit(2)
""",
        encoding="utf-8",
    )
    fake_xcrun.chmod(0o755)

    fake_xcodebuild = tools / "xcodebuild"
    fake_xcodebuild.write_text(
        "#!"
        + sys.executable
        + "\n"
        + r"""import json, os, sys, time
from pathlib import Path

if "test" not in sys.argv:
    raise SystemExit(0)
state_path = Path(os.environ["FAKE_SIM_STATE"])
xctest_root = Path(os.environ["GATE_XCTEST_DEVICE_SET"])
state = json.loads(state_path.read_text())
clone_id = "new-clone"
clone_data = xctest_root / clone_id / "data"
clone_data.mkdir(parents=True, exist_ok=True)
state["xctest"]["devices"][next(iter(state["xctest"]["devices"]))].append({
    "udid": clone_id,
    "name": "Clone 1 of iPhone 16",
    "state": "Booted",
    "isAvailable": True,
    "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-16",
    "dataPath": str(clone_data),
})
state["xctest"]["devices"][next(iter(state["xctest"]["devices"]))].append({
    "udid": "outside-new",
    "name": "Clone 2 of iPhone 16",
    "state": "Shutdown",
    "isAvailable": True,
    "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-16",
    "dataPath": os.environ["FAKE_OUTSIDE_PATH"],
})
temporary = state_path.with_suffix(".tmp")
temporary.write_text(json.dumps(state))
os.replace(temporary, state_path)
Path(os.environ["FAKE_XCODE_STARTED"]).touch()
if os.environ.get("FAKE_XCODE_BLOCK") == "1":
    while True:
        time.sleep(1)
raise SystemExit(int(os.environ.get("FAKE_XCODE_STATUS", "0")))
""",
        encoding="utf-8",
    )
    fake_xcodebuild.chmod(0o755)

    lock = tools / "apple-ui-test-lock"
    lock.write_text(
        "#!/bin/sh\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--" ]; then shift; exec "$@"; fi\n'
        "  shift\n"
        "done\n"
        "exit 99\n",
        encoding="utf-8",
    )
    lock.chmod(0o755)
    registry = tmp_path / "owned-clones.json"
    registry.write_text(json.dumps({"udids": ["registered-old"]}), encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{tools}:{env['PATH']}",
            "APPLE_UI_TEST_LOCK": str(lock),
            "GATE_XCTEST_DEVICE_SET": str(xctest_root),
            "SCARECROW_GATE_CLONE_REGISTRY": str(registry),
            "FAKE_SIM_STATE": str(state_path),
            "FAKE_SIM_LOG": str(log_path),
            "FAKE_BOOT_MODE": boot_mode,
            "FAKE_BOOT_STARTED": str(boot_started),
            "FAKE_XCODE_STATUS": str(xcode_status),
            "FAKE_XCODE_BLOCK": "1" if block else "0",
            "FAKE_XCODE_STARTED": str(tmp_path / "xcode-started"),
            "FAKE_OUTSIDE_PATH": str(unrelated_path),
        }
    )
    if command_timeout is not None:
        env["SCARECROW_SIMULATOR_COMMAND_TIMEOUT_SECONDS"] = command_timeout
    if stale_after is None:
        env.pop("SCARECROW_SIMULATOR_STALE_SECONDS", None)
    else:
        env["SCARECROW_SIMULATOR_STALE_SECONDS"] = stale_after
    return env, state_path, log_path, registry


def _run_gate(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GATE), "ios"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def _assert_cleanup(state_path: Path, log_path: Path, registry: Path) -> None:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    defaults = {
        device["udid"]: device
        for devices in state["default"]["devices"].values()
        for device in devices
    }
    clones = {
        device["udid"]: device
        for devices in state["xctest"]["devices"].values()
        for device in devices
    }
    actions = [json.loads(line) for line in log_path.read_text().splitlines()]

    assert defaults["selected"]["state"] == "Shutdown"
    assert defaults["other-booted"]["state"] == "Booted"
    assert "old-scarecrow" not in defaults
    assert defaults["active-scarecrow"]["state"] == "Booted"
    assert defaults["live-scarecrow"]["state"] == "Shutdown"
    assert "registered-old" not in clones
    assert "new-clone" not in clones
    assert "outside-new" in clones
    assert clones["peer-old"]["state"] == "Shutdown"
    assert clones["outside-set"]["state"] == "Shutdown"
    assert ["delete", "default", "selected"] not in actions
    assert ["shutdown", "xctest", "registered-old"] in actions
    assert ["delete", "xctest", "registered-old"] in actions
    assert ["delete", "xctest", "peer-old"] not in actions
    assert ["delete", "xctest", "outside-set"] not in actions
    assert ["delete", "xctest", "outside-new"] not in actions
    assert not registry.exists()


def test_native_gate_cleans_only_its_simulators_when_xcodebuild_passes(
    tmp_path: Path,
) -> None:
    env, state_path, log_path, registry = _make_fake_tools(tmp_path)
    result = _run_gate(env)

    assert result.returncode == 0, result.stderr
    _assert_cleanup(state_path, log_path, registry)
    actions = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert ["shutdown", "default", "selected"] in actions
    assert ["shutdown", "xctest", "new-clone"] in actions
    assert ["delete", "xctest", "new-clone"] in actions


def test_native_gate_cleans_only_its_simulators_when_xcodebuild_fails(
    tmp_path: Path,
) -> None:
    env, state_path, log_path, registry = _make_fake_tools(tmp_path, xcode_status=9)
    result = _run_gate(env)

    assert result.returncode != 0
    assert "COMMAND_FAILED exit=9" in result.stderr
    _assert_cleanup(state_path, log_path, registry)


def test_failed_or_timed_out_booting_simulator_is_still_shut_down(
    tmp_path: Path,
) -> None:
    for mode, expected_error in (("fail", "COMMAND_FAILED"), ("hang", "TIMEOUT")):
        case = tmp_path / mode
        case.mkdir()
        env, state_path, log_path, _registry = _make_fake_tools(
            case,
            boot_mode=mode,
            # Each simctl invocation launches a fresh Python fake; leave
            # inventory calls enough startup headroom before testing a hang.
            command_timeout="3.0",
        )
        result = _run_gate(env)

        assert result.returncode != 0
        assert expected_error in result.stderr
        state = json.loads(state_path.read_text(encoding="utf-8"))
        devices = {
            device["udid"]: device
            for rows in state["default"]["devices"].values()
            for device in rows
        }
        actions = [json.loads(line) for line in log_path.read_text().splitlines()]
        assert devices["selected"]["state"] == "Shutdown"
        assert devices["other-booted"]["state"] == "Booted"
        assert ["shutdown", "default", "selected"] in actions
        assert not Path(env["FAKE_XCODE_STARTED"]).exists()


def test_signal_during_booting_shuts_down_selected_device(tmp_path: Path) -> None:
    env, state_path, log_path, _registry = _make_fake_tools(
        tmp_path, boot_mode="signal_hang"
    )
    process = subprocess.Popen(
        [sys.executable, str(GATE), "ios"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    boot_started = Path(env["FAKE_BOOT_STARTED"])
    deadline = time.monotonic() + 10
    while (
        not boot_started.exists()
        and process.poll() is None
        and time.monotonic() < deadline
    ):
        time.sleep(0.05)
    assert boot_started.exists(), "fake simctl boot did not reach Booting"
    process.send_signal(signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=10)

    assert process.returncode == 128 + signal.SIGTERM, (stdout, stderr)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    devices = {
        device["udid"]: device
        for rows in state["default"]["devices"].values()
        for device in rows
    }
    actions = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert devices["selected"]["state"] == "Shutdown"
    assert devices["other-booted"]["state"] == "Booted"
    assert ["shutdown", "default", "selected"] in actions


def test_native_gate_cleans_simulators_when_terminated(tmp_path: Path) -> None:
    env, state_path, log_path, registry = _make_fake_tools(tmp_path, block=True)
    process = subprocess.Popen(
        [sys.executable, str(GATE), "ios"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    started = Path(env["FAKE_XCODE_STARTED"])
    deadline = time.monotonic() + 10
    while (
        not started.exists() and process.poll() is None and time.monotonic() < deadline
    ):
        time.sleep(0.05)
    assert started.exists(), "fake xcodebuild did not start"
    process.send_signal(signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=10)

    assert process.returncode == 128 + signal.SIGTERM, (stdout, stderr)
    _assert_cleanup(state_path, log_path, registry)


def test_cleanup_preserves_young_gate_simulator_even_when_creator_is_gone(
    tmp_path: Path,
) -> None:
    env, state_path, log_path, registry = _make_fake_tools(tmp_path, stale_after=None)
    result = subprocess.run(
        [sys.executable, str(GATE), "cleanup"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    state = json.loads(state_path.read_text(encoding="utf-8"))
    devices = {
        device["udid"]: device
        for rows in state["default"]["devices"].values()
        for device in rows
    }
    actions = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert devices["old-scarecrow"]["state"] == "Shutdown"
    assert ["delete", "default", "old-scarecrow"] not in actions
    assert registry.exists() is False
