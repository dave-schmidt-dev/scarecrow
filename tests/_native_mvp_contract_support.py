"""Shared helpers and fixtures for the test_native_mvp_contract_* test modules."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHARED_DIR = ROOT / "native" / "ScarecrowShared"
MAC_DIR = ROOT / "native" / "ScarecrowMac"
SESSION_LAYOUT_SWIFT = MAC_DIR / "Services" / "ScarecrowSessionLayout.swift"

SWIFT_STRING_LITERAL = re.compile(r'"((?:[^"\\]|\\.)*)"')
LAYOUT_OK_COMMENT = re.compile(r"//\s*layout-ok:[ \t]*(\S.*?)\s*$")


DESIGN = SHARED_DIR / "ScarecrowDesign.swift"
PROJECT = ROOT / "native" / "ScarecrowMVP.xcodeproj" / "project.pbxproj"


IOS_AUDIO_WORKER = ROOT / "native" / "ScarecrowiOS" / "ScarecrowAudioWorker.swift"
IOS_APP = ROOT / "native" / "ScarecrowiOS" / "ScarecrowiOS.swift"
# The iOS app target is split across these files; contract tests read them as one
# document, in the original declaration order, so marker slicing keeps working.
IOS_APP_SOURCES = tuple(
    ROOT / "native" / "ScarecrowiOS" / name
    for name in (
        "ScarecrowiOSSharedTypes.swift",
        "ScarecrowiOSViewModel.swift",
        "ScarecrowiOSViewModel+TranscriptsAndDelivery.swift",
        "ScarecrowiOSViewModel+Upload.swift",
        "ScarecrowiOSContentView.swift",
        "ScarecrowiOSContentView+Capture.swift",
        "ScarecrowiOSContentView+Recordings.swift",
        "ScarecrowiOS.swift",
    )
)


IOS_NEARBY_SENDER = ROOT / "native" / "ScarecrowiOS" / "ScarecrowNearbySender.swift"


def ios_app_source() -> str:
    """Return the concatenated text of every iOS app view, view-model and entry file."""
    return "\n".join(path.read_text() for path in IOS_APP_SOURCES)


def configuration_settings(project: str, identifier: str) -> str:
    """Return exactly one PBX build-configuration settings block by identifier."""
    match = re.search(
        rf"^\s*{identifier} /\* .*? \*/ = \{{isa = XCBuildConfiguration; "
        r"buildSettings = \{(.*?)\}; name = (?:Debug|Release); \};$",
        project,
        re.MULTILINE,
    )
    assert match, f"Missing or malformed build configuration {identifier}"
    return match.group(1)


def mac_swift_sources() -> list[Path]:
    """Return every Swift source of the Mac app target, sorted by path."""
    return sorted(MAC_DIR.rglob("*.swift"))


def swift_code_portion(line: str) -> str:
    """Return the line's code with any trailing // comment removed.

    A // inside a string literal is content, not a comment, so the scan
    tracks whether it is currently inside a (possibly escaped) literal.
    """
    in_string = False
    escaped = False
    for index, character in enumerate(line):
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character == "/" and line[index + 1 : index + 2] == "/":
            return line[:index]
    return line


def swift_string_literals(code: str) -> list[str]:
    """Return the string literals of a Swift code portion."""
    return SWIFT_STRING_LITERAL.findall(code)


def layout_ok_reason(line: str) -> str | None:
    """Return the line's layout-ok exemption reason, or None."""
    match = LAYOUT_OK_COMMENT.search(line)
    return match.group(1) if match else None
