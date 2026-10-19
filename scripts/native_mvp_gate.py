#!/usr/bin/env python3
"""Unsigned, finite native MVP contract gate.

The gate intentionally checks project structure and the shared contract before
invoking Xcode. Progress is written to stderr so callers can show it live.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

try:
    from scripts import native_defaults_guard as defaults_guard
except ModuleNotFoundError:  # run as a script: scripts/ is sys.path[0]
    import native_defaults_guard as defaults_guard

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "native" / "ScarecrowMVP.xcodeproj"
MODES = {"shared", "ios", "mac", "companion", "all", "cleanup", "mac-ui"}
LOCKED_MODES = {"shared", "ios", "mac", "all", "cleanup", "mac-ui"}
MAC_SELECTOR = re.compile(
    r"ScarecrowMacTests/[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)?"
)
DEFAULT_XCODE_TIMEOUT_SECONDS = 600.0
SIMULATOR_DISCOVERY_TIMEOUT_SECONDS = 30.0
SIMULATOR_COMMAND_TIMEOUT_SECONDS = 30.0
SIMULATOR_NAME_PREFIX = "scarecrow-gate-"
SIMULATOR_NAME_PATTERN = re.compile(r"^scarecrow-gate-([1-9][0-9]*)-.+")
NATIVE_TEST_TEMP_DIRECTORY_PATTERN = re.compile(
    r"scarecrow-(?:import|mac)-[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}"
)
SIMULATOR_STALE_AFTER_SECONDS = 86_400.0
XCTEST_CLONE_NAME = re.compile(r"Clone [0-9]+ of .+")
XCTEST_DEVICE_SET = Path(
    os.environ.get(
        "GATE_XCTEST_DEVICE_SET",
        str(Path.home() / "Library" / "Developer" / "XCTestDevices"),
    )
).expanduser()
OWNED_CLONE_REGISTRY = Path(
    os.environ.get(
        "SCARECROW_GATE_CLONE_REGISTRY",
        str(ROOT / ".logs" / "native-gate-xctest-clones.json"),
    )
)
IOS_RUNTIME_PATTERN = re.compile(r"(?:^|\.)iOS-(\d+(?:-\d+)+)$")
GENERIC_IPHONE_NAME = re.compile(
    r"iPhone(?: \d{1,2}[A-Za-z]?(?: (?:Pro(?: Max)?|Plus|mini|Max|Air))?"
    r"| SE(?: \(\d+(?:st|nd|rd|th) generation\))?)?"
)
_ACTIVE_CHILD: subprocess.Popen[object] | None = None


def progress(message: str) -> None:
    print(f"[native-gate] {message}", file=sys.stderr, flush=True)


def native_test_temp_directories(temp_root: Path | None = None) -> set[Path]:
    """Return Scarecrow Mac XCTest scratch directories directly under TMPDIR."""
    root = temp_root if temp_root is not None else Path(tempfile.gettempdir())
    if not root.exists():
        return set()
    return {
        child
        for child in root.iterdir()
        if NATIVE_TEST_TEMP_DIRECTORY_PATTERN.fullmatch(child.name)
        and child.is_dir()
        and not child.is_symlink()
    }


def _native_temp_leak_summary(leaked: set[Path]) -> str:
    """Format at most twenty path names so a broken run cannot flood logs."""
    names = [path.name for path in sorted(leaked)[:20]]
    if len(leaked) > len(names):
        names.append(f"... and {len(leaked) - len(names)} more")
    return ", ".join(names)


def run_with_native_temp_hygiene(
    test_command: Callable[[], None], *, temp_root: Path | None = None
) -> None:
    """Fail on new XCTest temp directories without masking an XCTest failure."""
    before = native_test_temp_directories(temp_root)
    try:
        test_command()
    except BaseException:
        try:
            leaked = native_test_temp_directories(temp_root) - before
        except BaseException as hygiene_error:
            progress(f"could not complete temp hygiene check: {hygiene_error}")
        else:
            if leaked:
                progress(
                    "TEMP_DIRECTORY_LEAK also found after XCTest failure; "
                    "preserving original failure: " + _native_temp_leak_summary(leaked)
                )
        raise

    leaked = native_test_temp_directories(temp_root) - before
    if leaked:
        raise SystemExit(
            "native gate TEMP_DIRECTORY_LEAK: new scarecrow-import-* or "
            "scarecrow-mac-* directories: " + _native_temp_leak_summary(leaked)
        )


def positive_timeout(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise SystemExit(
            f"native gate configuration error: {name} must be a positive number"
        ) from exc
    if value <= 0:
        raise SystemExit(
            f"native gate configuration error: {name} must be a positive number"
        )
    return value


def run(command: list[str], timeout: float) -> None:
    global _ACTIVE_CHILD
    progress("running " + " ".join(command))
    child = subprocess.Popen(command, cwd=ROOT, start_new_session=True)
    _ACTIVE_CHILD = child
    try:
        returncode = child.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _stop_child(child, signal.SIGTERM)
        message = f"native gate TIMEOUT after {timeout:g}s: {command[0]}"
        raise SystemExit(message) from exc
    finally:
        if _ACTIVE_CHILD is child:
            _ACTIVE_CHILD = None
    if returncode:
        raise SystemExit(f"native gate COMMAND_FAILED exit={returncode}: {command[0]}")


def _stop_child(child: subprocess.Popen[object], signum: int) -> None:
    """Stop a gate subprocess group before simulator cleanup begins."""
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signum)
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def _handle_gate_signal(signum: int, _frame: object) -> None:
    child = _ACTIVE_CHILD
    if child is not None and child.poll() is None:
        _stop_child(child, signum)
    raise SystemExit(128 + signum)


def _install_signal_handlers() -> None:
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _handle_gate_signal)


def require_tools(*names: str) -> None:
    """Fail before a gate when its host toolchain is unavailable."""
    missing = [name for name in names if shutil.which(name) is None]
    if missing:
        raise SystemExit(
            "native gate preflight: missing required tool(s): "
            + ", ".join(missing)
            + "; install/select full Xcode command-line tools on the publication host"
        )


def run_companion_gate(*, timeout: float) -> None:
    """Build and ad-hoc verify the companion in a disposable output root."""
    require_tools("xcrun", "plutil", "codesign")
    with tempfile.TemporaryDirectory(prefix="scarecrow-companion-gate-") as output:
        run(
            [
                "env",
                "SIGN_IDENTITY=-",
                "bash",
                str(ROOT / "scripts" / "tcc_spike" / "build.sh"),
                "--output-root",
                output,
            ],
            timeout=timeout,
        )


def has_swift_sources(*directories: str) -> bool:
    """Return whether every target directory holds Swift sources at any depth."""
    excluded = {"build", "DerivedData"}
    return all(
        any(
            not excluded.intersection(path.parts[len((ROOT / "native").parts) :])
            for path in (ROOT / "native" / directory).rglob("*.swift")
        )
        for directory in directories
    )


def run_tests(
    scheme: str,
    destination: str,
    *,
    derived_data: str,
    xcode_timeout: float,
    only_testing: list[str] | None = None,
) -> None:
    with tempfile.TemporaryDirectory(prefix="scarecrow-native-xcresult-") as output:
        command = [
            "xcodebuild", "test",
            "-project", str(PROJECT),
            "-scheme", scheme,
            "-destination", destination,
            "-configuration", "Debug", "-parallel-testing-enabled", "NO",
            "-derivedDataPath", derived_data,
            "-resultBundlePath", str(Path(output) / "result.xcresult"),
        ]  # fmt: skip
        # Ad-hoc, the Mac host (app bundle ID) re-asked for ~/Documents every build.
        if scheme != "ScarecrowMacTests":
            command += ["CODE_SIGNING_ALLOWED=NO", "CODE_SIGNING_REQUIRED=NO"]
        if scheme in {"ScarecrowMacTests", "ScarecrowSharedTests", "ScarecrowiOSTests"}:
            command.append(f"CONFIGURATION_BUILD_DIR={Path(output) / 'Debug'}")
        if scheme == "ScarecrowMacTests":
            command.append("DEBUG_INFORMATION_FORMAT=dwarf-with-dsym")
        command.extend(f"-only-testing:{selector}" for selector in only_testing or ())
        run(command, timeout=xcode_timeout)


def _ios_26_runtime_version(runtime: str) -> tuple[int, ...] | None:
    """Return the numeric version for an iOS 26.x runtime key."""
    match = IOS_RUNTIME_PATTERN.search(runtime)
    if match is None:
        return None
    version = tuple(int(part) for part in match.group(1).split("-"))
    return version if version[0] == 26 and len(version) >= 2 else None


def _is_iphone(device: dict[str, object]) -> bool:
    """Recognize iPhone simulator devices by their type, with a name fallback."""
    device_type = device.get("deviceTypeIdentifier")
    if isinstance(device_type, str) and device_type:
        return ".iPhone-" in device_type
    name = device.get("name")
    return isinstance(name, str) and (name == "iPhone" or name.startswith("iPhone "))


def _generic_iphone_preference(device: dict[str, object]) -> tuple[int, str, str]:
    """Rank stock simulator names before custom names used by other projects."""
    name = device.get("name")
    udid = device.get("udid")
    safe_name = name if isinstance(name, str) else ""
    safe_udid = udid if isinstance(udid, str) else ""
    generic = GENERIC_IPHONE_NAME.fullmatch(safe_name) is not None
    return (0 if generic else 1, safe_name.casefold(), safe_udid)


def simulator_destination_from_payload(payload: object) -> tuple[str, str]:
    """Select a shut-down iPhone in the newest represented iOS 26.x runtime."""
    if not isinstance(payload, dict) or not isinstance(payload.get("devices"), dict):
        raise SystemExit("native gate simulator discovery error: invalid simctl JSON")

    devices_by_runtime = payload["devices"]
    runtime_versions = {
        runtime: version
        for runtime in devices_by_runtime
        if isinstance(runtime, str)
        and (version := _ios_26_runtime_version(runtime)) is not None
    }
    if not runtime_versions:
        raise SystemExit("no installed iOS 26.x runtime in simctl device list")

    newest_runtime = max(runtime_versions, key=runtime_versions.__getitem__)
    runtime_devices = devices_by_runtime[newest_runtime]
    if not isinstance(runtime_devices, list):
        runtime_devices = []
    eligible = [
        device
        for device in runtime_devices
        if isinstance(device, dict)
        and device.get("isAvailable") is True
        and device.get("state") == "Shutdown"
        and isinstance(device.get("udid"), str)
        and device["udid"]
        and _is_iphone(device)
    ]
    if not eligible:
        raise SystemExit(
            "no available shut-down iPhone in newest iOS 26.x runtime "
            f"{newest_runtime}; refusing fallback to an older runtime"
        )

    device = min(eligible, key=_generic_iphone_preference)
    name = device.get("name")
    udid = device["udid"]
    display_name = name if isinstance(name, str) else udid
    return f"platform=iOS Simulator,id={udid}", display_name


def first_available_simulator() -> str:
    progress("discovering a shut-down iPhone in the newest iOS 26.x runtime")
    try:
        result = subprocess.run(
            ["xcrun", "simctl", "list", "devices", "available", "--json"],
            cwd=ROOT,
            timeout=SIMULATOR_DISCOVERY_TIMEOUT_SECONDS,
            check=False,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(
            "native gate TIMEOUT after "
            f"{SIMULATOR_DISCOVERY_TIMEOUT_SECONDS:g}s: xcrun simctl"
        ) from exc
    if result.returncode:
        raise SystemExit(
            f"native gate COMMAND_FAILED exit={result.returncode}: xcrun simctl"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise SystemExit(
            "native gate simulator discovery error: invalid simctl JSON"
        ) from exc
    destination, name = simulator_destination_from_payload(payload)
    progress(f"using iOS Simulator {name}")
    return destination


def _simctl(
    *arguments: str, device_set: Path | None = None, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    global _ACTIVE_CHILD
    command = ["xcrun", "simctl"]
    if device_set is not None:
        command.extend(["--set", str(device_set)])
    command.extend(arguments)
    command_timeout = timeout or positive_timeout(
        "SCARECROW_SIMULATOR_COMMAND_TIMEOUT_SECONDS",
        SIMULATOR_COMMAND_TIMEOUT_SECONDS,
    )
    child = subprocess.Popen(
        command,
        cwd=ROOT,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _ACTIVE_CHILD = child
    try:
        try:
            stdout, stderr = child.communicate(timeout=command_timeout)
        except subprocess.TimeoutExpired as exc:
            _stop_child(child, signal.SIGTERM)
            stdout, stderr = child.communicate()
            raise SystemExit(
                f"native gate TIMEOUT after {command_timeout:g}s: xcrun simctl"
            ) from exc
    finally:
        if _ACTIVE_CHILD is child:
            _ACTIVE_CHILD = None
    result = subprocess.CompletedProcess(command, child.returncode, stdout, stderr)
    if result.returncode:
        detail = result.stderr.strip()
        raise SystemExit(
            f"native gate COMMAND_FAILED exit={result.returncode}: xcrun simctl"
            + (f": {detail}" if detail else "")
        )
    return result


def _device_rows(payload: object) -> dict[str, dict[str, object]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("devices"), dict):
        raise SystemExit("native gate simulator discovery error: invalid simctl JSON")
    rows: dict[str, dict[str, object]] = {}
    for runtime_devices in payload["devices"].values():
        if not isinstance(runtime_devices, list):
            continue
        for device in runtime_devices:
            if not isinstance(device, dict):
                continue
            udid = device.get("udid")
            if isinstance(udid, str) and udid:
                rows[udid] = device
    return rows


def _inventory(
    *, device_set: Path | None = None, timeout: float | None = None
) -> dict[str, dict[str, object]]:
    result = _simctl(
        "list", "devices", "--json", device_set=device_set, timeout=timeout
    )
    try:
        return _device_rows(json.loads(result.stdout))
    except json.JSONDecodeError as exc:
        raise SystemExit(
            "native gate simulator discovery error: invalid simctl JSON"
        ) from exc


def _is_in_device_set(device: dict[str, object], device_set: Path) -> bool:
    data_path = device.get("dataPath")
    if not isinstance(data_path, str) or not data_path:
        return False
    try:
        return Path(data_path).resolve().is_relative_to(device_set.resolve())
    except OSError:
        return False


def _device_birthtime(device: dict[str, object]) -> float | None:
    data_path = device.get("dataPath")
    if not isinstance(data_path, str) or not data_path:
        return None
    try:
        metadata = Path(data_path).parent.stat()
    except OSError:
        return None
    return float(getattr(metadata, "st_birthtime", metadata.st_ctime))


def _read_clone_registry() -> set[str]:
    try:
        payload = json.loads(OWNED_CLONE_REGISTRY.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(
            "native gate cleanup error: invalid owned-clone registry"
        ) from exc
    udids = payload.get("udids") if isinstance(payload, dict) else None
    if not isinstance(udids, list) or any(
        not isinstance(value, str) for value in udids
    ):
        raise SystemExit("native gate cleanup error: invalid owned-clone registry")
    return set(udids)


def _write_clone_registry(udids: set[str]) -> None:
    if not udids:
        OWNED_CLONE_REGISTRY.unlink(missing_ok=True)
        return
    OWNED_CLONE_REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    temporary = OWNED_CLONE_REGISTRY.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"udids": sorted(udids)}, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(temporary, OWNED_CLONE_REGISTRY)


def _shutdown_owned_simulator(udid: str, *, device_set: Path | None = None) -> None:
    """Boundedly stop an owned simulator and verify its final state."""
    deadline = time.monotonic() + positive_timeout(
        "SCARECROW_SIMULATOR_COMMAND_TIMEOUT_SECONDS",
        SIMULATOR_COMMAND_TIMEOUT_SECONDS,
    )
    last_error = ""
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        device = _inventory(device_set=device_set, timeout=remaining).get(udid)
        state = device.get("state") if device else None
        if state == "Shutdown":
            return
        if state not in {"Booting", "Booted", "Shutting Down"}:
            raise SystemExit(
                f"native gate cleanup error: simulator {udid} "
                f"has unexpected state {state}"
            )
        if state != "Shutting Down":
            try:
                _simctl("shutdown", udid, device_set=device_set, timeout=remaining)
            except SystemExit as exc:
                last_error = str(exc)
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))

    device = _inventory(device_set=device_set, timeout=1.0).get(udid)
    state = device.get("state") if device else None
    if state != "Shutdown":
        detail = f" ({last_error})" if last_error else ""
        raise SystemExit(
            f"native gate cleanup error: simulator {udid} remains {state}{detail}"
        )


def _delete_owned_clones(udids: set[str]) -> set[str]:
    """Delete only registered XCTest clones inside XCTestDevices."""
    if not udids:
        return set()
    rows = _inventory(device_set=XCTEST_DEVICE_SET)
    unresolved: set[str] = set()
    for udid in sorted(udids):
        device = rows.get(udid)
        if device is None:
            continue
        name = device.get("name")
        state = device.get("state")
        if (
            not isinstance(name, str)
            or XCTEST_CLONE_NAME.fullmatch(name) is None
            or not _is_in_device_set(device, XCTEST_DEVICE_SET)
        ):
            progress(f"preserving unverified XCTest device {udid}")
            unresolved.add(udid)
            continue
        if state in {"Booting", "Booted"}:
            try:
                _shutdown_owned_simulator(udid, device_set=XCTEST_DEVICE_SET)
            except SystemExit:
                unresolved.add(udid)
                continue
            rows = _inventory(device_set=XCTEST_DEVICE_SET)
            device = rows.get(udid)
            state = device.get("state") if device else None
        if state != "Shutdown":
            progress(f"preserving owned XCTest clone {name} ({udid}) state={state}")
            unresolved.add(udid)
            continue
        try:
            _simctl("delete", udid, device_set=XCTEST_DEVICE_SET)
        except SystemExit:
            progress(f"failed to delete owned XCTest clone {name} ({udid})")
            unresolved.add(udid)
        else:
            progress(f"deleted owned XCTest clone {name} ({udid})")
    return unresolved


def cleanup_owned_simulators() -> None:
    """Sweep only this gate's named devices and exact clone-registry UDIDs."""
    stale_after = SIMULATOR_STALE_AFTER_SECONDS
    raw_stale_after = os.environ.get("SCARECROW_SIMULATOR_STALE_SECONDS")
    if raw_stale_after is not None:
        try:
            stale_after = float(raw_stale_after)
        except ValueError as exc:
            raise SystemExit(
                "native gate configuration error: "
                "SCARECROW_SIMULATOR_STALE_SECONDS must be non-negative"
            ) from exc
        if stale_after < 0:
            raise SystemExit(
                "native gate configuration error: "
                "SCARECROW_SIMULATOR_STALE_SECONDS must be non-negative"
            )

    rows = _inventory()
    now = time.time()
    for udid, device in rows.items():
        name = device.get("name")
        if not isinstance(name, str) or not name.startswith(SIMULATOR_NAME_PREFIX):
            continue
        match = SIMULATOR_NAME_PATTERN.fullmatch(name)
        birthtime = _device_birthtime(device)
        stale = birthtime is not None and now - birthtime > stale_after
        creator_alive = True
        if match is not None:
            try:
                os.kill(int(match.group(1)), 0)
            except ProcessLookupError:
                creator_alive = False
            except PermissionError:
                creator_alive = True
        if (
            match is not None
            and stale
            and not creator_alive
            and device.get("state") == "Shutdown"
        ):
            _simctl("delete", udid)
            progress(f"deleted stale gate simulator {name} ({udid})")
        else:
            progress(
                f"preserving gate simulator {name} ({udid}) "
                f"state={device.get('state')} stale={stale} "
                f"creator_alive={creator_alive}"
            )

    owned = _read_clone_registry()
    unresolved = _delete_owned_clones(owned)
    _write_clone_registry(unresolved)


