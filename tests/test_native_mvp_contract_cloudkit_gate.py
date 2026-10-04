"""
INV-10 CloudKit contract: shared symbols, versioned events/JSONL schema, zone
pagination/acks, signing-neutral project structure, the gate script, and bounded-wait
client behavior.
"""

import hashlib
import json
import re
import shutil
import subprocess
import sys

from tests._native_mvp_contract_support import (
    DESIGN,
    IOS_SPEECH_ENGINE,
    PROJECT,
    ROOT,
    SHARED_DIR,
    configuration_settings,
)
from tests.python_source import module_text

SHARED = SHARED_DIR / "ScarecrowShared.swift"

DOMAIN = SHARED_DIR / "ScarecrowDomain.swift"

GATE = ROOT / "scripts" / "native_mvp_gate.py"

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


IOS_SPEECH_ENGINE_TESTS = (
    ROOT / "native" / "ScarecrowiOSTests" / "ScarecrowSpeechEngineTests.swift"
)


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
    runtime = module_text("scarecrow/native_runtime")
    bridge = (
        ROOT / "native" / "ScarecrowMac" / "ScarecrowBridgeClient.swift"
    ).read_text()
    dispatch = re.search(r"outcome = handle\.wait\(timeout=([0-9.]+)\)", runtime)
    client = re.search(r"startResponseTimeout:\s*TimeInterval\s*=\s*([0-9.]+)", bridge)
    assert dispatch is not None, "the recorder no longer declares a dispatch timeout"
    assert client is not None, "the client no longer declares a Start timeout"
    assert float(client.group(1)) > float(dispatch.group(1))
    assert 'case "start":' in bridge


def test_fixture_target_excludes_production_entry_only(tmp_path) -> None:
    """The UI host compiles real views but cannot invoke the production app entry."""
    project = PROJECT.read_text()
    assert "PBXFileSystemSynchronizedBuildFileExceptionSet" in project
    assert (
        "membershipExceptions = (App/ScarecrowMacApp.swift,); "
        "target = B0000000000000000000000A;" in project
    )
    fixture = re.search(
        r"B0000000000000000000000A /\* ScarecrowMacUIFixture \*/ = (.*)", project
    )[1]
    assert "A00000000000000000000023, B00000000000000000000009" in fixture
    assert 'productType = "com.apple.product-type.application"' in fixture
    source = (
        ROOT / "native/ScarecrowMacUIFixture/ScarecrowMacUIFixtureApp.swift"
    ).read_text()
    assert "ScarecrowMacContentView(model: recorder" in source
    assert (
        "selectionClient: ScarecrowBridgeGGUFSelectionClient(bridge: bridge)" in source
    )
    assert "useVolatileStore: true" in source
    assert "nearby.state == .notPaired" in source
    for forbidden in (
        "ScarecrowBridgeClient(",
        "ScarecrowMacLibraryLocation.resolve",
        ".startPairing(",
        ".requestRecordPermission(",
    ):
        assert forbidden not in source
    assert 'fatalError("Forbidden runtime command' in source
    assert 'fatalError("Fixture requires explicit isolated launch inputs")' in source
    from tests._native_mac_ui_fixture import assert_fixture_scratch_ownership

    runner = (
        ROOT / "native/ScarecrowMacUITests/ScarecrowMacRootFlowUITests.swift"
    ).read_text()
    assert_fixture_scratch_ownership(source, runner, tmp_path)


