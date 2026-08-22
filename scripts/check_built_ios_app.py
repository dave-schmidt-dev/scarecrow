#!/usr/bin/env python3
"""Assert things about the iOS app that only the *built product* can answer.

Every other check in this gate reads sources, project settings or fakes. That
is a real gap and it cost this project twice, both times invisibly, both times
under a green suite:

  * ``INFOPLIST_KEY_UIBackgroundModes = audio`` was set in project.pbxproj and
    silently dropped, because that prefix only carries keys Xcode recognises
    and unrecognised names are discarded with no warning and no build failure.
    The setting reads as correct in Xcode. The app it produces is one iOS
    suspends the moment it goes to the background, so background recording --
    the product -- had never once worked.
  * ``CODE_SIGNING_ALLOWED = NO`` was set on every configuration since the MVP
    commit, so the app was linker-signed and carried no entitlements at all.
    A correct container id in the entitlements file and a correct key in
    Info.plist still leave every CloudKit call failing at runtime, because
    entitlements are applied at signing time and this app was never signed.

Both are project settings that are *present and correct* and do not reach the
binary. No amount of reading project.pbxproj finds either one. The only
witness is the product, so this asks the product.

Where the entitlements actually live
------------------------------------
Not in the code signature. The simulator SDK sets ``ENTITLEMENTS_ALLOWED = NO``
and ``ENTITLEMENTS_DESTINATION = __entitlements``, so ``codesign -d
--entitlements`` prints an empty blob for a correctly-entitled simulator build
and for a completely unsigned one alike. That indistinguishability is the trap:
it reads as "still broken" at the exact moment the thing starts working. The
entitlements are a ``__TEXT,__entitlements`` section in the Mach-O, and that is
what this reads.

Why not ~/Documents for DerivedData
-----------------------------------
``run_test_suite.sh`` records that building under ~/Documents puts the bundle
in a TCC-protected directory and blocks on a system prompt no unattended run
can answer -- an indefinite hang, observed twice. This only builds and never
launches, so it is probably safe there, but "probably" is not worth re-testing
a hazard someone already paid for twice. It builds under TMPDIR instead, which
also survives between runs and keeps the warm build under three seconds.
"""

from __future__ import annotations

import argparse
import binascii
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROJECT = ROOT / "native" / "ScarecrowMac.xcodeproj"
SCHEME = "ScarecrowiOS"
APP_NAME = "ScarecrowiOS.app"

# Read by CloudKitAvailability.containerIdentifier(). Named here so a rename
# that misses one side fails rather than silently checks nothing.
CONTAINER_PLIST_KEY = "ScarecrowCloudKitContainer"
CONTAINER_ENTITLEMENT = "com.apple.developer.icloud-container-identifiers"
SERVICES_ENTITLEMENT = "com.apple.developer.icloud-services"


def _derived_data_path() -> Path:
    return Path(os.environ.get("TMPDIR", "/tmp")) / "scarecrow-ios-app-dd"