def _shutdown_gate_boot(udid: str, *, gate_boot_owned: bool) -> None:
    if not gate_boot_owned:
        return
    _shutdown_owned_simulator(udid)
    progress(f"shut down gate-booted simulator {udid}")


def _new_xctest_clones(
    before: set[str], started_at: float, ended_at: float
) -> set[str]:
    rows = _inventory(device_set=XCTEST_DEVICE_SET)
    new: set[str] = set()
    for udid, device in rows.items():
        name = device.get("name")
        if (
            udid in before
            or not isinstance(name, str)
            or XCTEST_CLONE_NAME.fullmatch(name) is None
            or not _is_in_device_set(device, XCTEST_DEVICE_SET)
        ):
            continue
        birthtime = _device_birthtime(device)
        if birthtime is None or not started_at - 2 <= birthtime <= ended_at + 2:
            continue
        new.add(udid)
    return new


def run_ios_tests(*, derived_data: str, xcode_timeout: float) -> None:
    """Run iOS tests on a shut-down iOS 26.x device with bounded cleanup."""
    cleanup_owned_simulators()
    destination = first_available_simulator()
    udid = destination.partition("id=")[2]
    if not udid:
        raise SystemExit(
            "native gate simulator discovery error: destination has no UDID"
        )
    selected = _inventory().get(udid)
    if selected is None or selected.get("state") != "Shutdown":
        raise SystemExit(
            "native gate simulator changed after selection; "
            "refusing to use a booted device"
        )

    # The outer UI-test lock excludes peer gates from the shared XCTest set.
    before = set(_inventory(device_set=XCTEST_DEVICE_SET))
    # Selection verified Shutdown while this process owns the exclusive UI
    # lock, so every boot state after this point belongs to this attempt.
    gate_boot_owned = True
    started_at = time.time()
    try:
        _simctl("boot", udid)
        run_tests(
            "ScarecrowiOSTests",
            destination,
            derived_data=derived_data,
            xcode_timeout=xcode_timeout,
        )
    finally:
        previous_handlers = {
            signum: signal.signal(signum, signal.SIG_IGN)
            for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        }
        try:
            try:
                ended_at = time.time()
                newly_created = _new_xctest_clones(before, started_at, ended_at)
                prior_owned = _read_clone_registry()
                _write_clone_registry(prior_owned | newly_created)
                unresolved = _delete_owned_clones(prior_owned)
                unresolved |= _delete_owned_clones(newly_created)
                _write_clone_registry(unresolved)
                if unresolved:
                    raise SystemExit(
                        "native gate cleanup error: unable to remove owned "
                        "XCTest clone(s): " + ", ".join(sorted(unresolved))
                    )
            finally:
                _shutdown_gate_boot(udid, gate_boot_owned=gate_boot_owned)
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)


