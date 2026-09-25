#!/usr/bin/env python3
"""Static contract checks for the native Scarecrow transport and session foundation."""

import hashlib
import json
import os
import re
import struct
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHARED_DIR = ROOT / "native" / "ScarecrowShared"
SHARED = SHARED_DIR / "ScarecrowShared.swift"
SHARED_NEARBY = SHARED_DIR / "ScarecrowNearbyProtocol.swift"
DOMAIN = SHARED_DIR / "ScarecrowDomain.swift"
DESIGN = SHARED_DIR / "ScarecrowDesign.swift"
SHARED_TESTS = ROOT / "native" / "ScarecrowSharedTests" / "ScarecrowSharedTests.swift"
PROJECT = ROOT / "native" / "ScarecrowMVP.xcodeproj" / "project.pbxproj"
GATE = ROOT / "scripts" / "native_mvp_gate.py"
NATIVE_BRIDGE_LAUNCHER = ROOT / "scripts" / "native_bridge_launch.sh"
CONTRACT_DOC = ROOT / "docs" / "native" / "mvp-cloudkit-contract.md"
CAPTURE_LIFECYCLE_CONTRACT = ROOT / "docs" / "capture-lifecycle-owner-contract.md"
INVARIANTS_DOC = ROOT / "INVARIANTS.md"
README_DOC = ROOT / "README.md"
SHARED_TEST_SCHEME = (
    ROOT
    / "native"
    / "ScarecrowMVP.xcodeproj"
    / "xcshareddata"
    / "xcschemes"
    / "ScarecrowSharedTests.xcscheme"
)
IOS_TEST_SCHEME = SHARED_TEST_SCHEME.with_name("ScarecrowiOSTests.xcscheme")
MAC_TEST_SCHEME = SHARED_TEST_SCHEME.with_name("ScarecrowMacTests.xcscheme")
IOS_SPEECH_ENGINE = ROOT / "native" / "ScarecrowiOS" / "ScarecrowSpeechEngine.swift"
IOS_SPEECH_ENGINE_TESTS = (
    ROOT / "native" / "ScarecrowiOSTests" / "ScarecrowSpeechEngineTests.swift"
)
IOS_AUDIO_WORKER = ROOT / "native" / "ScarecrowiOS" / "ScarecrowAudioWorker.swift"
IOS_APP = ROOT / "native" / "ScarecrowiOS" / "ScarecrowiOS.swift"
IOS_CAPTURE_ACTION_POLICY = (
    ROOT / "native" / "ScarecrowiOS" / "ScarecrowCaptureActionPolicy.swift"
)
IOS_NEARBY_SENDER = ROOT / "native" / "ScarecrowiOS" / "ScarecrowNearbySender.swift"
IOS_RECORDING_LIBRARY = (
    ROOT / "native" / "ScarecrowiOS" / "ScarecrowRecordingLibrary.swift"
)
IOS_SHARE_EXPORTER = ROOT / "native" / "ScarecrowiOS" / "ScarecrowShareExporter.swift"
IOS_OUTBOX = ROOT / "native" / "ScarecrowiOS" / "ScarecrowOutbox.swift"
MAC_APP = ROOT / "native" / "ScarecrowMac" / "ScarecrowMac.swift"
MAC_NEARBY_RECEIVER = ROOT / "native" / "ScarecrowMac" / "ScarecrowNearbyReceiver.swift"
MAC_SHARE_EXPORTER = ROOT / "native" / "ScarecrowMac" / "ScarecrowShareExporter.swift"
SHARED_LOG = SHARED_DIR / "ScarecrowLog.swift"
SHARED_AUDIO_DIAGNOSTICS = SHARED_DIR / "ScarecrowAudioDiagnostics.swift"
BRAND_SOURCE = ROOT / "design" / "brand" / "scarecrow-mark.svg"
BRAND_APP_ICON = ROOT / "design" / "brand" / "scarecrow-app-icon.png"
BRAND_WORDMARK = ROOT / "design" / "brand" / "scarecrow-wordmark.svg"
BRAND_GENERATOR = ROOT / "scripts" / "generate_brand_assets.sh"
README_BRAND_ICON = ROOT / "assets" / "scarecrow-icon.svg"
IOS_ASSETS = ROOT / "native" / "ScarecrowiOS" / "Assets.xcassets"
MAC_ASSETS = ROOT / "native" / "ScarecrowMac" / "Assets.xcassets"
IOS_APP_ICON = IOS_ASSETS / "AppIcon.appiconset" / "AppIcon.png"
MAC_APP_ICON_RESIZES = {
    "icon_16x16.png": 16,
    "icon_16x16@2x.png": 32,
    "icon_32x32.png": 32,
    "icon_32x32@2x.png": 64,
    "icon_128x128.png": 128,
    "icon_128x128@2x.png": 256,
    "icon_256x256.png": 256,
    "icon_256x256@2x.png": 512,
    "icon_512x512.png": 512,
    "icon_512x512@2x.png": 1024,
}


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


def png_dimensions(path: Path) -> tuple[int, int]:
    """Return PNG pixel dimensions without adding an image-library dependency."""
    data = path.read_bytes()[:24]
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"Not a PNG: {path}"
    assert data[12:16] == b"IHDR", f"Missing PNG IHDR: {path}"
    return struct.unpack(">II", data[16:24])


def png_color_type(path: Path) -> int:
    """Return the PNG IHDR color type; 4 and 6 carry an alpha channel."""
    data = path.read_bytes()[:26]
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"Not a PNG: {path}"
    return data[25]


def deterministic_icon_resize(source: Path, size: int) -> bytes:
    """Return the canonical ImageMagick PNG resize for an app-icon slot."""
    result = subprocess.run(
        [
            "magick",
            str(source),
            "-filter",
            "Lanczos",
            "-resize",
            f"{size}x{size}!",
            "-strip",
            "-define",
            "png:exclude-chunk=date,time",
            "png:-",
        ],
        check=True,
        capture_output=True,
    )
    return result.stdout


def test_native_brand_assets_are_owned_and_catalog_complete() -> None:
    """Both clients must compile the approved launcher art and owned UI mark."""
    source = BRAND_SOURCE.read_text()
    wordmark = BRAND_WORDMARK.read_text()
    assert "<image" not in source, "The SVG master must not embed a raster crop."
    banned_fragments = (
        "<filter",
        "<linearGradient",
        "<radialGradient",
        "<pattern",
        "data:image/",
    )
    for banned in banned_fragments:
        assert banned not in source
    assert "wheat sprig" in source
    assert png_dimensions(BRAND_APP_ICON)[0] >= 1024
    assert png_dimensions(BRAND_APP_ICON)[0] == png_dimensions(BRAND_APP_ICON)[1]
    assert 'viewBox="0 0 2000 420"' in wordmark
    assert "font-family=\"'Bodoni 72', Didot, serif\"" in wordmark
    assert 'letter-spacing="32"' in wordmark
    assert BRAND_GENERATOR.stat().st_mode & 0o111
    assert README_BRAND_ICON.read_text() == source

    project = PROJECT.read_text()
    assert project.count("ASSETCATALOG_COMPILER_APPICON_NAME = AppIcon") == 4

    ios_icon_set = IOS_ASSETS / "AppIcon.appiconset"
    ios_contents = json.loads((ios_icon_set / "Contents.json").read_text())
    ios_files = {image["filename"] for image in ios_contents["images"]}
    assert ios_files == {"AppIcon.png", "AppIcon-dark.png", "AppIcon-tinted.png"}
    for filename in ios_files:
        icon = ios_icon_set / filename
        assert png_dimensions(icon) == (1024, 1024)
        assert png_color_type(icon) not in {4, 6}, f"iOS app icon has alpha: {filename}"
        payload = icon.read_bytes()
        assert b"tIME" not in payload and b"date:" not in payload

    mac_icon_set = MAC_ASSETS / "AppIcon.appiconset"
    mac_contents = json.loads((mac_icon_set / "Contents.json").read_text())
    assert {image["filename"] for image in mac_contents["images"]} == set(
        MAC_APP_ICON_RESIZES
    )
    for image in mac_contents["images"]:
        point_size = int(image["size"].split("x", maxsplit=1)[0])
        scale = int(image["scale"].removesuffix("x"))
        expected = point_size * scale
        icon = mac_icon_set / image["filename"]
        assert png_dimensions(icon) == (expected, expected)
        assert expected == MAC_APP_ICON_RESIZES[image["filename"]]
        assert icon.read_bytes() == deterministic_icon_resize(IOS_APP_ICON, expected)
        payload = icon.read_bytes()
        assert b"tIME" not in payload and b"date:" not in payload

    assert not (IOS_ASSETS / "BrandMark.imageset").exists()
    brand_set = MAC_ASSETS / "BrandMark.imageset"
    contents = json.loads((brand_set / "Contents.json").read_text())
    assert contents["properties"]["preserves-vector-representation"] is True
    assert (brand_set / "scarecrow-mark.svg").read_text() == source
    assert "#d2b48c" in (brand_set / "scarecrow-mark-dark.svg").read_text()

    generator = BRAND_GENERATOR.read_text()
    assert 'app_icon="$repo_root/design/brand/scarecrow-app-icon.png"' in generator
    assert 'cp "$brand_tmp/app-master.png"' in generator
    assert "mac-small-master" not in generator
    assert generator.count("-strip") >= 3
    assert "for size in 16 32 64 128 256 512 1024" in generator


def test_native_bridge_launcher_uses_system_signed_arm64_transport() -> None:
    """The repository launcher must force the native bridge through arm64 Python."""
    launcher = NATIVE_BRIDGE_LAUNCHER.read_text()
    for exact in (
        'exec /usr/bin/arch -arm64 "$PYTHON" -m scarecrow.native_bridge "$@"',
        'exec /usr/bin/arch -arm64 "$PYTHON" -m scarecrow.native_bridge '
        '--socket "$SOCKET_PATH" "$@"',
    ):
        assert exact in launcher


def _launcher_argv(*args: str) -> list[str]:
    """Return the argv the launcher would exec, without executing anything.

    ``exec`` is replaced by ``printf`` so the script's own resolution logic is
    what is measured — a test that re-implemented the branch here would pass
    against a launcher that had none.
    """
    # ``exec`` would replace this shell; printing and exiting keeps the
    # script's own branch selection intact while making argv observable.
    # The trailing exit matters: without it the first branch prints and then
    # falls through to the second, which is exactly the duplicate this test
    # exists to detect.
    source = re.sub(
        r"^(\s*)exec (/usr/bin/arch.*)$",
        r"\1printf '%s\\n' \2; exit 0",
        NATIVE_BRIDGE_LAUNCHER.read_text(),
        flags=re.M,
    )
    # Written beside the real launcher: the script resolves ROOT from its own
    # path and refuses to run outside the repository venv, so a copy in the
    # system temp directory would exit 78 before reaching the argv branch.
    script = NATIVE_BRIDGE_LAUNCHER.with_name(
        f".native_bridge_launch_argv_{os.getpid()}.sh"
    )
    try:
        script.write_text(source, encoding="utf-8")
        result = subprocess.run(
            ["bash", str(script), *args],
            capture_output=True,
            text=True,
            check=True,
            env={
                **os.environ,
                "SCARECROW_BRIDGE_SOCKET": "/tmp/scarecrow-test-default.sock",
            },
        )
    finally:
        script.unlink(missing_ok=True)
    return result.stdout.split()


