"""The pair that can disagree, and one direction of disagreement crashes.

``CKContainer(identifier:)`` with an id the entitlements do not carry does not
return nil and does not throw: it crashes at ``__allocating_init``.  Measured on
this toolchain, not assumed.

On iOS nothing can check this at runtime -- ``SecTaskCopyValueForEntitlement``
is macOS-only, and the embedded entitlements are not readable from the bundle.
So the app decides from an Info.plist key set by the same build configuration
that adds the entitlement, which makes the two a pair that a person keeps in
step by hand.

This is the check that keeps them in step, because nothing else does.  Xcode
will not warn, the compiler cannot see it, and the Swift tests exercise the
decision but not the project settings it reads.
"""

from __future__ import annotations

import plistlib
import re
from pathlib import Path

PBXPROJ = Path("native/ScarecrowMac.xcodeproj/project.pbxproj")
PLIST_KEY = "ScarecrowCloudKitContainer"
DEAD_BUILD_SETTING = "INFOPLIST_KEY_ScarecrowCloudKitContainer"
ENTITLEMENT_KEY = "com.apple.developer.icloud-container-identifiers"

IOS_APP_TARGET = "ScarecrowiOS"


def _ios_app_configs() -> list[tuple[str, str]]:
    """(name, build settings) for every configuration of the iOS app target.

    Resolved through the target, not by configuration name.  Xcode renamed
    these from "Debug ios app"/"Release ios app" to plain "Debug"/"Release"
    when the CloudKit capability was added, and there are now ten blocks in
    this file called one or the other.  A name lookup would either miss or --
    worse -- answer about a different target, which is the exact confusion the
    bounded search below was written to prevent.
    """
    text = PBXPROJ.read_text(encoding="utf-8")
    target = re.search(
        rf"[A-F0-9]{{24}}\s*/\* {re.escape(IOS_APP_TARGET)} \*/\s*=\s*\{{"
        r"\s*isa = PBXNativeTarget;\s*buildConfigurationList = ([A-F0-9]{24})",
        text,
    )
    assert target is not None, f"no native target {IOS_APP_TARGET!r} in {PBXPROJ}"
    listing = re.search(
        re.escape(target.group(1))
        + r"\s*/\*[^*]*\*/\s*=\s*\{\s*isa = XCConfigurationList;"
        r"[\s\S]*?buildConfigurations = \(([^)]*)\)",
        text,
    )
    assert listing is not None, f"no configuration list for {IOS_APP_TARGET}"
    out: list[tuple[str, str]] = []
    for cfg in re.findall(r"[A-F0-9]{24}", listing.group(1)):
        block = re.search(
            re.escape(cfg) + r"\s*/\* (\S+) \*/\s*=\s*\{\s*isa = XCBuildConfiguration;"
            r"[\s\S]*?buildSettings = \{([^}]*)\}",
            text,
        )
        assert block is not None, f"no XCBuildConfiguration body for {cfg}"
        out.append((block.group(1), block.group(2)))
    return out


def _infoplist_path(config: str) -> Path | None:
    # \b matters: without it this matches the tail of
    # GENERATE_INFOPLIST_FILE = YES and reports the path "YES".
    match = re.search(r'\bINFOPLIST_FILE\s*=\s*"?([^;"]+)"?\s*;', config)
    if match is None:
        return None
    return Path("native") / match.group(1).strip()


def _declared_container(config: str) -> str | None:
    """The container id the built app will actually read.

    Read from the Info.plist named by INFOPLIST_FILE, not from a build
    setting.  Measured 2026-08-22: INFOPLIST_KEY_<name> only carries keys Xcode
    recognises and drops anything else without a warning, so the same id
    spelled as a build setting reaches no built product at all.  Reading the
    setting here would report a container the app cannot see.
    """
    path = _infoplist_path(config)
    if path is None or not path.exists():
        return None
    with path.open("rb") as handle:
        value = plistlib.load(handle).get(PLIST_KEY)
    if not isinstance(value, str):
        return None
    # Present but blank is the absence of a container, exactly as
    # CloudKitAvailability treats it. Spelled the same in both places on
    # purpose: a gate that disagreed with the code about what "configured"
    # means would pass builds the app then refuses, or the reverse.
    return value.strip() or None