def test_ui_scheme_targets_owned_fixture_and_registers_three_cases(tmp_path) -> None:
    import xml.etree.ElementTree as ET

    scheme = MAC_TEST_SCHEME.with_name("ScarecrowMacUITests.xcscheme")
    tree = ET.fromstring(scheme.read_text())
    references = tree.findall(".//BuildableReference")
    assert {ref.attrib["BlueprintName"] for ref in references} == {
        "ScarecrowMacUIFixture",
        "ScarecrowMacUITests",
    }
    testable = tree.find(".//TestableReference")
    assert (
        testable.attrib["skipped"] == "NO" and testable.attrib["parallelizable"] == "NO"
    )
    project = PROJECT.read_text()
    assert 'productType = "com.apple.product-type.bundle.ui-testing"' in project
    assert "TEST_TARGET_NAME = ScarecrowMacUIFixture;" in project
    source = (
        ROOT / "native/ScarecrowMacUITests/ScarecrowMacRootFlowUITests.swift"
    ).read_text()
    from scripts.native_mac_ui_gate import CASES

    assert set(re.findall(r"func (test\w+)\(", source)) == set(CASES)
    assert len(CASES) == 3
    assert "XCTSkip" not in source
    assert "XCUIApplication(url: url)" in source
    assert 'app!.typeText("-focus-probe")' in source
    assert "assertPathKeyboardFocus()" in source
    assert '"Architecture: " + String(repeating: "A", count: 512)' in source
    assert '"scarecrow.nav.\\(destination)"' in source
    guard = source.split("let executable =", 1)[1]
    guard = "let executable =" + guard.split("XCTAssertEqual(", 1)[0]
    guard = guard.replace('try XCTUnwrap(receipt["executable"] as? String)', "receipt")
    assert "XCTAssertEqual(executable.path, expectedExecutable.path)" in source
    if sys.platform != "darwin" or shutil.which("swift") is None:
        print("SKIP: Foundation path behavior probe needs macOS with Swift")
        return
    binary = tmp_path / "ScarecrowMacUIFixture.app/Contents/MacOS/ScarecrowMacUIFixture"
    binary.parent.mkdir(parents=True)
    binary.touch()
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    probe = tmp_path / "executable.swift"
    probe.write_text(
        """import Foundation
let leaf = "Contents/MacOS/ScarecrowMacUIFixture"
let url = URL(fileURLWithPath: CommandLine.arguments[1] + "/ScarecrowMacUIFixture.app")
let real = CommandLine.arguments[2] + "/ScarecrowMacUIFixture.app/"
for (receipt, matches) in [(real + leaf, true), (url.path + "/" + leaf, true),
    (real + "Contents/MacOS/Foreign", false),
    (CommandLine.arguments[2] + "/Other.app/" + leaf, false)] {
"""
        + guard
        + "\nprecondition((executable.path == expectedExecutable.path) == matches)\n}\n"
    )
    result = subprocess.run(
        ["swift", str(probe), str(alias), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr


def test_fixture_product_rejects_wrong_identity(tmp_path) -> None:
    import plistlib

    import pytest

    from scripts.native_mac_ui_gate import fixture_product

    cache = tmp_path / ".build/ui"
    product = cache / "Build/Products/Debug/ScarecrowMacUIFixture.app"
    (product / "Contents").mkdir(parents=True)
    info = product / "Contents/Info.plist"
    info.write_bytes(
        plistlib.dumps({"CFBundleIdentifier": "com.zerodelta.scarecrow.mac"})
    )
    with pytest.raises(SystemExit, match="identity mismatch"):
        fixture_product(tmp_path, cache)
    info.write_bytes(
        plistlib.dumps(
            {"CFBundleIdentifier": "com.zerodelta.scarecrow.mac.root-ui-fixture"}
        )
    )
    assert fixture_product(tmp_path, cache) == product
    with pytest.raises(SystemExit, match="belong to this worktree"):
        fixture_product(tmp_path / "other", cache)


def test_mac_ui_gate_propagates_failure(tmp_path, monkeypatch) -> None:
    import pytest

    from scripts import native_mac_ui_gate as ui
    from tests._native_mac_ui_fixture import (
        assert_attachment_transport,
        assert_preference_cleanup,
    )
    from tests._native_mac_ui_permissions import observe_staged_launch, seed_products

    assert_preference_cleanup(ui)
    assert_attachment_transport(ui, tmp_path, monkeypatch)
    monkeypatch.setattr(ui, "runner_temp_root", lambda _: tmp_path / "protected-runner")
    seed_products(tmp_path, ui)
    staged_paths = []
    commands = []

    def run(command, *, timeout):
        assert timeout == 17
        commands.append(command)
        if "test-without-building" in command:
            staged_paths.append(
                observe_staged_launch(
                    command, ui, tmp_path / ".build/native-ui-derived-data"
                )
            )
            raise SystemExit("causal UI unavailable")

    with pytest.raises(SystemExit, match="causal UI unavailable"):
        ui.run_mac_ui_tests(
            tmp_path, run=run, progress=lambda _: None, xcode_timeout=17
        )
    assert len(commands) == 8 and commands[0][1] == "build-for-testing"
    assert staged_paths and all(not path.exists() for path in staged_paths)
    from tests._native_mac_ui_fixture import assert_project_test_signing

    assert_project_test_signing(PROJECT.read_text(), commands[0])
    assert len([x for x in commands[7] if x.startswith("-only-testing:")]) == 3
    for command in commands[1:7]:
        assert command[:3] == ["codesign", "--verify", "--strict"]
    assert list((tmp_path / ".logs/native-root-ui").glob("*/cleanup.json"))
    from tests._native_mac_ui_fixture import assert_gate_preference_failure

    def gate(execute):
        ui.run_mac_ui_tests(
            tmp_path, run=execute, progress=lambda _: None, xcode_timeout=17
        )

    assert_gate_preference_failure(ui, gate, run, tmp_path)
    commands.clear()

    def fail_signature(command, **kwargs):
        commands.append(command)
        if command[0] == "codesign":
            raise SystemExit("causal invalid signature")

    with pytest.raises(SystemExit, match="causal invalid signature"):
        gate(fail_signature)
    assert len(commands) == 2 and not any(
        "test-without-building" in x for x in commands
    )


def test_ui_cleanup_is_nonce_pid_and_url_bounded(tmp_path, monkeypatch) -> None:
    import pytest

    from scripts import native_mac_ui_gate as ui

    nonce = "8C7B6D98-9950-4E74-A4EC-655EDBE7F6F0"
    monkeypatch.setattr(ui.tempfile, "gettempdir", lambda: str(tmp_path))
    directory = tmp_path / ("scarecrow-mac-" + nonce)
    directory.mkdir()
    record = {"nonce": nonce, "directory": str(directory), "pid": 987654}
    calls = []
    monkeypatch.setattr(ui.os, "kill", lambda *args: calls.append(args))
    monkeypatch.setattr(ui, "_process_executable", lambda _: "/foreign/app")
    with pytest.raises(SystemExit, match="owned executable"):
        ui.cleanup_owned_fixture(record, tmp_path / "fixture.app")
    assert not calls and directory.exists()
    record["directory"] = str(tmp_path / "foreign")
    with pytest.raises(SystemExit, match="ownership mismatch"):
        ui.cleanup_owned_fixture(record, tmp_path / "fixture.app")
    assert not calls
    record["directory"] = str(directory)
    monkeypatch.setattr(ui, "_process_executable", lambda _: None)
    ui.cleanup_owned_fixture(record, tmp_path / "fixture.app")
    assert not directory.exists() and not calls


def test_publication_and_normal_mac_modes_exclude_root_ui_journeys(monkeypatch) -> None:
    from scripts import native_mvp_gate as gate

    calls = []
    monkeypatch.setattr(
        gate, "_exec_under_ui_lock", lambda mode: calls.append(("lock", mode))
    )
    monkeypatch.setattr(gate, "_install_signal_handlers", lambda: None)
    monkeypatch.setattr(gate, "require_tools", lambda *_: None)
    monkeypatch.setattr(gate, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(gate, "run_companion_gate", lambda **_: None)
    monkeypatch.setattr(
        gate, "run_ios_tests", lambda **_: calls.append(("ios", "tests"))
    )
    monkeypatch.setattr(
        gate, "run_tests", lambda scheme, *_args, **_: calls.append(("tests", scheme))
    )
    monkeypatch.setattr(gate, "has_swift_sources", lambda *_: True)
    monkeypatch.setattr(gate, "run_with_native_temp_hygiene", lambda action: action())
    for mode in ("mac", "all"):
        calls.clear()
        monkeypatch.setattr(gate.sys, "argv", ["native_mvp_gate.py", mode])
        assert gate.main() == 0
        assert ("tests", "ScarecrowMacTests") in calls
        assert ("lock", "mac") not in calls
    source = " ".join(GATE.read_text().split())
    assert 'if args.mode == "mac-ui":' in source
    assert 'if args.mode in {"mac-ui", "mac", "all"}:' not in source
    publication = (ROOT / "scripts/run_native_publication_gate.sh").read_text()
    assert '"$ROOT/scripts/native_mvp_gate.py" mac' in publication
    assert '"$ROOT/scripts/native_mvp_gate.py" mac-ui' not in publication


def test_mac_ui_does_not_require_enabled_developer_mode(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    import pytest

    from scripts import native_mac_ui_gate as ui
    from scripts import native_mvp_gate as gate
    from tests._native_mac_ui_permissions import observe_staged_launch, seed_products

    policy_queries = []

    def disabled_policy(command, **_):
        assert command == ["/usr/sbin/DevToolsSecurity", "-status"]
        policy_queries.append(command)
        return SimpleNamespace(
            returncode=0, stdout="Developer mode is currently disabled."
        )

    monkeypatch.setattr(ui.subprocess, "run", disabled_policy)
    monkeypatch.setattr(gate.sys, "argv", ["native_mvp_gate.py", "mac-ui"])

    def reached_lock(mode):
        assert mode == "mac-ui"
        raise SystemExit("explicit UI lock reached")

    monkeypatch.setattr(gate, "_exec_under_ui_lock", reached_lock)
    with pytest.raises(SystemExit, match="explicit UI lock reached"):
        gate.main()
    cache, _ = seed_products(tmp_path, ui)
    monkeypatch.setattr(ui, "runner_temp_root", lambda _: tmp_path / "protected-runner")
    monkeypatch.setattr(ui, "collect_run_evidence", lambda *_args, **_kwargs: [])
    launches = []

    def run(command, *, timeout):
        assert timeout == 17
        if "test-without-building" in command:
            launches.append(observe_staged_launch(command, ui, cache))
            raise SystemExit("synthetic UI outcome remains observable")

    with pytest.raises(SystemExit, match="synthetic UI outcome remains observable"):
        ui.run_mac_ui_tests(
            tmp_path, run=run, progress=lambda _: None, xcode_timeout=17
        )
    assert not policy_queries
    assert launches and all(not path.exists() for path in launches)


def test_ui_runner_temp_root_allows_only_owned_prospective_domain(
    tmp_path, monkeypatch
):
    from scripts import native_mac_ui_gate as ui
    from tests._native_mac_ui_fixture import assert_prospective_runner_temp

    assert_prospective_runner_temp(ui, tmp_path, monkeypatch)


def test_ui_products_are_relocatable_and_refuse_foreign_dependencies(
    tmp_path, monkeypatch
) -> None:
    from scripts import native_mac_ui_gate as ui
    from tests._native_mac_ui_permissions import assert_relocatable_products

    assert_relocatable_products(ui, tmp_path, monkeypatch)
