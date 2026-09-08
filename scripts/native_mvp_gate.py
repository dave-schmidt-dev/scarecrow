#!/usr/bin/env python3
"""Unsigned, finite native MVP contract gate.

The gate intentionally checks project structure and the shared contract before
invoking Xcode. Progress is written to stderr so callers can show it live.
"""

from __future__ import annotations

import argparse
import json
import os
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


def first_available_simulator() -> str:
    progress("discovering an available iOS Simulator")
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
    devices = json.loads(result.stdout).get("devices", {})
    for runtime in sorted(devices, reverse=True):
        if ".SimRuntime.iOS-" not in runtime:
            continue
        for device in devices[runtime]:
            if device.get("isAvailable") and device.get("udid"):
                progress(f"using iOS Simulator {device.get('name', device['udid'])}")
                return f"platform=iOS Simulator,id={device['udid']}"
    raise SystemExit("no available iOS Simulator")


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
