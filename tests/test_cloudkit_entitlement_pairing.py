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
INFOPLIST_KEY = "INFOPLIST_KEY_ScarecrowCloudKitContainer"
ENTITLEMENT_KEY = "com.apple.developer.icloud-container-identifiers"

IOS_APP_CONFIGS = ("Debug ios app", "Release ios app")


def _config_block(name: str) -> str:
    """The build settings of one configuration, bounded to that configuration.

    Not a whole-file search: a key present in the *Mac* target would otherwise
    answer a question asked about the iOS one, and the answer would be wrong in
    the direction that reports agreement.
    """
    text = PBXPROJ.read_text(encoding="utf-8")
    match = re.search(rf"/\* {re.escape(name)} \*/ = \{{(.*?)\}}; name = ", text, re.S)
    assert match is not None, f"no build configuration named {name!r} in {PBXPROJ}"
    return match.group(1)


def _declared_container(config: str) -> str | None:
    match = re.search(rf'{re.escape(INFOPLIST_KEY)}\s*=\s*"?([^;"]*)"?\s*;', config)
    if match is None:
        return None
    value = match.group(1).strip()
    # Present but blank is the absence of a container, exactly as
    # CloudKitAvailability treats it. Spelled the same in both places on
    # purpose: a gate that disagreed with the code about what "configured"
    # means would pass builds the app then refuses, or the reverse.
    return value or None


def _entitlements_path(config: str) -> Path | None:
    match = re.search(r'CODE_SIGN_ENTITLEMENTS\s*=\s*"?([^;"]+)"?\s*;', config)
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
    for name in IOS_APP_CONFIGS:
        config = _config_block(name)
        declared = _declared_container(config)
        entitled = _entitled_containers(config)
        assert (declared is None) == (not entitled), (
            f"{name}: Info.plist container is {declared!r} but the entitlement lists "
            f"{entitled!r}. A key without an entitlement crashes at launch; an "
            f"entitlement without a key transfers nothing and looks like an "
            f"empty phone."
        )


def test_a_declared_container_is_one_the_entitlement_actually_carries() -> None:
    """Both present is not enough -- they have to name the same container.

    ``CKContainer(identifier:)`` crashes on an id absent from the entitlements,
    and "absent" includes a typo in a list that is otherwise populated.
    """
    for name in IOS_APP_CONFIGS:
        config = _config_block(name)
        declared = _declared_container(config)
        if declared is None:
            continue
        entitled = _entitled_containers(config)
        assert declared in entitled, (
            f"{name}: Info.plist names {declared!r}, which is not in the entitled "
            f"containers {entitled!r}. CKContainer crashes on an id it is not "
            f"entitled to."
        )


def test_the_configurations_this_check_covers_still_exist() -> None:
    """The check's own subject, pinned.

    Every assertion above loops over ``IOS_APP_CONFIGS``.  If a configuration is
    renamed, the loop body simply never runs and all three tests pass while
    checking nothing -- a green result that means the opposite of what it reads
    as.  This is the one assertion that fails in that case.
    """
    text = PBXPROJ.read_text(encoding="utf-8")
    for name in IOS_APP_CONFIGS:
        assert f"/* {name} */" in text, (
            f"build configuration {name!r} is gone, so the entitlement pairing "
            f"checks above are looping over nothing and passing vacuously"
        )