def _exec_under_ui_lock(mode: str, only_testing: list[str] | None = None) -> None:
    lock = Path(
        os.environ.get(
            "APPLE_UI_TEST_LOCK",
            str(Path.home() / ".agent" / "bin" / "apple-ui-test-lock"),
        )
    ).expanduser()
    if not lock.is_file() or not os.access(lock, os.X_OK):
        raise SystemExit(f"native gate preflight: UI-test lock unavailable: {lock}")
    command = [str(lock), "--label", "Scarecrow exclusive native gate", "--",
               sys.executable, str(Path(__file__).resolve()),
               mode, "--inside-ui-lock"]  # fmt: skip
    for selector in only_testing or ():
        command.extend(("--only-testing", selector))
    progress("waiting for the exclusive Apple native gate lock")
    os.execv(str(lock), command)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=sorted(MODES))
    parser.add_argument("--inside-ui-lock", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--only-testing", action="append", help="Headless Mac tests")
    args = parser.parse_args()
    if args.only_testing is not None and (
        args.mode != "mac"
        or len(args.only_testing) > 3
        or any(MAC_SELECTOR.fullmatch(value) is None for value in args.only_testing)
    ):
        parser.error(
            "--only-testing requires mac mode: ScarecrowMacTests/Class[/Method]"
        )
    if args.inside_ui_lock and args.mode not in LOCKED_MODES:
        raise SystemExit(
            "--inside-ui-lock is only valid for serialized native gate modes"
        )
    if args.mode in LOCKED_MODES and not args.inside_ui_lock:
        if args.only_testing:
            _exec_under_ui_lock(args.mode, args.only_testing)
        else:
            _exec_under_ui_lock(args.mode)
    _install_signal_handlers()
    xcode_timeout = positive_timeout(
        "SCARECROW_NATIVE_XCODE_TIMEOUT_SECONDS", DEFAULT_XCODE_TIMEOUT_SECONDS
    )
    progress(
        f"mode={args.mode}; xcode timeout={xcode_timeout:g}s; "
        f"simulator discovery timeout={SIMULATOR_DISCOVERY_TIMEOUT_SECONDS:g}s"
    )
    if args.mode != "companion" and not PROJECT.exists():
        raise SystemExit("missing native/ScarecrowMVP.xcodeproj")
    if args.mode == "cleanup":
        cleanup_owned_simulators()
        progress("pass")
        return 0
    if args.mode in {"companion", "all"}:
        run_companion_gate(timeout=xcode_timeout)
    if args.mode == "companion":
        progress("pass")
        return 0
    require_tools("xcodebuild")
    if args.mode == "mac-ui":
        from native_mac_ui_gate import run_mac_ui_tests

        run_mac_ui_tests(ROOT, run=run, progress=progress, xcode_timeout=xcode_timeout)
        if args.mode == "mac-ui":
            progress("pass")
            return 0
    derived_data = str(ROOT / ".build" / "native-ui-derived-data")
    Path(derived_data).mkdir(parents=True, exist_ok=True)
    # xcodebuild requires -scheme when -derivedDataPath is used with -list.
    # Scope the reusable cache to this checkout; keep result bundles transient.
    command = [
        "xcodebuild", "-list",
        "-project", str(PROJECT),
        "-scheme", "ScarecrowSharedTests",
        "-derivedDataPath", derived_data,
    ]  # fmt: skip
    run(command, timeout=xcode_timeout)
    if args.mode in {"shared", "all"}:
        run_tests(
            "ScarecrowSharedTests",
            "platform=macOS",
            derived_data=derived_data,
            xcode_timeout=xcode_timeout,
        )
    if args.mode in {"ios", "all"}:
        if has_swift_sources("ScarecrowiOS", "ScarecrowiOSTests"):
            run_ios_tests(derived_data=derived_data, xcode_timeout=xcode_timeout)
        else:
            progress("iOS target is predeclared; app lane source is not present yet")
    if args.mode in {"mac", "all"}:
        if has_swift_sources("ScarecrowMac", "ScarecrowMacTests"):
            with defaults_guard.no_new_test_keys():
                run_with_native_temp_hygiene(
                    lambda: run_tests(
                        "ScarecrowMacTests",
                        "platform=macOS",
                        derived_data=derived_data,
                        xcode_timeout=xcode_timeout,
                        only_testing=args.only_testing,
                    )
                )
        else:
            progress("Mac target is predeclared; app lane source is not present yet")
    if args.mode == "all":
        progress("shared, iOS, Mac, and all mode progress contracts emitted")
    progress("pass")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
