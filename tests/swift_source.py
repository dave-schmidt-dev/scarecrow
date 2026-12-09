"""Swift source families that contract tests scan, as one text each.

The size-compliance decomposition split several Swift files that contract
tests used to read as a single document: each original file kept its core and
its coherent descendants moved to named files. Every family below lists one
original file and all of its descendants in the order their code appeared in
the original file, so a test that slices the text between two declarations
still gets the same code, and an absence check still covers the whole original
domain instead of narrowing to the reduced main file. A listed file that is
missing raises ``FileNotFoundError``: a family never silently shrinks to the
files that happen to exist. ``tests/mac_source.py`` is the counterpart for the
Mac app source; the iOS app view/model family is not split and stays in
``tests/_native_mvp_contract_support.py``.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IOS_DIR = ROOT / "native" / "ScarecrowiOS"
IOS_TESTS_DIR = ROOT / "native" / "ScarecrowiOSTests"
MAC_TESTS_DIR = ROOT / "native" / "ScarecrowMacTests"
SHARED_DIR = ROOT / "native" / "ScarecrowShared"
SHARED_TESTS_DIR = ROOT / "native" / "ScarecrowSharedTests"

# The capture-support types preceded the engine in ScarecrowSpeechEngine.swift;
# the private system adapters stayed beside the engine that constructs them.
SPEECH_ENGINE_FILES = (
    "ScarecrowSpeechCaptureSupport.swift",
    "ScarecrowSpeechEngine.swift",
)
# The audio lifecycle test group and the shared fakes moved out of
# ScarecrowSpeechEngineTests.swift, in that original order.
SPEECH_ENGINE_TEST_FILES = (
    "ScarecrowSpeechEngineTests.swift",
    "ScarecrowSpeechAudioLifecycleTests.swift",
    "ScarecrowSpeechTestDoubles.swift",
)
# The interface, recovery, capture/transcript and library/settings test groups
# moved out of ScarecrowiOSTests.swift as extensions of its class.
IOS_APP_TEST_FILES = (
    "ScarecrowiOSTests.swift",
    "ScarecrowiOSInterfaceTests.swift",
    "ScarecrowiOSRecoveryTests.swift",
    "ScarecrowiOSCaptureAndTranscriptTests.swift",
    "ScarecrowiOSLibraryAndSettingsTests.swift",
)
# The pairing, Keychain and transfer declarations moved out of
# ScarecrowNearbyProtocol.swift, in that original group order.
SHARED_NEARBY_FILES = (
    "ScarecrowNearbyProtocol.swift",
    "ScarecrowNearbyPairing.swift",
    "ScarecrowNearbyKeychain.swift",
    "ScarecrowNearbyTransferModels.swift",
)
# The pairing, manifest/import and outbox-record test groups moved out of
# ScarecrowSharedTests.swift as extensions of its class.
SHARED_TEST_FILES = (
    "ScarecrowSharedTests.swift",
    "ScarecrowSharedPairingTests.swift",
    "ScarecrowSharedManifestAndImportTests.swift",
    "ScarecrowSharedOutboxRecordTests.swift",
)
# The error/connectivity/status types preceded the actor in ScarecrowOutbox.swift;
# the actor's persistence methods moved to a same-actor extension.
OUTBOX_FILES = (
    "ScarecrowOutboxTypes.swift",
    "ScarecrowOutbox.swift",
    "ScarecrowOutboxPersistence.swift",
)
# The retry/recovery test group moved out of ScarecrowOutboxTests.swift.
OUTBOX_TEST_FILES = (
    "ScarecrowOutboxTests.swift",
    "ScarecrowOutboxRetryTests.swift",
)
# The lifecycle, capture/transcript, diagnostics, annotation/decision and
# library test groups moved out of ScarecrowMacTests.swift as extensions of its
# class; the shared fakes and the free temporaryDirectory(for:) helper moved
# to the doubles file, and the sidebar class moved to its own file.
MAC_TEST_FILES = (
    "ScarecrowMacTests.swift",
    "ScarecrowMacRecorderLifecycleTests.swift",
    "ScarecrowMacCaptureAndTranscriptTests.swift",
    "ScarecrowMacTranscriptDiagnosticsTests.swift",
    "ScarecrowMacAnnotationAndDecisionTests.swift",
    "ScarecrowMacLibraryTests.swift",
    "ScarecrowMacTestDoubles.swift",
    "ScarecrowCaptureSidebarCollapseTests.swift",
)
# The connection/lifecycle test group moved out of ScarecrowBridgeClientTests.swift.
MAC_BRIDGE_TEST_FILES = (
    "ScarecrowBridgeClientTests.swift",
    "ScarecrowBridgeLifecycleTests.swift",
    "ScarecrowBridgeFeatureDecodeTests.swift",
)


def family_files(directory: Path, names: tuple[str, ...]) -> list[Path]:
    """Every file of a family, in family order; a missing file fails the family."""
    files = [directory / name for name in names]
    missing = [str(path) for path in files if not path.is_file()]
    if missing:
        raise FileNotFoundError(f"Swift family files missing: {missing}")
    return files


def family_text(directory: Path, names: tuple[str, ...]) -> str:
    """A family's files as one text, joined in family order."""
    return "\n".join(
        path.read_text(encoding="utf-8") for path in family_files(directory, names)
    )


