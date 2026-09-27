"""Shared helpers and fixtures for the test_native_mvp_contract_* test modules."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHARED_DIR = ROOT / "native" / "ScarecrowShared"


DESIGN = SHARED_DIR / "ScarecrowDesign.swift"
SHARED_TESTS = ROOT / "native" / "ScarecrowSharedTests" / "ScarecrowSharedTests.swift"
PROJECT = ROOT / "native" / "ScarecrowMVP.xcodeproj" / "project.pbxproj"


IOS_SPEECH_ENGINE = ROOT / "native" / "ScarecrowiOS" / "ScarecrowSpeechEngine.swift"


IOS_AUDIO_WORKER = ROOT / "native" / "ScarecrowiOS" / "ScarecrowAudioWorker.swift"
IOS_APP = ROOT / "native" / "ScarecrowiOS" / "ScarecrowiOS.swift"


IOS_NEARBY_SENDER = ROOT / "native" / "ScarecrowiOS" / "ScarecrowNearbySender.swift"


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