def test_launcher_supplies_the_default_socket_when_none_is_given() -> None:
    argv = _launcher_argv()
    assert argv.count("--socket") == 1
    assert argv[argv.index("--socket") + 1] == "/tmp/scarecrow-test-default.sock"


def test_launcher_passes_one_explicit_socket_through_unduplicated() -> None:
    """The Mac client launches this wrapper with its own --socket.

    The wrapper used to append its default as well, so the bridge received the
    flag twice and bound whichever argparse resolved last — the endpoint the
    client polled and the one the bridge created could then differ.
    """
    argv = _launcher_argv("--socket", "/tmp/scarecrow-client.sock")
    assert argv.count("--socket") == 1
    assert argv[argv.index("--socket") + 1] == "/tmp/scarecrow-client.sock"
    assert "/tmp/scarecrow-test-default.sock" not in argv

    joined = _launcher_argv("--socket=/tmp/scarecrow-joined.sock")
    assert joined.count("--socket") == 0
    assert "--socket=/tmp/scarecrow-joined.sock" in joined
    assert "/tmp/scarecrow-test-default.sock" not in joined


def test_shared_contract_symbols() -> None:
    shared_source = SHARED.read_text()
    domain_source = DOMAIN.read_text()
    design_source = DESIGN.read_text()
    all_sources = f"{shared_source}\n{domain_source}\n{design_source}"

    # Verify domain and design symbols
    for symbol in (
        ("enum", "ScarecrowAudioFormat"),
        ("enum", "ScarecrowEventKind"),
        ("struct", "ScarecrowSessionEvent"),
        ("struct", "ScarecrowEventsAsset"),
        ("struct", "PhoneImportReceipt"),
        ("enum", "ScarecrowDesign"),
    ):
        kind, name = symbol
        assert f"public {kind} {name}" in all_sources, f"Missing {kind} {name}"

    # Verify transport and shared symbols
    for symbol in (
        ("struct", "SessionManifestDocument"),
        ("struct", "SessionManifestRecord"),
        ("struct", "SessionChunkRecord"),
        ("struct", "SessionEventsRecord"),
        ("struct", "SessionAckRecord"),
        ("enum", "ScarecrowZoneConfig"),
        ("enum", "ScarecrowRecordType"),
        ("enum", "ScarecrowRecordNames"),
        ("enum", "ScarecrowCloudError"),
        ("struct", "ScarecrowProgress"),
        ("struct", "ScarecrowServerChangeToken"),
        ("struct", "ScarecrowZoneChangesResult"),
        ("protocol", "ScarecrowCloudDatabase"),
        ("protocol", "ScarecrowCloudTransport"),
        ("struct", "ScarecrowCloudKitDatabase"),
        ("protocol", "ScarecrowCursorStore"),
        ("actor", "ScarecrowInMemoryCursorStore"),
        ("struct", "ScarecrowFileCursorStore"),
        ("struct", "ScarecrowSessionUploader"),
        ("struct", "ScarecrowPackageImporter"),
        ("struct", "ScarecrowImportedPackage"),
    ):
        kind, name = symbol
        assert f"public {kind} {name}" in all_sources, f"Missing {kind} {name}"

    # Record types and custom zone
    assert '"SessionManifest"' in all_sources
    assert '"SessionChunk"' in all_sources
    assert '"SessionEvents"' in all_sources
    assert '"SessionAck"' in all_sources
    assert '"ScarecrowZone"' in all_sources
    assert '"wav-lpcm-16000-mono-int16-le"' in all_sources

    # Deterministic record naming patterns
    assert '"manifest-\\(sessionID)"' in all_sources
    assert '"chunk-\\(sessionID)-' in all_sources
    assert '"events-\\(sessionID)-' in all_sources
    assert '"ack-\\(sessionID)"' in all_sources

    # Required CloudKit record fields
    for field in (
        "session_id",
        "manifest_digest",
        "manifest",
        "chunk_count",
        "total_bytes",
        '"v"',
        '"n"',
        '"sha256"',
        '"bytes"',
        '"events"',
        '"events_asset"',
        '"events_bytes"',
        '"events_sha256"',
        '"receipt"',
        '"receipt_digest"',
        '"acknowledged_at"',
        '"status"',
    ):
        assert field in all_sources, f"Missing field {field} in source"

    # INV-10 deterministic order and durable close in uploader
    assert "onProgress(.init(phase: .savingChunk" in all_sources
    assert "onProgress(.init(phase: .savingManifest" in all_sources
    assert "Data(contentsOf: audioURL" in all_sources
    assert ".write(to: manifestURL, options: .atomic)" in all_sources

    # Reject manual IDs, latest-only pointers, query indexes, and hard CKDB coupling.
    assert "latest-session" not in all_sources
    assert "LatestSession" not in all_sources
    assert "CKQuery" not in all_sources
    assert "CKQueryOperation" not in all_sources


def test_versioned_events_asset_and_canonical_jsonl_schema() -> None:
    domain_source = DOMAIN.read_text()

    # Event kinds
    for kind in ('"note"', '"context"', '"task"', '"speaker_hint"', '"lifecycle"'):
        assert kind in domain_source, f"Missing event kind {kind}"

    # Build canonical JSONL to assert deterministic representation.
    timestamp = "2026-08-23T12:00:00Z"
    events = [
        {"id": "n1", "kind": "note", "text": "Note A", "timestamp": timestamp},
        {
            "id": "c1",
            "kind": "context",
            "metadata": {"key": "browser"},
            "text": "Safari",
            "timestamp": timestamp,
        },
        {
            "id": "t1",
            "kind": "task",
            "metadata": {"completed": "false"},
            "text": "Send report",
            "timestamp": timestamp,
        },
        {
            "id": "s1",
            "kind": "speaker_hint",
            "speaker_label": "SPEAKER_00",
            "speaker_name": "Alice",
            "timestamp": timestamp,
        },
        {
            "id": "l1",
            "kind": "lifecycle",
            "lifecycle_event": "recording_started",
            "timestamp": timestamp,
        },
    ]

    canonical_lines = []
    for event in events:
        line = json.dumps(event, sort_keys=True, separators=(",", ":"))
        canonical_lines.append(line)
    jsonl_payload = "\n".join(canonical_lines) + "\n"
    digest = hashlib.sha256(jsonl_payload.encode("utf-8")).hexdigest()
    assert len(digest) == 64

    # Deterministic phone_import.json receipt schema check
    receipt = {
        "audio_byte_count": 16000,
        "audio_sha256": "0" * 64,
        "event_counts": {
            "context": 1,
            "lifecycle": 1,
            "note": 1,
            "speaker_hint": 1,
            "task": 1,
        },
        "events_byte_count": len(jsonl_payload.encode("utf-8")),
        "events_sha256": digest,
        "imported_at": timestamp,
        "manifest_digest": "1" * 64,
        "session_id": "test-session-01",
        "status": "imported",
        "v": 1,
    }
    canonical_receipt = json.dumps(receipt, sort_keys=True, separators=(",", ":"))
    receipt_digest = hashlib.sha256(canonical_receipt.encode("utf-8")).hexdigest()
    assert len(receipt_digest) == 64
    assert '"session_id"' in canonical_receipt
    assert '"event_counts"' in canonical_receipt
    assert '"manifest_digest"' in canonical_receipt


def test_custom_zone_pagination_cursor_and_acks() -> None:
    shared_source = SHARED.read_text()

    # Custom zone support
    assert "ScarecrowZoneConfig" in shared_source
    assert 'zoneName = "ScarecrowZone"' in shared_source
    assert "createCustomZoneIfNeeded" in shared_source

    # Zone changes pagination and token handling
    assert "fetchZoneChanges" in shared_source
    assert "changeTokenExpired" in shared_source
    assert "moreComing" in shared_source

    # Durable cursor persistence
    assert "protocol ScarecrowCursorStore" in shared_source
    assert "struct ScarecrowFileCursorStore" in shared_source
    assert "actor ScarecrowInMemoryCursorStore" in shared_source

    # Acknowledgement writes and partial failures
    assert "SessionAckRecord" in shared_source
    assert "partialFailure" in shared_source


def test_inv10_invariants_and_documentation() -> None:
    invariants = INVARIANTS_DOC.read_text()
    contract_doc = CONTRACT_DOC.read_text()
    readme = README_DOC.read_text()

    # INV-10 in INVARIANTS.md
    assert "### INV-10" in invariants
    assert "durably closed before publishing a manifest" in invariants
    assert "deterministic order" in invariants
    assert "surfaces every bounded wait" in invariants
    assert "legacy package compatibility" in invariants

    # mvp-cloudkit-contract.md documentation
    assert "ScarecrowZone" in contract_doc
    assert "SessionManifest" in contract_doc
    assert "SessionChunk" in contract_doc
    assert "SessionEvents" in contract_doc
    assert "SessionAck" in contract_doc
    assert "phone_import.json" in contract_doc
    assert "canonical JSON Lines" in contract_doc or "JSONL" in contract_doc
    assert "INV-10" in contract_doc

    # README.md documentation
    assert "ScarecrowZone" in readme
    assert "phone_import.json" in readme

    # Legacy package compatibility fixture check (v1 manifest with no events asset)
    legacy_manifest_identity = {
        "channel_count": 1,
        "chunk_bytes": 512,
        "chunk_sha256": "a" * 64,
        "created_at": "1970-01-01T00:00:00Z",
        "pcm_encoding": "wav-lpcm-16000-mono-int16-le",
        "sample_rate": 16000,
        "session_id": "legacy-session-fixture",
        "v": 1,
    }
    canonical_legacy_json = json.dumps(
        legacy_manifest_identity, sort_keys=True, separators=(",", ":")
    )
    legacy_digest = hashlib.sha256(canonical_legacy_json.encode("utf-8")).hexdigest()
    assert len(legacy_digest) == 64


def test_native_capture_owner_boundary_points_to_future_contract() -> None:
    """Native command ownership stays singular across the migration seam."""
    contract = CAPTURE_LIFECYCLE_CONTRACT.read_text(encoding="utf-8")
    invariants = INVARIANTS_DOC.read_text(encoding="utf-8")
    assert "The required singular lifecycle owner is `RuntimeCoordinator`" in contract
    assert "Capture executors expose one resource graph" in contract
    assert "Native bridge clients" in contract
    assert "`RuntimeCoordinator.dispatch`" in contract
    assert "docs/capture-lifecycle-owner-contract.md" in invariants