def speech_engine_source() -> str:
    """The speech engine plus its capture support, as one text."""
    return family_text(IOS_DIR, SPEECH_ENGINE_FILES)


def speech_engine_tests_source() -> str:
    """The speech engine test class plus its lifecycle and doubles files."""
    return family_text(IOS_TESTS_DIR, SPEECH_ENGINE_TEST_FILES)


def ios_app_tests_source() -> str:
    """The iOS app test class plus every extension group split from it."""
    return family_text(IOS_TESTS_DIR, IOS_APP_TEST_FILES)


def shared_nearby_source() -> str:
    """The shared Nearby protocol plus its pairing, Keychain and transfer files."""
    return family_text(SHARED_DIR, SHARED_NEARBY_FILES)


def shared_tests_source() -> str:
    """The shared test class plus every extension group split from it."""
    return family_text(SHARED_TESTS_DIR, SHARED_TEST_FILES)


def outbox_source() -> str:
    """The outbox actor plus its types and persistence extension."""
    return family_text(IOS_DIR, OUTBOX_FILES)


def outbox_tests_source() -> str:
    """The outbox test class plus its retry/recovery extension."""
    return family_text(IOS_TESTS_DIR, OUTBOX_TEST_FILES)


def mac_tests_source() -> str:
    """The Mac test class, its extension groups, its doubles and the sidebar."""
    return family_text(MAC_TESTS_DIR, MAC_TEST_FILES)


def mac_bridge_tests_source() -> str:
    """The bridge client test class plus its lifecycle extension."""
    return family_text(MAC_TESTS_DIR, MAC_BRIDGE_TEST_FILES)


def assert_unique(source: str, needle: str) -> None:
    """Fail unless ``needle`` occurs exactly once in ``source``."""
    count = source.count(needle)
    assert count == 1, f"expected exactly one {needle!r}, found {count}"


def unique_index(source: str, needle: str) -> int:
    """Index of the only occurrence of ``needle``; missing or ambiguous matches fail.

    A pinned declaration must be located exactly once across the whole family,
    so a declaration check cannot be satisfied by a call site or silently lose
    its declaration to a file the reader no longer scans.
    """
    assert_unique(source, needle)
    return source.index(needle)


def member_body(source: str, declaration: str, closing: str) -> str:
    """The one ``declaration`` and its body, sliced up to ``closing``.

    An ordering assertion stays inside the member that owns it, so a family
    split cannot satisfy it with a call site from another file.
    """
    start = unique_index(source, declaration)
    return source[start : source.index(closing, start)]