def _entitlements_path(config: str) -> Path | None:
    match = re.search(r'\bCODE_SIGN_ENTITLEMENTS\s*=\s*"?([^;"]+)"?\s*;', config)
    if match is None:
        return None
    return Path("native") / match.group(1).strip()


def _entitled_containers(config: str) -> list[str]:
    path = _entitlements_path(config)
    if path is None:
        return []
    assert path.exists(), (
        f"CODE_SIGN_ENTITLEMENTS points at {path}, which does not exist"
    )
    with path.open("rb") as handle:
        return list(plistlib.load(handle).get(ENTITLEMENT_KEY, []))


def test_the_plist_key_and_the_entitlement_are_declared_together() -> None:
    """Either both or neither, per configuration.

    A key with no entitlement is the crashing direction: the app reads a
    container id, believes it may use CloudKit, and dies on launch.  An
    entitlement with no key is the silent one: the phone can transfer and never
    tries, which looks exactly like a phone with nothing to send.
    """
    for name, config in _ios_app_configs():
        declared = _declared_container(config)
        entitled = _entitled_containers(config)
        assert (declared is None) == (not entitled), (
            f"{name}: Info.plist container is {declared!r} but the entitlement "
            f"lists {entitled!r}. A key without an entitlement crashes at launch; "
            f"an entitlement without a key transfers nothing and looks like an "
            f"empty phone."
        )


def test_a_declared_container_is_one_the_entitlement_actually_carries() -> None:
    """Both present is not enough -- they have to name the same container.

    ``CKContainer(identifier:)`` crashes on an id absent from the entitlements,
    and "absent" includes a typo in a list that is otherwise populated.
    """
    for name, config in _ios_app_configs():
        declared = _declared_container(config)
        if declared is None:
            continue
        entitled = _entitled_containers(config)
        assert declared in entitled, (
            f"{name}: Info.plist names {declared!r}, which is not in the entitled "
            f"containers {entitled!r}. CKContainer crashes on an id it is not "
            f"entitled to."
        )


def test_the_container_id_is_not_spelled_as_a_build_setting() -> None:
    """The spelling that compiles, reads correctly, and reaches nothing.

    ``INFOPLIST_KEY_<name>`` only carries keys Xcode recognises.  A custom one
    is dropped from the generated Info.plist with no warning and no build
    failure, so the project asserts a container the built app cannot read.
    Measured against a real product on 2026-08-22, which is also how
    ``UIBackgroundModes`` turned out to have been missing from every build this
    project had ever produced.

    Nothing above catches this on its own: with the id only in a build setting,
    ``_declared_container`` returns None and the pairing tests read as a build
    that has simply not been configured for CloudKit yet.
    """
    text = PBXPROJ.read_text(encoding="utf-8")
    assert DEAD_BUILD_SETTING not in text, (
        f"{DEAD_BUILD_SETTING} is set in {PBXPROJ}. That prefix does not carry "
        f"custom keys into the built Info.plist -- put {PLIST_KEY} in the file "
        f"named by INFOPLIST_FILE instead."
    )


def test_the_configurations_this_check_covers_still_exist() -> None:
    """The check's own subject, pinned.

    Every assertion above loops over the iOS app target's configurations.  If
    the target is renamed or its configuration list is emptied, the loop body
    never runs and the tests pass while checking nothing -- a green result that
    means the opposite of what it reads as.  This is the assertion that fails
    in that case.

    It deliberately does not name the configurations.  They were "Debug ios
    app" and "Release ios app" until Xcode renamed both to plain "Debug" and
    "Release" while adding a capability, and a check pinned to those names
    failed for a reason that had nothing to do with what it was guarding.
    """
    configs = _ios_app_configs()
    assert configs, (
        f"the {IOS_APP_TARGET} target has no build configurations, so the "
        f"entitlement pairing checks above are looping over nothing and "
        f"passing vacuously"
    )
    for name, config in configs:
        assert config.strip(), f"{name}: empty build settings block"