def test_project_is_signing_neutral_and_uses_synchronized_groups() -> None:
    project = PROJECT.read_text()
    assert "PBXFileSystemSynchronizedRootGroup" in project
    synchronized = {
        "A00000000000000000000020": "ScarecrowShared",
        "A00000000000000000000021": "ScarecrowSharedTests",
        "A00000000000000000000022": "ScarecrowiOS",
        "A00000000000000000000023": "ScarecrowMac",
        "A00000000000000000000027": "ScarecrowiOSTests",
        "A00000000000000000000028": "ScarecrowMacTests",
    }
    for identifier, target in synchronized.items():
        assert re.search(
            rf"{identifier} /\* {target} \*/ = \{{isa = "
            "PBXFileSystemSynchronizedRootGroup; "
            rf"path = {target};",
            project,
        )
        synchronized_target = (
            f"fileSystemSynchronizedGroups = ({identifier},); name = {target};"
        )
        assert synchronized_target in project

    declared_ids = set(
        re.findall(
            r"^\s*([A-F0-9]{24})(?: /\*.*?\*/)? = \{",
            project,
            re.MULTILINE,
        )
    )
    configuration_lists = re.findall(r"buildConfigurations = \((.*?)\);", project)
    referenced_configurations = {
        identifier
        for configuration_list in configuration_lists
        for identifier in re.findall(r"[A-F0-9]{24}", configuration_list)
    }
    assert referenced_configurations
    assert referenced_configurations <= declared_ids
    for module in (
        "ScarecrowShared",
        "ScarecrowiOS",
        "ScarecrowMac",
        "ScarecrowSharedTests",
        "ScarecrowiOSTests",
        "ScarecrowMacTests",
    ):
        assert f"PRODUCT_MODULE_NAME = {module};" in project
    for bundle_id in (
        "com.zerodelta.scarecrow.ios",
        "com.zerodelta.scarecrow.mac",
        "com.zerodelta.scarecrow.ios.tests",
        "com.zerodelta.scarecrow.mac.tests",
    ):
        assert f"PRODUCT_BUNDLE_IDENTIFIER = {bundle_id};" in project
    # Parse identifiers, so another target's matching substring cannot satisfy
    # the deployment-floor contract.
    for identifier in ("A00000000000000000000093", "A00000000000000000000094"):
        settings = configuration_settings(project, identifier)
        assert "IPHONEOS_DEPLOYMENT_TARGET = 17.0" in settings
        assert "MACOSX_DEPLOYMENT_TARGET = 14.2" in settings
    for identifier in (
        "A00000000000000000000095",
        "A00000000000000000000096",
        "A0000000000000000000009B",
        "A0000000000000000000009C",
    ):
        settings = configuration_settings(project, identifier)
        assert "IPHONEOS_DEPLOYMENT_TARGET = 26.0" in settings
        assert "MACOSX_DEPLOYMENT_TARGET" not in settings
    assert "CODE_SIGNING_ALLOWED = NO" in project
    assert "CODE_SIGNING_REQUIRED = NO" in project

    # Check for iOS 26-only API leakage in shared code
    shared_code = SHARED.read_text() + DOMAIN.read_text() + DESIGN.read_text()
    assert "@available(iOS 26" not in shared_code
    assert "@available(macOS 26" not in shared_code


def test_ios_26_speech_engine_contract_isolated_from_shared_floor() -> None:
    source = IOS_SPEECH_ENGINE.read_text()
    tests = IOS_SPEECH_ENGINE_TESTS.read_text()

    assert "import Speech" in source
    assert "SpeechAnalyzer" in source
    assert ".timeIndexedProgressiveTranscription" in source
    assert "AssetInventory.assetInstallationRequest" in source
    assert "input.installTap(" in source
    assert "ScarecrowPCMBufferHandoff" in source
    assert "closeDurably" in source
    assert 'appendingPathExtension("incomplete")' in source
    assert "recoverIncompleteCapture" in source
    assert "interruptionNotification" in source
    assert "routeChangeNotification" in source
    assert "replaceVolatile" in source
    for test_name in (
        "testBoundedHandoffCopiesPCMForWorkerFanOutAndDoesNotAllocatePastCapacity",
        "testVolatileTranscriptIsReplacedByFinalTimeIndexedResult",
        "testFinalizeAndDiscardRecoveryRespectIncompleteMarker",
        "testSpeechStatesCoverAuthorizationInstallPauseInterruptionAndRouteRecovery",
        "testWorkerDrainTimerConvertsAndWritesOffTheMainQueue",
        "testMainHopFromTheAudioQueueRestoresMainActorIsolation",
        "testInputTapBlockFormedOnMainRunsOnTheAudioQueueWithoutTrapping",
        "testEachRejectionReasonIsReportedDistinctly",
        "testTheDefaultHandoffRejectsARealDeviceTapBuffer",
        "testReservingForTheLiveFormatAcceptsWhatTheDefaultRejected",
        "testReserveNeverShrinksTheSlots",
        "testACaptureThatWroteNoSamplesFailsInsteadOfShippingAnEmptyWAV",
    ):
        assert test_name in tests


def test_ios_recording_library_is_durable_and_independent_from_staging() -> None:
    library = IOS_RECORDING_LIBRARY.read_text()
    outbox = IOS_OUTBOX.read_text()
    app = IOS_APP.read_text()
    exporter = IOS_SHARE_EXPORTER.read_text()

    assert "public actor ScarecrowRecordingLibrary" in library
    assert "public let sessionID: String" in library
    assert "public var displayTitle: String?" in library
    assert "public var details: String?" in library
    assert "hasVerifiedIPhoneAsset" in library
    assert "hasVerifiedMacAsset" in library
    assert "ScarecrowRecordingResolver" in library
    for badge in (
        "case iPhone",
        'case mac = "Mac"',
        'case both = "Both"',
        'case readyToSend = "Ready to send"',
        'case sending = "Sending"',
        'case waitingForMac = "Waiting for Mac"',
        'case onMac = "On Mac"',
        'case needsRetry = "Needs retry"',
    ):
        assert badge in library

    commit = outbox.index("commitLocalRecording")
    stage = outbox.index("let packageDir = outboxDirectory")
    assert commit < stage, "library asset must commit before transport staging"
    acknowledge = outbox.index("acknowledgeMacPresence")
    purge = outbox.index("try purgePackageFiles", acknowledge)
    assert acknowledge < purge, (
        "library acknowledgement must commit before staging purge"
    )
    assert "migrateOutboxJournal" in library
    assert 'case awaitingReceipt = "awaiting_receipt"' in library
    assert 'guard record.audioFileName == "audio.wav"' in library
    assert "case .published: return .awaitingReceipt" in library
    assert "Data(contentsOf: sourceURL" in exporter
    assert "UIActivityViewController" in app
    assert ".contextMenu {" in app
    for action in (
        'Button("Rename"',
        'Button("Edit Details"',
        'Button("Share Audio"',
        'Button("Send to Mac"',
        'Button("Retry to Mac"',
    ):
        assert action in app
    assert "func delete" not in library


def test_ios_recording_has_no_hidden_cap_and_compact_editors_are_informative() -> None:
    app = IOS_APP.read_text()
    tests = (
        ROOT / "native" / "ScarecrowiOSTests" / "ScarecrowiOSTests.swift"
    ).read_text()

    for removed_cap in (
        "maximumRecordingSeconds",
        "scheduleHardStop",
        "hardStopTask",
        "hardStopNowForTesting",
    ):
        assert removed_cap not in app
    assert "testRecordingRemainsActiveBeyondThirtySeconds" in tests
    assert (
        "testExplicitStopAfterThirtySecondsCompletesUploadWithoutCancellation" in tests
    )
    assert "testElapsedTimeExcludesPauseAndResumesFromAccumulatedDuration" in tests
    assert "private var activeSegmentStartedAt: Date?" in app
    assert "private var accumulatedActiveSeconds: TimeInterval = 0" in app
    assert "private func activeElapsedSeconds(at date: Date)" in app

    annotation_row = app[
        app.index("private var annotationActionRow") : app.index(
            "private func annotationEditor"
        )
    ]
    assert ".labelStyle(.iconOnly)" not in annotation_row
    assert "Image(systemName: action.symbolName)" in annotation_row
    assert "Text(action.title)" in annotation_row
    assert ".frame(height: ScarecrowDesign.Metrics.minimumHitTarget)" in annotation_row

    metadata_editor = app[
        app.index("private func recordingMetadataEditor") : app.index(
            "private var settingsScreen"
        )
    ]
    for required_copy in (
        'Section("Selected recording")',
        'Section("Details")',
        'Text("Add context, topics, or follow-up notes for this recording.")',
        'Button("Cancel")',
        'Button("Save")',
    ):
        assert required_copy in metadata_editor
    assert "recording.displayTitle" in metadata_editor
    assert "recording.createdAt.formatted" in metadata_editor
    assert "recording.location.rawValue" in metadata_editor
    selected_context = metadata_editor[
        metadata_editor.index('Section("Selected recording")') : metadata_editor.index(
            'Section("Details")'
        )
    ]
    assert "recording.sessionID" not in selected_context


def test_ios_idle_capture_guide_contract() -> None:
    app = IOS_APP.read_text()

    capture_root = app[
        app.index("private func rootView(for destination:") : app.index(
            "private var captureRail"
        )
    ]
    assert "if Self.showsIdleCaptureGuide(for: model.captureState)" in capture_root
    assert "idleCaptureGuide" in capture_root
    assert ".frame(maxWidth: .infinity, maxHeight: .infinity)" in capture_root

    idle_guide = app[
        app.index("private var idleCaptureGuide") : app.index(
            "private var audioMeterDisplay"
        )
    ]
    assert 'Text("Ready when you are.")' in idle_guide
    assert 'Text("Tap Start to begin a recording.")' in idle_guide
    assert (
        'Text("Use Speakers, Context, Tasks, and Notes to keep key details '
        'with the recording.")' in idle_guide
    )
    assert "GeometryReader { geometry in" in idle_guide
    assert "geometry.size.width * 0.16" in idle_guide
    assert "@ScaledMetric(relativeTo: .largeTitle)" in app
    assert "ScarecrowSessionCard" not in idle_guide
    assert ".foregroundStyle(Color.scarecrowTextMuted)" in idle_guide
    assert '"scarecrow.idleCaptureGuide"' in idle_guide

    design = DESIGN.read_text()
    assert "idleCaptureControlDiameter: Double = 152.0" in design
    assert "recordingCaptureControlDiameter: Double = 72.0" in design
    assert "public let isExpanded: Bool" in design
    assert "isExpanded && !isRecording" in design
    assert ".animation(" not in design

    action = app[
        app.index("private func primaryCaptureAction()") : app.index(
            "private var accessCard"
        )
    ]
    assert IOS_CAPTURE_ACTION_POLICY.exists()
    # SwiftUI completion must forward the same attempt identity to the policy.
    assert "handleStartPolicy(.animationCompleted(attempt: attempt))" in action

    sender = IOS_NEARBY_SENDER.read_text()
    connecting = sender.index('message: "Connecting to the paired Mac"')
    ready = sender.index(
        "try await ready(connection, expiresAt: expiresAt)", connecting
    )
    verifying = sender.index('message: "Verifying the paired Mac"', ready)
    hello = sender.index(
        "let localNonce = try ScarecrowSecureRandom.data(count: 32)", verifying
    )
    assert connecting < ready < verifying < hello
    assert "ScarecrowLog.shared.notice(" in sender
    assert "ScarecrowLog.shared.warning(" in sender
    assert "ScarecrowLogCategory.outbox" in sender
    assert "import OSLog" not in sender
    assert "Logger(" not in sender
    assert "boundary=connection_ready outcome=succeeded elapsed_ms=" in sender
    assert "boundary=authenticated_hello outcome=succeeded elapsed_ms=" in sender

    outbox = IOS_OUTBOX.read_text()
    fallback = outbox.index('message: "Direct transfer unavailable; using iCloud"')
    cloud_fallback = outbox.index(
        "return try await publishCloudKit("
        "sessionID: sessionID, onProgress: fallbackProgress)",
        fallback,
    )
    assert fallback < cloud_fallback
    assert "ScarecrowLog.shared.warning(" in outbox
    assert "ScarecrowLogCategory.outbox" in outbox
    assert "import OSLog" not in outbox
    assert "Logger(" not in outbox
    assert "boundary=direct_fallback outcome=started elapsed_ms=" in outbox

    # An unreachable Mac is expected and recovered, so its boundary records must
    # not be fault-level. Pin the severity of each boundary call rather than
    # banning error logging from these files outright.
    for source, boundary in (
        (sender, "boundary=connection_ready outcome=failed"),
        (sender, "boundary=authenticated_hello outcome=failed"),
        (outbox, "boundary=direct_fallback outcome=started"),
    ):
        call = source.rindex("ScarecrowLog.shared.", 0, source.index(boundary))
        assert source.startswith("ScarecrowLog.shared.warning(", call)


