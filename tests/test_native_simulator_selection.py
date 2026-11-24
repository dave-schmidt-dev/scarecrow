"""Native iOS gate selects the shared iPhone on the newest standard iOS 27.x runtime."""

import importlib.util
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts" / "native_mvp_gate.py"
GATE_SPEC = importlib.util.spec_from_file_location("native_mvp_gate_tested", GATE)
assert GATE_SPEC is not None and GATE_SPEC.loader is not None
NATIVE_GATE = importlib.util.module_from_spec(GATE_SPEC)
GATE_SPEC.loader.exec_module(NATIVE_GATE)

IOS_27_9_RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-27-9"
IOS_27_10_RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-27-10"
IOS_26_RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-26-5"


def simulator_device(
    udid: str,
    name: str,
    *,
    state: str = "Shutdown",
    available: bool = True,
    iphone: bool = True,
) -> dict[str, object]:
    """Build one synthetic simctl device row without consulting host state."""
    family = "iPhone-17" if iphone else "iPad-Pro-13-inch-M5"
    return {
        "udid": udid,
        "name": name,
        "state": state,
        "isAvailable": available,
        "deviceTypeIdentifier": f"com.apple.CoreSimulator.SimDeviceType.{family}",
    }


def discover_simulator(devices: dict[str, list[dict[str, object]]]) -> str:
    """Run the gate selector against a synthetic simctl JSON response."""
    command = ["xcrun", "simctl", "list", "devices", "available", "--json"]
    response = subprocess.CompletedProcess(
        args=command,
        returncode=0,
        stdout=json.dumps({"devices": devices}),
        stderr="",
    )
    with patch.object(
        NATIVE_GATE.subprocess, "run", return_value=response
    ) as run_simctl:
        destination = NATIVE_GATE.first_available_simulator()
    run_simctl.assert_called_once()
    assert run_simctl.call_args.args[0] == command
    return destination


def test_gate_excludes_ios_26_and_uses_numeric_runtime_order() -> None:
    destination = discover_simulator(
        {
            IOS_26_RUNTIME: [simulator_device("ios26", "iPhone 18 Pro")],
            IOS_27_9_RUNTIME: [simulator_device("ios279", "iPhone 18 Pro")],
            IOS_27_10_RUNTIME: [simulator_device("ios2710", "iPhone 18 Pro")],
        }
    )
    assert destination == "platform=iOS Simulator,id=ios2710"


def test_gate_skips_booted_devices_and_requires_shared_iphone_name() -> None:
    destination = discover_simulator(
        {
            IOS_27_10_RUNTIME: [
                simulator_device("booted", "iPhone 18 Pro", state="Booted"),
                simulator_device("project", "My Project Phone"),
                simulator_device("generic", "iPhone 18 Pro"),
            ]
        }
    )
    assert destination == "platform=iOS Simulator,id=generic"


def test_gate_fails_when_newest_runtime_has_no_shut_down_iphone() -> None:
    try:
        discover_simulator(
            {
                IOS_27_9_RUNTIME: [simulator_device("older", "iPhone 18 Pro")],
                IOS_27_10_RUNTIME: [
                    simulator_device("booted", "iPhone 18 Pro", state="Booted"),
                    simulator_device("custom", "Project Phone"),
                    simulator_device("ipad", "iPad Pro", iphone=False),
                ],
            }
        )
    except SystemExit as exc:
        message = str(exc)
    else:
        raise AssertionError("expected newest-runtime simulator discovery to fail")

    assert "no available shut-down iPhone" in message
    assert IOS_27_10_RUNTIME in message
    assert "refusing fallback" in message
