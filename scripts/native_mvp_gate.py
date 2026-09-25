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
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "native" / "ScarecrowMVP.xcodeproj"
MODES = {"shared", "ios", "mac", "companion", "all"}
DEFAULT_XCODE_TIMEOUT_SECONDS = 600.0
SIMULATOR_DISCOVERY_TIMEOUT_SECONDS = 30.0
IOS_RUNTIME_PATTERN = re.compile(r"(?:^|\.)iOS-(\d+(?:-\d+)+)$")
GENERIC_IPHONE_NAME = re.compile(
    r"iPhone(?: \d{1,2}[A-Za-z]?(?: (?:Pro(?: Max)?|Plus|mini|Max|Air))?"
    r"| SE(?: \(\d+(?:st|nd|rd|th) generation\))?)?"
)


def progress(message: str) -> None:
    print(f"[native-gate] {message}", file=sys.stderr, flush=True)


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
    progress("running " + " ".join(command))
    try:
        result = subprocess.run(command, cwd=ROOT, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        message = f"native gate TIMEOUT after {timeout:g}s: {command[0]}"
        raise SystemExit(message) from exc
    if result.returncode:
        raise SystemExit(
            f"native gate COMMAND_FAILED exit={result.returncode}: {command[0]}"
        )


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
    return all(
        any((ROOT / "native" / directory).glob("*.swift")) for directory in directories
    )


def run_tests(
    scheme: str, destination: str, *, derived_data: str, xcode_timeout: float
) -> None:
    run(
        [
            "xcodebuild",
            "test",
            "-project",
            str(PROJECT),
            "-scheme",
            scheme,
            "-destination",
            destination,
            "-configuration",
            "Debug",
            "-derivedDataPath",
            derived_data,
            "-parallel-testing-enabled",
            "NO",
            "CODE_SIGNING_ALLOWED=NO",
            "CODE_SIGNING_REQUIRED=NO",
        ],
        timeout=xcode_timeout,
    )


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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=sorted(MODES))
    args = parser.parse_args()
    xcode_timeout = positive_timeout(
        "SCARECROW_NATIVE_XCODE_TIMEOUT_SECONDS", DEFAULT_XCODE_TIMEOUT_SECONDS
    )
    progress(
        f"mode={args.mode}; xcode timeout={xcode_timeout:g}s; "
        f"simulator discovery timeout={SIMULATOR_DISCOVERY_TIMEOUT_SECONDS:g}s"
    )
    if args.mode != "companion" and not PROJECT.exists():
        raise SystemExit("missing native/ScarecrowMVP.xcodeproj")
    if args.mode in {"companion", "all"}:
        run_companion_gate(timeout=xcode_timeout)
    if args.mode == "companion":
        progress("pass")
        return 0
    require_tools("xcodebuild")
    with tempfile.TemporaryDirectory(prefix="scarecrow-native-mvp-") as derived_data:
        # Inside the temporary directory, and after it exists, so the preflight
        # cannot mint a shared DerivedData entry.  xcodebuild keys that shared
        # directory on the project's absolute path, so a gate run from a copied
        # tree -- a mutation harness, a worktree, an agent scratchpad -- left a
        # permanent entry behind for a tree that no longer exists.  -scheme is
        # not decoration: xcodebuild rejects -derivedDataPath without one of
        # -scheme, -testProductsPath or -xctestrun, and -list still reports
        # every target with it present.
        run(
            [
                "xcodebuild",
                "-list",
                "-project",
                str(PROJECT),
                "-scheme",
                "ScarecrowSharedTests",
                "-derivedDataPath",
                derived_data,
            ],
            timeout=xcode_timeout,
        )
        if args.mode in {"shared", "all"}:
            run_tests(
                "ScarecrowSharedTests",
                "platform=macOS",
                derived_data=derived_data,
                xcode_timeout=xcode_timeout,
            )
        if args.mode in {"ios", "all"}:
            if has_swift_sources("ScarecrowiOS", "ScarecrowiOSTests"):
                run_tests(
                    "ScarecrowiOSTests",
                    first_available_simulator(),
                    derived_data=derived_data,
                    xcode_timeout=xcode_timeout,
                )
            else:
                progress(
                    "iOS target is predeclared; app lane source is not present yet"
                )
        if args.mode in {"mac", "all"}:
            if has_swift_sources("ScarecrowMac", "ScarecrowMacTests"):
                run_tests(
                    "ScarecrowMacTests",
                    "platform=macOS",
                    derived_data=derived_data,
                    xcode_timeout=xcode_timeout,
                )
            else:
                progress(
                    "Mac target is predeclared; app lane source is not present yet"
                )
    if args.mode == "all":
        progress("shared, iOS, Mac, and all mode progress contracts emitted")
    progress("pass")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