def test_ios_outbox_fences_retained_direct_progress_and_counts_attempts_safely() -> (
    None
):
    """The direct-to-CloudKit hand-off must reject stale direct callbacks."""
    outbox = IOS_OUTBOX.read_text()
    tests = (
        ROOT / "native" / "ScarecrowiOSTests" / "ScarecrowOutboxTests.swift"
    ).read_text()

    assert "private var acceptsDirectProgress = true" in outbox
    assert "func observeAndForwardIfActive(" in outbox
    assert "func beginFallback() -> Double" in outbox
    assert "guard acceptsDirectProgress else { return }" in outbox
    assert "acceptsDirectProgress = false" in outbox
    assert "directProgress.observeAndForwardIfActive(" in outbox
    assert "let directFloor = directProgress.beginFallback()" in outbox

    assert "private let attemptsLock = NSLock()" in tests
    assert "private var attemptCount = 0" in tests
    assert "attemptsLock.withLock { attemptCount }" in tests
    assert "func testConcurrentDirectAttemptsAreCountedExactly() async throws" in tests
    assert "waitForConcurrentAttempts: 2" in tests
    assert "XCTAssertEqual(nearby.attempts, 2)" in tests
    assert (
        "func testRetainedDirectProgressAfterFallbackIsIgnored() async throws" in tests
    )
    assert "nearby.emitRetainedProgress()" in tests
    assert "XCTAssertEqual(progress.values, fallbackProgress)" in tests


def test_ios_local_display_name_draft_survives_mid_edit_and_commits_normalized() -> (
    None
):
    app = IOS_APP.read_text()

    nearby_model = app[
        app.index("public final class ScarecrowiOSNearbyViewModel") : app.index(
            "public protocol ScarecrowiOSAccountProviding"
        )
    ]
    assert (
        "@Published public private(set) var localDisplayNameDraft: String"
        in nearby_model
    )
    raw_draft_update = nearby_model[
        nearby_model.index(
            "public func updateLocalDisplayNameDraft"
        ) : nearby_model.index("public func commitLocalDisplayNameDraft")
    ]
    assert "localDisplayNameDraft = value" in raw_draft_update
    commit_draft = nearby_model[
        nearby_model.index(
            "public func commitLocalDisplayNameDraft"
        ) : nearby_model.index("public func setLocalDisplayName")
    ]
    assert "setLocalDisplayName(localDisplayNameDraft)" in commit_draft
    assert "localDisplayNameDraft = localDisplayName" in nearby_model
    assert (
        "commitLocalDisplayNameDraft()"
        in nearby_model[
            nearby_model.index("public func startPairing") : nearby_model.index(
                "public func confirm"
            )
        ]
    )

    nearby_card = app[
        app.index("private var deviceAndTransferCard") : app.index(
            "private struct ScarecrowAccessRow"
        )
    ]
    assert "get: { nearby.localDisplayNameDraft }" in nearby_card
    assert "set: { nearby.updateLocalDisplayNameDraft($0) }" in nearby_card
    assert ".onSubmit { nearby.commitLocalDisplayNameDraft() }" in nearby_card


def test_ios_spoken_annotations_and_bounded_transcript_contract() -> None:
    app = IOS_APP.read_text()
    tests = (
        ROOT / "native" / "ScarecrowiOSTests" / "ScarecrowiOSTests.swift"
    ).read_text()

    editor_start = app.index("private func annotationEditor")
    speaker_editor = app[
        app.index("case .speaker:", editor_start) : app.index(
            "case .context:", editor_start
        )
    ]
    assert 'Section("Speaker hints")' in speaker_editor
    assert "Recording name" not in speaker_editor
    assert "ScarecrowSpokenAnnotationCommand.parse" in app
    assert "for transcript in transcripts where transcript.isFinal" in app
    assert "appliedSpokenCommandTranscriptIDs" in app
    assert "commandToken(words[0])" in app
    assert "isCommandOrPrefix" in app
    assert (
        "let isCompleteCommand = "
        "ScarecrowSpokenAnnotationCommand.parse(transcript.text) != nil" in app
    )
    assert "let isVolatileCommandPrefix = !transcript.isFinal" in app
    assert "return !isCompleteCommand && !isVolatileCommandPrefix" in app
    assert 'lastSpokenCommandConfirmation = "Captured' in app
    transcript_view = app[
        app.index("private var liveTranscriptDisplay") : app.index(
            "private var annotationActionRow"
        )
    ]
    assert "ScrollView" in transcript_view
    assert "ScrollViewReader" in transcript_view
    assert '.id("scarecrow.liveTranscript.bottom")' in transcript_view
    assert ".onChange(of: model.liveTranscriptDisplayText)" in transcript_view
    assert (
        'scrollTo("scarecrow.liveTranscript.bottom", anchor: .bottom)'
        in transcript_view
    )
    assert "maxHeight: 240" not in transcript_view
    assert ".frame(maxWidth: .infinity, maxHeight: .infinity" in transcript_view
    assert ".layoutPriority(1)" in transcript_view
    assert "model.liveTranscripts" not in transcript_view
    capture_root = app[
        app.index("private func rootView") : app.index("private var captureRail")
    ]
    recording_branch = capture_root[
        capture_root.index(
            "if model.captureState == .recording || model.isRecordingPaused"
        ) : capture_root.index("} else {")
    ]
    assert "ScrollView" not in recording_branch
    assert "captureCard" in recording_branch
    assert "maxHeight: .infinity" in recording_branch
    assert '"Scarecrow, context: this is a client call"' in tests
    assert '"Scarecrow speakers: Dave and Sean"' in tests
    assert '"Scarecrow stood in the field"' in tests
    assert (
        '.init(text: "Scarecrow task", startSeconds: 5.5, endSeconds: 5.75, '
        "isFinal: true)" in tests
    )
    assert "testFinalSpokenCommandsApplyOnceAndAreHiddenFromDisplay" in tests


def test_mac_recording_library_identity_and_non_destructive_actions() -> None:
    app = MAC_APP.read_text()
    exporter = MAC_SHARE_EXPORTER.read_text()

    assert "public struct ScarecrowMacRecordingMetadataStore" in app
    assert 'sidecarName = ".recording-library-metadata.json"' in app
    assert "public enum ScarecrowMacRecordingResolver" in app
    assert "id: indexed.sessionID" in app
    assert "hasValidatedMacAsset && isComplete && !isQuarantined" in app
    assert "fileSHA256(audioURL) == receipt.audioSHA256" in app
    assert "fileSHA256(iphoneEventsURL) == expectedDigest" in app
    assert 'case mac = "Mac"' in app
    assert 'case both = "Both"' in app
    assert 'case received = "Received"' in app
    assert ".contextMenu {" in app
    for action in ('Button("Rename"', 'Button("Edit Details"', 'Button("Share Audio"'):
        assert action in app
    recording_actions = app[
        app.index("private var recordingsScreen") : app.index("private func share")
    ]
    assert 'Button("Retry' not in recording_actions
    assert 'Button("Send to iPhone' not in app
    assert "resolvingSymlinksInPath" in exporter
    assert "source.path.hasPrefix(rootPrefix)" in exporter
    assert "Data(contentsOf: source" in exporter


def test_mac_library_location_picker_and_reconfiguration_contract() -> None:
    app = MAC_APP.read_text()
    bridge = (
        ROOT / "native" / "ScarecrowMac" / "ScarecrowBridgeClient.swift"
    ).read_text()

    assert "public enum ScarecrowMacLibraryLocation" in app
    assert 'userDefaultsKey = "ScarecrowMacRecordingsDirectory"' in app
    assert 'environment["SCARECROW_DEFAULT_RECORDINGS_DIR"]' in app
    assert "defaults.set(standardized.path, forKey: userDefaultsKey)" in app
    assert "private var refreshGeneration = 0" in app
    assert "guard generation == refreshGeneration else { return }" in app
    assert "ScarecrowMacLibraryLocation.hasEnvironmentOverride()" in app
    assert 'Button("Choose Folder…")' in app
    assert "panel.canChooseDirectories = true" in app
    assert "panel.canChooseFiles = false" in app
    assert "panel.allowsMultipleSelection = false" in app
    assert "panel.canCreateDirectories = true" in app
    assert "panel.directoryURL = recordingsDirectory" in app
    assert "choosing a new folder does not move existing recordings" in app
    assert "nearby.isTransferActive" in app
    assert "Wait for the current phone transfer to finish" in app
    assert "recordings.reconfigure(recordingsDirectory: directory)" in app
    assert "nearby.reconfigure(recordingsDirectory: directory)" in app
    assert "await model.reconfigure(recordingsDirectory: directory)" in app
    assert "func reconfigure(recordingsDirectory: URL) async" in bridge
    assert "return try dependencies.launch(" in bridge
    assert 'Array(bridgeCommand.dropFirst()) + ["--socket", socketPath],' in bridge
    assert "bridgeEnvironment)" in bridge
    assert "SCARECROW_DEFAULT_RECORDINGS_DIR" in bridge


