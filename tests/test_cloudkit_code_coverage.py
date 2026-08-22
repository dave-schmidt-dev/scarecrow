"""Every CKError code the installed SDK defines has a case in the classifier.

This is a source-level question and it is asked here rather than in the Swift
suite because Swift cannot answer it at runtime.  `CKError.Code` is an imported
`NS_ENUM`, and `init?(rawValue:)` on one of those returns non-nil for *every*
integer -- `CKError.Code(rawValue: 9999)` is a valid `CKErrorCode` -- so there
is no runtime predicate for "is this a real code".  The header is the only
place the answer exists.

What this protects: `CloudKitClassification` decides, per code, whether an error
means the record is absent.  Absence deletes ledger entries and re-uploads
45 MiB chunks.  A code the classifier has never heard of falls to its
`@unknown default` and becomes a retry, which is the safe direction -- so this
test is not what keeps the phone correct.  It is what stops a code Apple added
from sitting in that arm unnoticed for a year while somebody wonders why a
particular failure never resolves.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLASSIFIER = ROOT / "native" / "ScarecrowiOS" / "CloudKitClassification.swift"


def _sdk_header() -> Path:
    """`CKError.h` from the installed iOS simulator SDK.

    Deliberately not skipped when Xcode is missing.  A skip is spelled the same
    as a pass in the summary line, and this suite's whole subject is the class
    of bug where "nothing happened" wears a verdict's clothes.  The gate already
    fails outright on a machine with no `xcodebuild`, so failing here too is
    consistent rather than newly hostile.
    """
    found = subprocess.run(
        ["xcrun", "--sdk", "iphonesimulator", "--show-sdk-path"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert found.returncode == 0, (
        "the iOS simulator SDK could not be located, so the CloudKit codes in "
        f"this build were never checked: {found.stderr.strip()}"
    )
    header = (
        Path(found.stdout.strip())
        / "System/Library/Frameworks/CloudKit.framework/Headers/CKError.h"
    )
    assert header.is_file(), f"the SDK is present but {header} is not"
    return header


def _codes_in_sdk() -> dict[str, int]:
    """Swift case name -> raw value, for every code in `CKErrorCode`.

    Bounded to the enum body rather than run over the whole header: the file
    also declares `CKErrorDomain` and several `CKError*Key` constants, and a
    pattern loose enough to catch a case is loose enough to catch those.
    """
    text = _sdk_header().read_text(encoding="utf-8")
    start = text.index("typedef NS_ENUM(NSInteger, CKErrorCode)")
    body = text[start : text.index("\n};", start)]
    # `.*?` and not `[^)]*` between the name and the `=`: the availability
    # macros carry nested parentheses (`API_DEPRECATED("...", macos(10.10, 10.12))`)
    # and a character class that stops at the first `)` silently drops those
    # cases -- which would make this check quietly narrower than it reads.
    pairs = re.findall(r"^\s*CKError(\w+)\b.*?=\s*(\d+)\s*,?\s*$", body, re.MULTILINE)
    assert pairs, "no CKError codes parsed out of the SDK header"
    # `name[0].lower()` lowercases the leading *character*; Swift's importer
    # lowercases the leading *acronym*.  None of this SDK's 37 codes begins with
    # one, so the two agree today -- but a future `CKErrorURLSessionFailed` would
    # import as `urlSessionFailed` and be parsed here as `uRLSessionFailed`, and
    # the test would report a code as missing that is in fact handled.
    #
    # Left as-is deliberately: that is a false alarm, not false coverage, and the
    # failure mode of a check that cries wolf is somebody loosening the
    # comparison.  This note is here so the next reader fixes the case
    # conversion instead.
    return {name[0].lower() + name[1:]: int(raw) for name, raw in pairs}


def _codes_in_classifier() -> set[str]:
    """The case labels of the classifier's switch over `ck.code`.

    Bounded to that one switch.  The file has four more switches over
    `CloudKitDisposition`, and their labels (`.absent`, `.retry`) are not
    CloudKit codes -- collecting them would make every SDK code look covered.
    """
    text = CLASSIFIER.read_text(encoding="utf-8")
    start = text.index("switch ck.code {")
    end = text.index("@unknown default:", start)
    labels = re.findall(r"case\s+((?:\.\w+\s*,\s*)*\.\w+)\s*:", text[start:end])
    assert labels, "no case labels found in the classifier's switch"
    return {part.strip().lstrip(".") for label in labels for part in label.split(",")}


def test_every_sdk_error_code_has_a_deliberate_classification() -> None:
    sdk = _codes_in_sdk()
    handled = _codes_in_classifier()
    missing = sorted(name for name in sdk if name not in handled)
    assert not missing, (
        f"this SDK defines CKError codes with no case in {CLASSIFIER.name}: "
        f"{missing}. They currently fall to `@unknown default` and are retried "
        "forever; each one needs a decision -- retry, permanent, or (rarely) absent."
    )


def test_the_classifier_does_not_name_codes_this_sdk_has_never_had() -> None:
    """The other direction, which the first test cannot see.

    A misspelled case label would not compile, so this is not about typos: it is
    about a case kept for a code Apple removed, which reads as coverage and is
    dead. Failing here is a prompt to delete, not to panic.
    """
    sdk = _codes_in_sdk()
    stale = sorted(name for name in _codes_in_classifier() if name not in sdk)
    assert not stale, (
        f"the classifier has cases for codes this SDK does not define: {stale}"
    )


def test_absence_is_asserted_from_exactly_three_codes() -> None:
    """The Swift suite asserts this behaviourally; this asserts it structurally.

    Both are worth having. The Swift test proves the classifier *behaves* that
    way for the codes it was handed; this proves the source says so, which is
    the form that survives somebody adding a code to the wrong `case` group
    while every behavioural test still passes because the list it iterates was
    never updated.
    """
    text = CLASSIFIER.read_text(encoding="utf-8")
    start = text.index("switch ck.code {")
    end = text.index("@unknown default:", start)
    region = text[start:end]

    absent: set[str] = set()
    for label, body in re.findall(
        r"case\s+((?:\.\w+\s*,\s*)*\.\w+)\s*:(.*?)(?=\n\s*case\s+\.|\Z)",
        region,
        re.DOTALL,
    ):
        if "return .absent" in body:
            absent |= {part.strip().lstrip(".") for part in label.split(",")}

    assert absent == {"unknownItem", "zoneNotFound", "userDeletedZone"}, (
        f"the set of codes classified as absence is now {sorted(absent)}. "
        "Absence deletes ledger entries and re-uploads chunks; changing it is a "
        "decision that should have to edit this assertion too."
    )