def build(derived_data: Path) -> None:
    """Build the app target, raising with the log if it fails."""
    proc = subprocess.run(
        [
            "xcodebuild",
            "build",
            "-project",
            str(PROJECT),
            "-scheme",
            SCHEME,
            "-configuration",
            "Debug",
            "-sdk",
            "iphonesimulator",
            "-derivedDataPath",
            str(derived_data),
            "-quiet",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        # The log, not a summary of it: a build failure this check reports
        # without its diagnostics is one somebody has to reproduce by hand.
        raise SystemExit(
            f"FAIL built-ios-app: the app target did not build "
            f"(xcodebuild exited {proc.returncode}).\n"
            + (proc.stdout or "")
            + (proc.stderr or "")
        )


def find_app(derived_data: Path) -> Path:
    hits = sorted(derived_data.glob(f"Build/Products/*/{APP_NAME}"))
    if not hits:
        raise SystemExit(
            f"FAIL built-ios-app: xcodebuild reported success but no "
            f"{APP_NAME} exists under {derived_data}."
        )
    return hits[0]


def embedded_entitlements(binary: Path) -> dict:
    """Return the ``__TEXT,__entitlements`` plist, or {} if there is none.

    An absent section and an empty one mean different things -- unsigned versus
    signed-with-nothing -- but both are equally fatal here, so both arrive as
    {} and the caller names the missing key rather than the mechanism.
    """
    archs = subprocess.run(
        ["lipo", "-archs", str(binary)], capture_output=True, text=True
    ).stdout.split()
    # Pinned rather than left to otool's choice: without -arch it prints one
    # slice byte-wise and the next word-wise, and a decoder that assumes either
    # format produces garbage for half of a universal binary.
    arch = archs[0] if archs else "arm64"
    out = subprocess.run(
        ["otool", "-arch", arch, "-X", "-s", "__TEXT", "__entitlements", str(binary)],
        capture_output=True,
        text=True,
    ).stdout
    octets: list[str] = []
    for line in out.splitlines():
        for token in line.split()[1:]:  # [1:] drops the address column
            if re.fullmatch(r"[0-9a-fA-F]{2}", token):
                octets.append(token)
    if not octets:
        return {}
    try:
        return plistlib.loads(binascii.unhexlify("".join(octets)).rstrip(b"\x00"))
    except Exception:
        return {}


def check(app: Path) -> list[str]:
    """Return a list of failure descriptions; empty means the product is sound."""
    failures: list[str] = []

    info = plistlib.loads((app / "Info.plist").read_bytes())

    modes = info.get("UIBackgroundModes") or []
    if "audio" not in modes:
        failures.append(
            "the built Info.plist has no 'audio' in UIBackgroundModes "
            f"(found {modes!r}). iOS will suspend this app on backgrounding "
            "and it will stop recording. If UIBackgroundModes is set as an "
            "INFOPLIST_KEY_ build setting, that is the bug: Xcode drops "
            "unrecognised INFOPLIST_KEY_ names without warning."
        )

    declared = info.get(CONTAINER_PLIST_KEY)
    if not declared:
        failures.append(
            f"the built Info.plist has no {CONTAINER_PLIST_KEY}; "
            "CloudKitAvailability.containerIdentifier() reads this key."
        )

    ents = embedded_entitlements(app / app.stem)
    containers = ents.get(CONTAINER_ENTITLEMENT) or []
    if not containers:
        failures.append(
            f"the built binary carries no {CONTAINER_ENTITLEMENT}. "
            "Check CODE_SIGNING_ALLOWED on the app target: with it NO the app "
            "is linker-signed and no entitlements are applied at all."
        )
    elif declared and declared not in containers:
        # The pairing that matters at runtime. CKContainer(identifier:) with an
        # id the entitlements do not carry does not return nil and does not
        # throw: it crashes at __allocating_init.
        failures.append(
            f"the Info.plist asks for container {declared!r} but the binary is "
            f"entitled only for {containers!r}. CKContainer(identifier:) with "
            "an unentitled id crashes at __allocating_init."
        )

    services = ents.get(SERVICES_ENTITLEMENT) or []
    if "CloudKit" in services or not containers:
        pass  # the missing-container failure above already says it
    else:
        failures.append(
            f"the built binary has {SERVICES_ENTITLEMENT} = {services!r}, "
            "which does not include CloudKit."
        )

    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--app",
        type=Path,
        help="inspect an already-built .app instead of building one",
    )
    args = parser.parse_args()

    if args.app:
        app = args.app
    else:
        derived_data = _derived_data_path()
        build(derived_data)
        app = find_app(derived_data)

    failures = check(app)
    if failures:
        print(f"FAIL built-ios-app: {app}")
        for f in failures:
            print(f"  {f}")
        return 1
    print(
        f"ok built-ios-app: {app.name} carries background audio "
        "and its CloudKit entitlement"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