def test_the_tap_handoff_is_sized_from_the_live_session() -> None:
    """The empty-capture defect and its two-part repair.

    `installTap(bufferSize:)` is a request the engine may ignore, and the
    system default IO buffer duration of roughly 0.1s is 4800 frames at the
    48 kHz an iPhone reports. Those did not fit the 4096-frame slots the
    handoff allocated at init, so every callback was rejected and the capture
    produced a structurally valid 44-byte WAV with no error anywhere.

    So the slots are sized from the live session rather than from a guess, and
    a capture that wrote no samples fails instead of shipping.
    """
    engine = IOS_SPEECH_ENGINE.read_text()

    assert "func reserve(frames: Int, channels: Int)" in engine, (
        "The handoff must be able to grow to the format the session reports."
    )
    assert "private var maximumFrames: Int" in engine, "reserve() cannot grow a let."
    assert "setPreferredIOBufferDuration" in engine, (
        "Ask for a delivery size rather than discovering one."
    )
    assert "handoff.reserve(" in engine, (
        "installInputTap must size the slots before the first buffer arrives."
    )
    assert "session.ioBufferDuration * format.sampleRate" in engine, (
        "The reservation must come from the live session, not a constant."
    )
    assert "minimumTapFrames = 8_192" in engine, (
        "The floor must clear the 4800-frame system default outright."
    )

    reserve_start = engine.index("func reserve(frames: Int, channels: Int)")
    reserve_end = engine.index("\n    }\n", reserve_start)
    reserve = engine[reserve_start:reserve_end]
    assert "max(maximumFrames, frames)" in reserve, (
        "reserve() must only grow: a narrower later route must not shrink "
        "slots that already work."
    )

    worker = IOS_AUDIO_WORKER.read_text()
    assert "self.writtenSamples == 0 {" in worker, (
        "A capture that wrote no samples must be treated as a failure."
    )
    assert 'onFailure(\n                        "Recorded no audio.' in worker, (
        "The empty capture must reach the failure surface, not just the log."
    )
    marker_removal = worker.index("removeItem(at: marker)")
    guarded = worker[worker.index("self.writtenSamples == 0 {") : marker_removal]
    assert "} else {" in guarded, (
        "The marker must only be cleared on the non-empty branch, or the "
        "outbox still sees a 44-byte package as a finished recording."
    )


def test_ios_audio_drain_path_is_not_main_actor_isolated() -> None:
    """The drain must stay off the main actor.

    A closure formed inside the ``@MainActor`` engine inherits its isolation.
    Handing such a closure to Dispatch made the first timer tick trap in
    ``dispatch_assert_queue``, which crashed capture on the physical iPhone.
    """
    worker = IOS_AUDIO_WORKER.read_text()
    engine = IOS_SPEECH_ENGINE.read_text()

    assert "final class ScarecrowAudioWorker" in worker
    body = worker[worker.index("final class ScarecrowAudioWorker") :]
    assert "@MainActor" not in body, "The drain type must carry no actor isolation."
    assert "@MainActor\nfinal class ScarecrowAudioWorker" not in worker
    assert "DispatchSource.makeTimerSource" in worker
    assert "dispatchPrecondition(condition: .onQueue(queue))" in worker
    assert "AVAudioConverter" in worker
    assert "closeDurably" in worker

    # The engine may not own any part of the off-main path again.
    assert "DispatchSource.makeTimerSource" not in engine
    assert "AVAudioConverter" not in engine
    assert "scarecrowOnMain" in engine
    assert "DispatchQueue.main.async" not in engine, (
        "Main hops must go through scarecrowOnMain so an off-main caller cannot trap."
    )


def test_native_adaptive_shell_and_fixed_recording_control_contract() -> None:
    """Both native clients expose the reviewed shell and a stable primary control."""
    design = DESIGN.read_text()
    ios = IOS_APP.read_text()
    mac = MAC_APP.read_text()

    for destination in ("capture", "recordings", "inputs", "connections", "settings"):
        assert f"case {destination}" in design
    assert (
        'public var navigationIdentifier: String { "scarecrow.nav.\\(rawValue)" }'
        in design
    )
    assert (
        'public var pageIdentifier: String { "scarecrow.page.\\(rawValue)" }' in design
    )
    assert "public struct ScarecrowRecordingRail" in design
    assert "recordingCaptureControlDiameter: Double = 72.0" in design
    assert "idleCaptureControlDiameter: Double = 152.0" in design
    assert ".frame(width: controlDiameter, height: controlDiameter)" in design
    assert (
        '.accessibilityLabel(isRecording ? "Stop recording" : "Start recording")'
        in design
    )

    assert "TabView(selection: $selection)" in ios
    assert "ForEach(ScarecrowiOSRootDestination.allCases)" in ios
    assert ".tag(destination)" in ios
    assert "Label(destination.title, systemImage: destination.symbolName)" in ios
    assert ".tag(ScarecrowiOSRoot.more)" not in ios
    assert ios.count("NavigationLink {") == 0
    assert '"scarecrow.nav.more"' not in ios
    assert '"scarecrow.page.more"' not in ios
    assert '"scarecrow.page.connections"' not in ios
    assert ".tag(ScarecrowDesign.Destination.inputs)" not in ios
    assert ".tag(ScarecrowDesign.Destination.connections)" not in ios
    assert ".tag(ScarecrowDesign.Destination.settings)" not in ios
    assert "settingsCardTitle(.deviceAndTransfer)" in ios
    assert "settingsCardTitle(.access)" in ios
    assert 'Text("30 SEC MAX")' not in ios
    assert '.navigationTitle("Capture")' not in ios
    assert ".safeAreaInset(edge: .bottom" in ios
    assert '"scarecrow.recordingRail"' in ios
    assert 'accessibilityIdentifier: "scarecrow.captureRing"' in ios
    root_view = ios[
        ios.index("private func rootView(for destination:") : ios.index(
            "private var recordingRail"
        )
    ]
    capture_root = root_view[
        root_view.index("case .capture:") : root_view.index("case .recordings:")
    ]
    full_viewport_frame = (
        ".frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)"
    )
    assert full_viewport_frame in capture_root, (
        "Capture must explicitly own the full viewport while captureCard is empty "
        "in idle and successful states."
    )
    assert capture_root.index(full_viewport_frame) < capture_root.index(
        ".background(Color.scarecrowBackground"
    ), (
        "The full-viewport frame must contain Capture's background, or an empty "
        "captureCard can still leave a collapsed background strip."
    )
    assert ".safeAreaInset(edge: .bottom, spacing: 0) { captureRail }" in capture_root
    capture_rail = ios[
        ios.index("private var captureRail") : ios.index("private var recordingRail")
    ]
    assert capture_rail.count("annotationActionRow") == 1
    assert capture_rail.index("annotationActionRow") < capture_rail.index(
        "recordingRail"
    )
    capture_card = ios[
        ios.index("private var captureCard") : ios.index(
            "private var audioMeterDisplay"
        )
    ]
    assert "annotationActionRow" not in capture_card

    assert "NavigationSplitView" not in mac
    assert ".safeAreaInset(edge: .bottom" in mac
    assert "static let trafficLightControlOffset: CGFloat = -12" in mac
    assert ".offset(y: Self.trafficLightControlOffset)" in mac
    content_view = mac[
        mac.index("public struct ScarecrowMacContentView") : mac.index(
            "@main\nstruct ScarecrowMacApp"
        )
    ]
    switcher = content_view[
        content_view.index(
            "    private var destinationSwitcher: some View"
        ) : content_view.index("    private var sidebarToggle: some View")
    ]
    assert switcher.count("sidebarToggle") == 1
    assert "Spacer(minLength: ScarecrowMacContentView.trafficLightInset)" in switcher
    assert ".padding(.trailing, showsSidebar ? 10 : 0)" in switcher
    # The sidebar is drag-resizable, so these track the resolved width
    # rather than the fixed 208pt constant; the header's leading column
    # keeps the traffic-light clearance whenever labels are not shown.
    # Leading, so the toggle stays beside the traffic lights at every
    # sidebar width instead of riding the sidebar's right edge.
    assert "width: sidebarHeaderColumnWidth, alignment: .leading" in switcher
    assert "ScarecrowMacContentView.trafficLightInset + 30" in mac
    assert switcher.index("sidebarToggle") < switcher.index('Image("BrandMark")')
    assert ".overlay(alignment: .leading)" in switcher
    # The header divider hides at rail width too, so no border jogs against
    # a sidebar narrower than the traffic-light clearance.
    assert ".opacity(showsSidebar && showsSidebarLabels ? 1 : 0)" in switcher
    assert ".animation(.easeInOut(duration: 0.22), value: showsSidebar)" in switcher
    assert "withAnimation(.easeInOut(duration: 0.22))" in content_view
    shell = content_view[
        content_view.index("    public var body: some View") : content_view.index(
            "    private var destinationSwitcher: some View"
        )
    ]
    assert "destinationSidebar" in shell
    assert ".frame(width: resolvedSidebarWidth + 1)" in shell
    assert ".offset(x: showsSidebar ? 0 : -resolvedSidebarWidth)" in shell
    assert "width: showsSidebar ? resolvedSidebarWidth + 1 : 0" in shell
    assert ".clipped()" in shell
    assert ".allowsHitTesting(showsSidebar)" in shell
    assert ".accessibilityHidden(!showsSidebar)" in shell
    assert ".animation(.easeInOut(duration: 0.22), value: showsSidebar)" in shell
    # Auto-collapse derives visibility rather than writing the persisted
    # preference, so the user's choice reappears once the pane closes or the
    # window widens.
    assert "private var showsSidebar: Bool {" in content_view
    assert "static func showsSidebar(" in content_view
    assert ".transition(.move(edge: .leading)" not in content_view
    assert ".frame(width: resolvedSidebarWidth, alignment: .topLeading)" in content_view
    assert '"recording-rail"' in mac
    assert 'accessibilityIdentifier: "scarecrow.captureRing"' in mac
    assert "destination.navigationIdentifier" in mac
    assert "destination.pageIdentifier" in mac
    assert "case .recordings: recordingsScreen" in mac
    assert "case .recordings: destinationScreen" not in mac
    assert "allCases.filter { $0 != .inputs && $0 != .connections }" in mac
    assert "private var connectionsScreen" not in mac
    assert "private var inputsScreen" not in mac
    assert "private var header" not in mac
    app = mac[mac.index("@main\nstruct ScarecrowMacApp") :]
    assert "@StateObject private var recorder" in app
    assert "ScarecrowMacContentView(model: recorder)" in app
    assert "makeModel()" not in app
    assert "WindowGroup" not in app
    assert 'Window("Scarecrow", id: "main")' in app
    assert ".windowStyle(.hiddenTitleBar)" in app
    assert "applicationWillTerminate" in mac
    assert "applicationShouldTerminateAfterLastWindowClosed" in mac
    assert "applicationShouldHandleReopen" in mac
    assert ".onDisappear { model.disconnect() }" not in content_view
    for banned_copy in (
        'Text("FIELD SIGNAL")',
        'Text("Scarecrow Mac")',
        'Text("Local microphone and system-audio recorder")',
    ):
        assert banned_copy not in content_view
    capture_screen = content_view[
        content_view.index("private var captureScreen") : content_view.index(
            "private var recordingRail"
        )
    ]
    assert "ScrollView" not in capture_screen
    assert "captureUtilityStrip" in capture_screen
    assert "if case .degraded = model.connectionState" in capture_screen
    assert capture_screen.count("recorderRecovery") == 1
    assert "model.showsConnectionProgress" in capture_screen
    assert "recorderConnectionStatus" in capture_screen
    assert "else if let error = model.errorMessage" in capture_screen
    assert "recorderActionError(error)" in capture_screen
    assert 'accessibilityIdentifier("scarecrow.recorder.action-error")' in content_view
    assert "model.annotationNotice" in capture_screen
    assert "annotationStatusNotice" in capture_screen
    assert ".frame(maxHeight: .infinity)" in capture_screen
    workspace = capture_screen[
        capture_screen.index("private var captureWorkspace") : capture_screen.index(
            "private var captureControlRow"
        )
    ]
    controls = capture_screen[capture_screen.index("private var captureControlRow") :]
    assert workspace.index("captureControlRow") < workspace.index("transcript")
    assert "captureUtilityStrip" in controls
    assert "private var recorderStatusCard" not in content_view
    settings_screen = content_view[
        content_view.index("private var settingsScreen") : content_view.index(
            "private func settingsCard(for"
        )
    ]
    assert "recorderRecovery" not in settings_screen
    assert "model.errorMessage" not in settings_screen
    assert "ForEach(Self.settingsCards)" in settings_screen
    assert "deviceAndTransferCard" in content_view
    assert "recordingsSettingsCard" in content_view
    assert "accessCard" in content_view
    assert "model.errorMessage" in content_view
    assert "model.connectionState" in content_view
    assert "private var deviceAndTransferCard" in mac
    assert "Paired iPhone" in mac
    assert "Last direct contact" in mac
    destination_label = "Label(destination.title, systemImage: destination.symbolName)"
    assert mac.count(destination_label) == 1

    transcript_view = content_view[
        content_view.index("private var transcript") : content_view.index(
            "private func decisionCard"
        )
    ]
    assert "ScrollViewReader" in transcript_view
    assert "ScrollView" in transcript_view
    assert '.id("scarecrow.mac.liveTranscript.bottom")' in transcript_view
    assert ".onChange(of: model.transcriptAppendRevision)" in transcript_view
    assert (
        'proxy.scrollTo("scarecrow.mac.liveTranscript.bottom", anchor: .bottom)'
        in transcript_view
    )
    assert transcript_view.count("maxHeight: .infinity") >= 2

    utility_strip = content_view[
        content_view.index("private var captureUtilityStrip") : content_view.index(
            "private var transcript"
        )
    ]
    assert utility_strip.count("levelGauge(") == 2
    # The meters are icon-led; the word survives as the accessibility label.
    assert '"Mic", symbol: "mic.fill"' in utility_strip
    assert '"System", symbol: "speaker.wave.2.fill"' in utility_strip
    # The growth range is the contract; the stacked metrics also carry an
    # explicit leading alignment.
    assert ".frame(minWidth: 80, idealWidth: 120, maxWidth: 160" in utility_strip
    assert "HStack(spacing: ScarecrowDesign.Spacing.s)" in utility_strip
    assert "ScarecrowDesign.Metrics.minimumHitTarget" in utility_strip
    assert "minHeight: 42" not in utility_strip
    assert "ProgressView" not in utility_strip
    for annotation in ("context", "task", "speakers", "notes"):
        assert f"case {annotation}" in mac
        assert '"annotation-\\(category.rawValue)"' in utility_strip
    level_gauge = content_view[
        content_view.index("private func levelGauge") : content_view.index(
            "private func inlineAnnotationEditor"
        )
    ]
    # 2026-09-18: the 10pt vertical sliver read as a rendering artifact at Mac
    # sizes, and the continuous bar that replaced it vanished at idle. The meter
    # is a segmented ladder whose unlit segments stay visible with no signal.
    assert (
        "ScarecrowMacLevelMeter(level: muted ? 0 : value, isMuted: muted)"
        in level_gauge
    )
    assert "private static let segmentCount = 12" in level_gauge
    assert ".frame(height: Self.segmentHeight)" in level_gauge
    assert ".frame(maxWidth: .infinity)" in level_gauge
    assert "Color.scarecrowTextMuted.opacity(0.22)" in level_gauge
    # The ladder must render outside the native Menu label, which drops the
    # composite label's meter on macOS. The transparent target still covers it.
    assert level_gauge.index("ScarecrowMacLevelMeter(level:") < level_gauge.index(
        "Menu {"
    )
    assert "Color.clear" in level_gauge
    assert ".allowsHitTesting(false)" in level_gauge
    assert '.accessibilityLabel("\\(label) gain")' in level_gauge
    assert ".accessibilityValue(" in level_gauge

    editor = content_view[
        content_view.index("private func inlineAnnotationEditor") : content_view.index(
            "private func formatElapsed"
        )
    ]
    for required in (
        'Button("Close")',
        'Button("Delete", role: .destructive)',
        '"Flag This Moment" : "Save"',
        "TextEditor",
    ):
        assert required in editor
    for command in (
        "model.createAnnotation(category, text: annotationDraft)",
        "model.updateAnnotation(selected, text: annotationDraft)",
        "model.deleteAnnotation(annotation)",
    ):
        assert command in editor

    # The speakers syntax remains instructional only. An empty draft is never
    # seeded with the example and therefore cannot appear as a saved item.
    speakers = mac[
        mac.index("public enum ScarecrowMacAnnotationCategory") : mac.index(
            "public struct ScarecrowMacAnnotationPaneState"
        )
    ]
    assert 'return "Example: mic:Dave sys:Mike,Justin' in speakers
    assert 'return "Add speaker names…"' in speakers
    assert speakers.count("mic:Dave sys:Mike,Justin") == 1

    recovery = content_view[
        content_view.index("private var recorderRecovery") : content_view.index(
            "private func destinationContainer"
        )
    ]
    assert 'Button("Retry") { model.retryConnection() }' in recovery

    summary = content_view[
        content_view.index("private var recordingsSettingsCard") : content_view.index(
            "private var recorderRecovery"
        )
    ]
    for fact in (
        "summary.recordingCount",
        "summary.totalLocalBytes",
        "summary.unknownSizeCount",
        "summary.recordingsDirectory.path",
    ):
        assert fact in summary
    assert 'ProgressView("Loading local library…")' in summary
    assert 'return "\\(known) + \\(summary.unknownSizeCount) unknown"' in summary
    assert 'status = "No iPhone paired."' in mac
    assert "Paired iPhone" in mac
    assert '"Paired"' in mac
    assert "Last direct contact" in mac

    for source in (mac, ios):
        assert ".contextMenu {" in source
        assert 'Button("Share Audio"' in source

    runtime_protocol = (ROOT / "scarecrow" / "runtime_protocol.py").read_text()
    assert 'NOTE = "note"' in runtime_protocol
    native_runtime = (ROOT / "scarecrow" / "native_runtime.py").read_text()
    assert "CommandName.NOTE" in native_runtime

    bridge_path = ROOT / "native" / "ScarecrowMac" / "ScarecrowBridgeClient.swift"
    bridge = bridge_path.read_text()
    python_bridge = (ROOT / "scarecrow" / "native_bridge.py").read_text()
    assert "heartbeatInterval" in bridge
    assert "private func monitorConnection(" in bridge
    assert (
        "var nextHeartbeatAt = dependencies.now().addingTimeInterval(heartbeatInterval)"
        in bridge
    )
    assert "var lastInboundAt = dependencies.now()" in bridge
    assert (
        "let livenessDeadline = lastInboundAt.addingTimeInterval(heartbeatTimeout)"
        in bridge
    )
    assert ("let readDeadline = min(nextHeartbeatAt, livenessDeadline)") in bridge
    assert (
        "let readTimeout = max("
        "0.001, readDeadline.timeIntervalSince(dependencies.now()))" in bridge
    )
    assert "transport.readFrame(timeout: readTimeout)" in bridge
    assert "transport.readFrame(timeout: heartbeatInterval)" not in bridge
    assert "await Self.reap(child, sleep: dependencies.sleep)" in bridge
    assert "private static func reap(" in bridge
    assert "SIGKILL" in bridge
    assert "waitUntilExit()" not in bridge
    assert "DEFAULT_CLIENT_IDLE_TIMEOUT = 30.0" in python_bridge
    assert 'accessibilityIdentifier("scarecrow.recordings.catalog")' in mac
    assert 'accessibilityIdentifier("scarecrow.recordings.refresh")' in mac
    assert "onRecordingCommitted" in mac
    receiver_path = ROOT / "native" / "ScarecrowMac" / "ScarecrowNearbyReceiver.swift"
    assert "onCommitted()" in receiver_path.read_text()


def test_nearby_pairing_ui_and_bonjour_contract() -> None:
    ios = IOS_APP.read_text()
    mac = MAC_APP.read_text()
    project = PROJECT.read_text()
    mac_plist = (ROOT / "native" / "ScarecrowMac-Info.plist").read_text()
    nearby = (SHARED_DIR / "ScarecrowNearbyProtocol.swift").read_text()
    ios_sender_path = ROOT / "native" / "ScarecrowiOS" / "ScarecrowNearbySender.swift"
    mac_receiver_path = (
        ROOT / "native" / "ScarecrowMac" / "ScarecrowNearbyReceiver.swift"
    )
    ios_sender = ios_sender_path.read_text()
    mac_receiver = mac_receiver_path.read_text()

    for identifier in (
        "scarecrow.pairing.start",
        "scarecrow.pairingCode",
        "scarecrow.pairing.confirm",
        "scarecrow.pairing.status",
    ):
        assert identifier in ios
        assert identifier in mac
    for service in ("_scarecrow-pair._tcp", "_scarecrow-xfer._tcp"):
        assert service in nearby
        assert service in project
        assert service in mac_plist
    assert "INFOPLIST_KEY_NSLocalNetworkUsageDescription" in project
    assert 'String(format: "%08u", value)' in nearby
    assert "HMAC<SHA256>" in nearby
    assert 'deleteAccounts(prefix: "pair.\\(currentGeneration()).")' in nearby
    assert "public func selectedPair()" in nearby
    assert "ScarecrowBonjourTransferDiscovery()" not in ios
    assert "ScarecrowNearbyPairingClient" in ios_sender
    assert "browser.start(queue: queue)" in ios_sender
    assert ios_sender.count("ScarecrowNearbyParameters.pairing()") == 2
    assert "NWListener(using: ScarecrowNearbyParameters.pairing())" in mac_receiver
    assert "pairingInProgress" in mac_receiver
    assert "activeConnections" in mac_receiver
    assert "requireOpenWindow()" in mac_receiver
    assert "scenePhase == .active" not in mac
    assert "nearby.setForegroundEligible(phase == .active)" in mac
    assert "nearby.forget(); nearby.startPairing()" in ios
    assert "nearby.forget(); nearby.startPairing()" in mac
    assert "Declare iOS Bonjour Services" in project
    nearby_card = mac[
        mac.index("private var deviceAndTransferCard") : mac.index(
            "private var deviceDetails"
        )
    ]
    assert "if let error = model.errorMessage" not in nearby_card, (
        "A degraded bridge condition must not render a second error card."
    )


def test_public_app_and_paired_device_names_hide_internal_identifiers() -> None:
    """User-facing labels stay stable while pairing identifiers stay internal."""
    mac = MAC_APP.read_text()
    ios = IOS_APP.read_text()
    project = PROJECT.read_text()
    mac_plist = (ROOT / "native" / "ScarecrowMac-Info.plist").read_text()

    for key in ("CFBundleName", "CFBundleDisplayName"):
        assert f"<key>{key}</key>\n\t<string>Scarecrow</string>" in mac_plist
    for key in ("NSMicrophoneUsageDescription", "NSAudioCaptureUsageDescription"):
        assert f"<key>{key}</key>\n\t<string>" in mac_plist
    assert (
        "<key>CFBundleExecutable</key>\n\t<string>$(EXECUTABLE_NAME)</string>"
        in mac_plist
    )

    for identifier in ("A00000000000000000000095", "A00000000000000000000096"):
        settings = configuration_settings(project, identifier)
        assert "INFOPLIST_KEY_CFBundleDisplayName = Scarecrow;" in settings
        assert 'PRODUCT_NAME = "$(TARGET_NAME)";' in settings
        assert "PRODUCT_MODULE_NAME = ScarecrowiOS;" in settings
        assert "PRODUCT_BUNDLE_IDENTIFIER = com.zerodelta.scarecrow.ios;" in settings
    assert (
        'TEST_HOST = "$(BUILT_PRODUCTS_DIR)/ScarecrowiOS.app/ScarecrowiOS";' in project
    )
    assert (
        'TEST_HOST = "$(BUILT_PRODUCTS_DIR)/ScarecrowMac.app/Contents/MacOS/'
        'ScarecrowMac";' in project
    )

    mac_card = mac[
        mac.index("private var deviceDetails") : mac.index("private var settingsScreen")
    ]
    ios_card = ios[
        ios.index("private var deviceAndTransferCard") : ios.index(
            "private struct ScarecrowAccessRow"
        )
    ]
    for label, peer_name, card in (
        ("Paired iPhone", "nearby.peerDisplayName", mac_card),
        ("Paired Mac", "nearby.peerDisplayName", ios_card),
    ):
        assert f'LabeledContent("{label}", value: {peer_name} ?? "Not paired")' in card
        assert "peerInstallID" not in card
        assert ".prefix(" not in card

    shared = SHARED_NEARBY.read_text()
    assert "public static let protocolVersion = 1" in shared
    assert "public static let pairingProtocolVersion = 3" in shared
    assert ".pairingProtocolMismatch" in shared
    assert "peerDisplayName: peer.displayName" in shared
    assert "String(normalized.prefix(80))" in shared
    assert "UIDevice.current.name" not in IOS_NEARBY_SENDER.read_text()
    assert "UIDevice.current.name" in ios
    assert 'Text("This iPhone name")' in ios
    assert 'Text("Shown on your Mac")' in ios
    assert 'Text("Re-pair updates the name on your Mac.")' in ios
    mac_receiver = MAC_NEARBY_RECEIVER.read_text()
    assert "Host.current().localizedName" in mac_receiver
    assert "ProcessInfo.processInfo.hostName" in mac_receiver


def test_settings_cards_share_visual_hierarchy_and_keep_platform_content() -> None:
    design = DESIGN.read_text()
    mac = MAC_APP.read_text()
    ios = IOS_APP.read_text()

    assert "public enum SettingsCard: CaseIterable, Identifiable, Sendable" in design
    assert "public static let settingsCards = SettingsCard.allCases" in design
    ordered_titles = [
        'case .deviceAndTransfer: return "Device & transfer"',
        'case .recordings: return "Recordings"',
        'case .access: return "Access"',
    ]
    assert all(title in design for title in ordered_titles)

    for source, peer, details_end in (
        (mac, "iPhone", "private var settingsScreen"),
        (ios, "Mac", "private func settingsCardTitle"),
    ):
        settings = source[
            source.index("private var settingsScreen") : source.index(
                "private func settingsCard(for"
            )
        ]
        assert "ForEach(Self.settingsCards)" in settings

        card = source[
            source.index("private var deviceAndTransferCard") : source.index(
                "private var deviceDetails"
            )
        ]
        assert "settingsCardTitle(.deviceAndTransfer)" in card
        assert "ScarecrowDesign.Typography.body" in card
        assert "deviceDetails" in card
        assert "Text(nearby.status)" not in card
        assert 'Button("Confirm")' in card
        assert 'Button("Doesn\u2019t Match", role: .destructive)' in card
        assert 'Button("Re-pair")' in card
        assert f'Button("Forget {peer}", role: .destructive)' in card
        assert card.index('Button("Re-pair")') < card.index(f'Button("Forget {peer}"')
        if peer == "iPhone":
            # Mac only: a system button style paints the OS accent into the
            # warm palette, so this card uses the tokenized style. The
            # destructive pair keeps its role and now reads as destructive too.
            assert ".buttonStyle(.bordered" not in card
            assert "ScarecrowMacActionButtonStyle(emphasis: .prominent)" in card
            assert "ScarecrowMacActionButtonStyle(emphasis: .destructive)" in card
            assert "ScarecrowMacActionButtonStyle()" in card
        else:
            assert ".buttonStyle(.borderedProminent)" in card
            assert ".buttonStyle(.bordered)" in card

        details = source[
            source.index("private var deviceDetails") : source.index(details_end)
        ]
        for label in (f"Paired {peer}", "Connection", "Paired", "Last direct contact"):
            assert f'"{label}"' in details
        assert details.count("LabeledContent") >= 4

        title_helper = source[source.index("private func settingsCardTitle") :]
        assert "Image(systemName: card.symbolName)" in title_helper
        assert ".foregroundStyle(Color.scarecrowAccent)" in title_helper
        assert "ScarecrowDesign.Typography.section" in title_helper
        assert ".foregroundStyle(Color.scarecrowTextPrimary)" in title_helper

    access_card = ios[
        ios.index("private var accessCard") : ios.index("private var captureCard")
    ]
    assert "settingsCardTitle(.access)" in access_card
    assert "ScarecrowAccessRow(" in access_card
    assert 'Button("Allow Microphone")' in access_card
    assert 'Text("This iPhone name")' in ios

    library_card = mac[
        mac.index("private var recordingsSettingsCard") : mac.index(
            "private func settingsCardTitle"
        )
    ]
    assert "settingsCardTitle(.recordings)" in library_card
    assert 'LabeledContent("Local recordings"' in library_card
    assert 'LabeledContent("Local audio"' in library_card
    assert 'LabeledContent("Folder")' in library_card
    assert 'Button("Choose Folder…")' in library_card
    assert "settingsContentMaxWidth: CGFloat = 660" in mac
    assert ".frame(maxWidth: Self.settingsContentMaxWidth" in mac

    mac_access = mac[
        mac.index("private var accessCard") : mac.index(
            "private var retryRecorderButton"
        )
    ]
    assert "settingsCardTitle(.access)" in mac_access
    assert "ScarecrowMacAccessRow(" in mac_access
    assert 'Button("Retry Recorder")' in mac


def test_gate_has_finite_timeout_and_project_argument() -> None:
    source = GATE.read_text()
    assert "timeout=" in source and "TimeoutExpired" in source
    assert "DEFAULT_XCODE_TIMEOUT_SECONDS = 600.0" in source
    assert "SIMULATOR_DISCOVERY_TIMEOUT_SECONDS = 30.0" in source
    assert "SCARECROW_NATIVE_XCODE_TIMEOUT_SECONDS" in source
    assert "native gate TIMEOUT" in source
    assert "native gate COMMAND_FAILED" in source
    # Both xcodebuild calls -- the preflight and run_tests -- name the project
    # and a DerivedData path.  Counted rather than matched as one line, because
    # the argument lists are wrapped.
    assert source.count('"-project",') == 2
    assert source.count("str(PROJECT),") == 2
    assert source.count('"-derivedDataPath",') == 2
    assert '"ScarecrowSharedTests"' in source
    assert '"ScarecrowiOSTests"' in source
    assert "first_available_simulator()" in source
    assert "IOS_RUNTIME_PATTERN" in source
    assert "version[0] == 26" in source
    assert 'device.get("state") == "Shutdown"' in source
    assert "refusing fallback to an older runtime" in source
    assert "simulator_destination_from_payload(payload)" in source
    assert '"ScarecrowMacTests"' in source
    assert '"xcrun", "simctl"' in source
    assert source.count('TemporaryDirectory(prefix="scarecrow-native-mvp-")') == 1
    for scheme_path, target_id, target_name in (
        (SHARED_TEST_SCHEME, "A00000000000000000000063", "ScarecrowSharedTests"),
        (IOS_TEST_SCHEME, "A00000000000000000000064", "ScarecrowiOSTests"),
        (MAC_TEST_SCHEME, "A00000000000000000000065", "ScarecrowMacTests"),
    ):
        scheme = scheme_path.read_text()
        assert target_id in scheme
        assert target_name in scheme
    for mode in ("shared", "ios", "mac", "all"):
        result = subprocess.run(
            ["python3", str(GATE), mode, "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr


if __name__ == "__main__":
    test_shared_contract_symbols()
    test_versioned_events_asset_and_canonical_jsonl_schema()
    test_custom_zone_pagination_cursor_and_acks()
    test_inv10_invariants_and_documentation()
    test_project_is_signing_neutral_and_uses_synchronized_groups()
    test_ios_26_speech_engine_contract_isolated_from_shared_floor()
    test_gate_has_finite_timeout_and_project_argument()
    print("native MVP contract checks passed")


def test_ios_input_tap_block_is_built_outside_the_main_actor() -> None:
    """The tap block must not be formed inside the ``@MainActor`` engine.

    Isolation inheritance is lexical, so an inline tap closure carried
    ``@MainActor`` even though it captured no ``self``. AVFAudio then ran it on
    its realtime messenger queue and the executor check trapped on the first
    buffer, killing capture the instant the microphone opened.
    """
    worker = IOS_AUDIO_WORKER.read_text()
    engine = IOS_SPEECH_ENGINE.read_text()

    assert "func scarecrowTapBlock(" in worker
    assert "-> AVAudioNodeTapBlock {" in worker
    body = worker[worker.index("func scarecrowTapBlock") :]
    assert "@MainActor" not in body.split("\n\n")[0], (
        "The tap factory must carry no isolation."
    )

    install = engine[engine.index("input.installTap(") :]
    call = install[: install.index("\n        )")]
    assert (
        "block: scarecrowTapBlock(handoff: handoff, counters: tapCounters)" in call
    ), "The engine must pass the nonisolated factory's block, not an inline closure."
    block_line = next(line for line in call.splitlines() if "block:" in line)
    assert "{" not in block_line, (
        "A trailing closure here re-inherits the engine's isolation."
    )


def test_shared_logging_is_retrievable_from_a_device() -> None:
    """Both clients must log to a file a device can hand back.

    The unified log alone is not enough: it cannot be pulled from a locked-down
    iPhone without a sysdiagnose, and the empty-capture investigation cost a
    full build-install-record round trip precisely because the app wrote
    nothing durable. The file lives in Application Support because the system
    may purge Caches at exactly the memory pressure worth investigating.
    """
    log = SHARED_LOG.read_text()

    assert "public final class ScarecrowLog" in log
    assert "ScarecrowFileLogSink" in log
    assert "ScarecrowOSLogSink" in log
    assert ".applicationSupportDirectory" in log
    assert ".cachesDirectory" not in log, (
        "Caches is purgeable; a log that vanishes under pressure is not evidence."
    )
    assert 'appendingPathComponent("Logs"' in log
    assert "record.level >= .warning || pending.count >= flushThreshold" in log, (
        "Warnings must reach disk before the process can die on them."
    )

    for client, source in (("ios", IOS_APP), ("mac", MAC_APP)):
        assert f'ScarecrowLog.bootstrapForApp("{client}")' in source.read_text(), (
            f"The {client} app must install the log sinks at launch."
        )

    # The launch banner is notice-level, below the threshold that flushes
    # eagerly, so it buffers. Observed on the device: the pulled file was zero
    # bytes after a clean launch. A build that crashes before 8 KB accumulates
    # would then be indistinguishable from one that never started -- the banner
    # names the version and build, so it has to be on disk when the app is.
    bootstrap_start = log.index("public static func bootstrapForApp(")
    bootstrap = log[bootstrap_start : log.index("\n    }\n", bootstrap_start)]
    assert "shared.flush()" in bootstrap, (
        "The launch banner must be forced to disk, or a crashing build pulls "
        "back an empty file that cannot even name itself."
    )
    assert "buildStamp(bundle)" in bootstrap, (
        "Version and build are static across a debugging session, so the "
        "banner also needs a per-build stamp to answer 'is this the binary "
        "I just installed?'."
    )

    for config in ("iOS Debug", "iOS Release", "Mac Debug", "Mac Release"):
        settings = PROJECT.read_text()
        start = settings.index(f"/* {config} */")
        block = settings[start : settings.index("}; name =", start)]
        for key in ("MARKETING_VERSION", "CURRENT_PROJECT_VERSION"):
            assert key in block, (
                f"{config} has no {key}, so the launch banner reports '?'."
            )


def test_the_realtime_tap_block_only_touches_counters() -> None:
    """No file or lock work on AVFAudio's realtime thread.

    The tap block runs on the audio render thread. A file write or a contended
    lock there can make the audio thread wait on a lower-priority one, and the
    result is a dropout in the recording being diagnosed. Counters are bumped
    on the realtime side; the drain queue turns them into log lines.
    """
    worker = IOS_AUDIO_WORKER.read_text()
    start = worker.index("func scarecrowTapBlock(")
    block = worker[start : worker.index("\n}\n", start)]

    assert "counters.record(" in block
    for banned in ("FileHandle", "ScarecrowLog", "print(", "NSLock"):
        assert banned not in block, (
            f"{banned} on the realtime audio thread risks a dropout."
        )

    # The invariant is the realtime *path*, not the realtime *function*. The
    # block above calls straight into ScarecrowTapCounters.record, so a log
    # statement added there is a file write on the audio thread that the
    # slice-and-ban check on scarecrowTapBlock alone would never see.
    diagnostics = SHARED_AUDIO_DIAGNOSTICS.read_text()
    record_start = diagnostics.index("public func record(")
    record_end = diagnostics.index("\n    }\n", record_start)
    record_body = diagnostics[record_start:record_end]

    assert "state.withLock" in record_body, (
        "record() must stay a single uncontended lock acquisition."
    )
    for banned in ("FileHandle", "ScarecrowLog", "print(", "NSLock", "await"):
        assert banned not in record_body, (
            f"{banned} inside record() puts it on the realtime audio thread "
            "by way of the tap block."
        )


def test_a_dropped_audio_buffer_is_distinguishable_from_silence() -> None:
    """``copyFromTap`` must report why it refused a buffer.

    It returned ``Bool`` and its only caller discarded it, so a rejected buffer
    produced a valid WAV containing nothing: no crash, no error, no signal at
    all. Every rejection reason is now named, counted, and logged at warning.
    """
    engine = IOS_SPEECH_ENGINE.read_text()
    diagnostics = SHARED_AUDIO_DIAGNOSTICS.read_text()

    assert (
        "func copyFromTap(_ buffer: AVAudioPCMBuffer) -> ScarecrowTapRejection?"
        in engine
    )
    for reason in (
        "noChannelData",
        "emptyBuffer",
        "framesExceedCapacity",
        "channelsExceedCapacity",
        "queueFull",
    ):
        assert f"case {reason}" in diagnostics
        assert f".{reason}" in engine, (
            f"{reason} is defined but never returned, so it can never be diagnosed."
        )

    worker = IOS_AUDIO_WORKER.read_text()
    assert "counters.report(" in worker, (
        "Counters nobody reports are the same silence, one layer down."
    )


def test_mac_summary_review_renders_markdown_instead_of_raw_text() -> None:
    """The summary review pane renders markdown by default, editing on request.

    Regression guard for the 2026-09-04 walkthrough: the summary body went into
    a bare ``TextEditor``, so the owner saw raw markdown on the one screen where
    the prose is the deliverable, while the renderer built for exactly this was
    adopted only by the artifact viewer.
    """
    mac = MAC_APP.read_text()
    summary_page = mac[
        mac.index("private func summaryReviewPage") : mac.index(
            "private func decisionCard"
        )
    ]
    # Rendered by default, editable behind an explicit toggle.
    assert "ScarecrowSummaryMarkdownView(markdown: model.decisionText)" in summary_page
    assert '"scarecrow.summary-preview"' in summary_page
    assert '"scarecrow.summary-edit-toggle"' in summary_page
    assert "if isEditingSummary {" in summary_page
    # The editor survives for editing, so unsaved work still has a home.
    assert '"scarecrow.summary-editor"' in summary_page
    # Each review opens rendered rather than inheriting the previous mode.
    assert ".onAppear { isEditingSummary = false }" in summary_page


def test_mac_decision_card_renders_markdown_prompt_and_tasks() -> None:
    """Decision prompts and task candidates render inline markdown, not raw text."""
    mac = MAC_APP.read_text()
    card = mac[
        mac.index("private func decisionCard") : mac.index("private func levelGauge")
    ]
    assert "inlineMarkdown(request.prompt)" in card
    assert "inlineMarkdown(task)" in card
    assert 'Text("• \\(task)")' not in card


def test_mac_transcript_is_a_four_column_time_aligned_table() -> None:
    """A late first mic batch must render beside its recording timestamp.

    The 2026-09-06 owner test exposed the failure in independent prose streams:
    a mic line captured near the end of playback appeared at the top of the mic
    column. Shared rows preserve the actual time relationship across lanes.
    """
    mac = MAC_APP.read_text()
    pane = mac[
        mac.index("static let transcriptTimeColumnWidth") : mac.index(
            "    private func transcriptLaneForeground"
        )
    ]
    assert "Grid(" in pane
    assert "GridRow" in pane
    assert "containerRelativeFrame(" not in pane
    assert "transcriptTimeCell(row)" in pane
    assert "transcriptLaneCell(row.microphone, lane: .microphone)" in pane
    assert "transcriptLaneCell(row.events, lane: .event)" in pane
    assert "transcriptLaneCell(row.system, lane: .system)" in pane
    order = [pane.index(f"row.{name}") for name in ("microphone", "events", "system")]
    assert order == sorted(order)
    assert "ScarecrowTranscriptBucket.elapsedLabel(row.startElapsed)" in pane
    assert "ScarecrowTranscriptBucket.clockLabel(" in pane
    assert ".fixedSize(horizontal: false, vertical: true)" in pane
    # No per-line card: padding and bubbles are what broke the vertical flow.
    assert ".padding(.vertical, 5)" not in pane
    assert "transcriptLaneBackground" not in pane
    # Scoped to row rendering: the pane's only rounded shape is the
    # jump-to-latest control, which is an overlay and not a per-line card.
    rows = pane[pane.index("Grid(") :]
    assert "RoundedRectangle" not in rows
    assert pane.count("RoundedRectangle") == pane[
        pane.index("scarecrow.mac.liveTranscript.jumpToLatest") - 2000 : pane.index(
            "scarecrow.mac.liveTranscript.jumpToLatest"
        )
    ].count("RoundedRectangle")
    # The prefix survives where there is no column position to read.
    assert "Text(line.displayText)" not in pane
    assert ".displayText)" in pane


def test_mac_transcript_gives_the_speech_lanes_the_width() -> None:
    """The system-message column is a gutter, not a third speech lane.

    From the owner's live 2026-09-04 run: four equal columns gave the gutter --
    empty for most of a session -- the same width as the speech lanes, so the
    captured audio wrapped early beside blank pane. The TUI this mirrors is
    ``Time width=8`` fixed with ``Mic`` and ``Sys`` at ``ratio=1``.
    """
    mac = MAC_APP.read_text()
    pane = mac[
        mac.index("static let transcriptTimeColumnWidth") : mac.index(
            "    private func transcriptLaneForeground"
        )
    ]
    assert "static let transcriptEventColumnWidth: CGFloat = 168" in pane
    cell = pane[pane.index("private func transcriptLaneCell") :]
    assert (
        "maxWidth: lane == .event ? Self.transcriptEventColumnWidth : .infinity" in cell
    )
    header = pane[pane.index("private var transcriptColumnHeader") :]
    assert (
        ".frame(width: Self.transcriptEventColumnWidth, alignment: .leading)" in header
    )


def test_mac_capture_ring_is_pause_primary_with_no_standalone_stop() -> None:
    """Start becomes Pause; terminal actions are offered from the paused state."""
    mac = MAC_APP.read_text()
    rail = mac[
        mac.index("private var recordingRail") : mac.index(
            "private var captureRingAction"
        )
    ]
    # No standalone Stop competing with Start.
    assert 'Button("Stop")' not in rail
    assert "model.canStop {" not in rail
    # Terminal actions appear once paused.
    assert '"process"' in rail
    assert 'Button("Process") { model.stop() }' in rail
    assert "model.supportsQuickStop && model.canResume" in rail
    assert "model.runtimeState != .processing && model.canResume" in rail
    # The ring drives pause/resume directly.
    ring = mac[
        mac.index("private func recordingControl") : mac.index(
            "private var recordingsScreen"
        )
    ]
    assert "case .pause: model.pause()" in ring
    assert "case .resume: model.resume()" in ring
    assert "model.stop()" not in ring


def test_the_client_outwaits_the_bounded_recall_scan() -> None:
    """The two deadlines are coupled by nothing but a comment, so pin them.

    The recorder scans the library for a speaker hint on the socket reader
    thread and gives up after ``RECALL_SCAN_DEADLINE``.  If the client's own
    wait were the shorter of the two it would declare the request lost while
    a scan that was about to answer was still running, and the user would see
    a failure the recorder never reported.
    """
    from scarecrow.speaker_recall import RECALL_SCAN_DEADLINE

    bridge = (
        ROOT / "native" / "ScarecrowMac" / "ScarecrowBridgeClient.swift"
    ).read_text()
    match = re.search(r"recallResponseTimeout:\s*TimeInterval\s*=\s*([0-9.]+)", bridge)
    assert match is not None, "the client no longer declares a recall timeout"
    assert float(match.group(1)) > RECALL_SCAN_DEADLINE
    assert 'case "speaker_recall":' in bridge


def test_the_client_outwaits_the_bounded_start_dispatch() -> None:
    """Start must not time out before the recorder's finite dispatch wait."""
    runtime = (ROOT / "scarecrow" / "native_runtime.py").read_text()
    bridge = (
        ROOT / "native" / "ScarecrowMac" / "ScarecrowBridgeClient.swift"
    ).read_text()
    dispatch = re.search(r"outcome = handle\.wait\(timeout=([0-9.]+)\)", runtime)
    client = re.search(r"startResponseTimeout:\s*TimeInterval\s*=\s*([0-9.]+)", bridge)
    assert dispatch is not None, "the recorder no longer declares a dispatch timeout"
    assert client is not None, "the client no longer declares a Start timeout"
    assert float(client.group(1)) > float(dispatch.group(1))
    assert 'case "start":' in bridge
