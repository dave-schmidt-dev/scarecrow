"""CPU-only release regressions; no Swift compiler, app, or native gate launch."""

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("entry", ["native_mac_ui_gate", "native_mac_ui_evidence"])
@pytest.mark.parametrize("mode", ["standalone", "package"])
def test_evidence_imports_stay_in_checkout_with_foreign_package(tmp_path, entry, mode):
    foreign = tmp_path / "foreign"
    (foreign / "scripts").mkdir(parents=True)
    code = r"""
import importlib.util, json, pathlib, runpy, sys, types
root, foreign, entry, mode = sys.argv[1:]
root, foreign = pathlib.Path(root), pathlib.Path(foreign)
sys.path[:0] = [str(foreign), str(root / "scripts")]
package = types.ModuleType("scripts")
package.__path__ = [str(foreign / "scripts")]
sys.modules["scripts"] = package
for name in ["launchservices", "native_mac_ui_evidence",
             "native_mac_ui_records_evidence"]:
    for prefix in ["", "scripts."]:
        module = types.ModuleType(prefix + name)
        module.__file__ = str(foreign / "scripts" / (name + ".py"))
        sys.modules[prefix + name] = module
        if prefix: setattr(package, name, module)
path = root / "scripts" / (entry + ".py")
if mode == "standalone":
    namespace = runpy.run_path(str(path))
else:
    spec = importlib.util.spec_from_file_location("scripts." + entry, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    namespace = vars(module)
evidence = (namespace["evidence"] if entry.endswith("gate")
            else types.SimpleNamespace(**namespace))
paths = {"evidence": evidence.__file__,
         "validator": evidence.validate_records_audit.__code__.co_filename}
if entry.endswith("gate"):
    paths["launchservices"] = namespace["launchservices"].__file__
route = dict(synthetic_only=True, qualified=False, live_audio=False, revision=0,
             mode="all", included=[], excluded=[], state="unsupported",
             control_request_id=None, commands=[])
validator = evidence.validate_records_audit.__globals__["_validate_routing"]
validator(route, "testRootCaptureFollowAndParticipants")
for change in [{"live_audio": True}, {"qualified": True}, {"extra": False}]:
    try: validator(dict(route, **change), "testRootCaptureFollowAndParticipants")
    except ValueError: pass
    else: raise AssertionError("Foreign or promoted routing proof accepted")
try:
    evidence.validate_records_audit({"private_foreign_field": True},
                                    "testRootHelpFocusRecovery")
except ValueError as error: assert str(error) == "Foreign audit payload field"
else: raise AssertionError("Foreign audit schema accepted")
print(json.dumps(paths))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", code, str(ROOT), str(foreign), entry, mode],
        cwd=foreign,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    paths = json.loads(result.stdout)
    assert (
        Path(paths["evidence"]).resolve() == ROOT / "scripts/native_mac_ui_evidence.py"
    )
    assert (
        Path(paths["validator"]).resolve()
        == ROOT / "scripts/native_mac_ui_records_evidence.py"
    )
    if entry.endswith("gate"):
        assert (
            Path(paths["launchservices"]).resolve()
            == ROOT / "scripts/launchservices.py"
        )


def test_fixture_trash_status_is_finite_empty_read_with_bound_reply():
    """Pin the native dispatch contract; execution belongs to root's native gate."""
    source = (
        ROOT / "native/ScarecrowMacUIFixture/ScarecrowRecoveryEditorFixture.swift"
    ).read_text()
    method = source.split("func sendDocumentCommand(", 1)[1].split(
        "func subscribeComponentConnectionStates", 1
    )[0]
    branch = method.split('if name == "recording_trash_status" {', 1)[1].split(
        "if name == ScarecrowVoiceWire.referenceCommand", 1
    )[0]
    compact = re.sub(r"\s+", " ", branch)
    assert (
        "guard payload.isEmpty, "
        "UUID(uuidString: requestID)?.uuidString == requestID else {" in compact
    )
    assert 'fatalError("Forbidden synthetic trash status request shape")' in compact
    assert (
        'return .init(requestID: requestID, command: name, ok: true, state: "idle",'
        in compact
    )
    assert 'payload: ["schema": 1, "intents": [[String: Any]]()])' in compact
    assert method.index('if name == "recording_trash_status"') < method.index(
        'if name == "recording_document"'
    )
    assert 'fatalError("Forbidden document command in fixture: \\(name)")' in method
    assert "recording_trash_prepare" not in method
    assert "recording_trash_commit" not in method


def test_audio_entry_has_one_identifier_and_actual_journey_assertion():
    views = ROOT / "native/ScarecrowMac/Views"
    layout = (views / "ScarecrowMacContentView+Layout.swift").read_text()
    strip = layout.split("var audioControlStrip: some View {", 1)[1].split("}", 1)[0]
    assert strip.strip() == "audioControlsEntry"
    entry = (views / "ScarecrowMacContentView+AudioControls.swift").read_text()
    assert '.accessibilityIdentifier("scarecrow.audio.entry")' in entry
    journey = (
        ROOT / "native/ScarecrowMacUITests/ScarecrowMacVisibleJourneys.swift"
    ).read_text()
    routing = journey.split(
        "func testRootCaptureRoutingSelectionPendingAppliedFailureAndAllReturn()", 1
    )[1].split("func testRootCaptureFollowAndParticipants()", 1)[0]
    assert 'pressApp("scarecrow.audio.entry")' in routing


def test_release_regression_is_registered_once():
    runner = (ROOT / "scripts/run_test_suite.sh").read_text()
    files = runner.split("TEST_FILES=(", 1)[1].split(")", 1)[0]
    assert files.split().count("tests/test_native_mac_ui_release_remediation.py") == 1
    for path in ["native_mac_ui_gate.py", "native_mac_ui_evidence.py"]:
        ast.parse((ROOT / "scripts" / path).read_text())


def test_audio_container_ids_do_not_overwrite_action_ids():
    source = (
        ROOT / "native/ScarecrowMac/Views/ScarecrowMacContentView+AudioControls.swift"
    ).read_text()
    assert '.accessibilityIdentifier("scarecrow.audio.popover")' not in source
    assert '.accessibilityIdentifier("scarecrow.audio.routing.mode")' not in source
    assert '.accessibilityIdentifier("scarecrow.audio.scroll")' in source
    assert 'identifier: "scarecrow.audio.\\(id)"' in source
    assert 'action("", id: "refresh"' in source
    assert 'action("", id: "dismiss"' in source
    assert 'id: "routing.\\(mode.rawValue)"' in source


def test_owned_navigation_waits_for_hittability_and_retains_failure_text():
    source = (
        ROOT / "native/ScarecrowMacUITests/ScarecrowMacRootFlowUITests.swift"
    ).read_text()
    bootstrap = source.split('attach("bootstrap")', 1)[1]
    assert bootstrap.index("application.activate()") < bootstrap.index("for id in")
    require = source.split("func require(_ item:", 1)[1].split(
        "func attachOwnedWindowText", 1
    )[0]
    assert "item.waitForExistence(timeout: 5)" in require
    assert 'NSPredicate(format: "hittable == true")' in require
    assert "XCTWaiter.wait(for: [ready], timeout: 5)" in require
    assert "let hittable = item.isHittable" in require
    assert "XCTAssertTrue(exists," in require
    assert "XCTAssertTrue(hittable," in require
    assert require.index('attachOwnedWindowText("control-failure")') < require.index(
        "XCTAssertTrue(exists,"
    )
    attachment = source.split("func attachOwnedWindowText", 1)[1].split(
        "private func ownedDebugDescription", 1
    )[0]
    assert "XCTAttachment(string: ownedDebugDescription(of: window))" in attachment
    assert "\\(nonce).owned-window.elements" in attachment
    assert "screenshot" not in attachment.lower()
    assert "appMenuItem" not in attachment


def test_manual_review_reveals_owned_catalog_without_changing_assertions():
    source = (
        ROOT / "native/ScarecrowMacUITests/ScarecrowMacVisibleJourneys.swift"
    ).read_text()
    review = source.split('pressApp("scarecrow.recovery.review-recordings")', 1)[1]
    review = review.split('attach("recovery.success.manual-review-remains")', 1)[0]
    assert (
        'appElement("scarecrow.recordings.row.\\(manualReviewSession).open")' in review
    )
    assert "ownedFixtureWindow().scrollViews.containing(" in review
    assert 'identifier: "scarecrow.recordings.catalog"' in review
    assert "for _ in 0..<8 where !manualRow.exists" in review
    assert "catalog.scroll(byDeltaX: 0, deltaY: 120)" in review
    assert "waitFor(manualRow, exists: true)" in review
    assert review.index("catalog.scroll(") < review.index("waitFor(manualRow")
    assert "filter =" not in review
    wait = source.split("private func waitFor(_ item:", 1)[1]
    assert "let result = XCTWaiter.wait(for: [expectation], timeout: 10)" in wait
    assert (
        'if result != .completed { attachOwnedWindowText("existence-timeout") }' in wait
    )
    assert wait.index("attachOwnedWindowText") < wait.index(
        "XCTAssertEqual(result, .completed"
    )


def test_recovery_review_clears_pending_open_and_detail_before_navigation():
    source = (
        ROOT / "native/ScarecrowMac/Views/ScarecrowMacContentView+Capture.swift"
    ).read_text()
    action = source.split('Button("Review recordings") {', 1)[1].split("}", 1)[0]
    statements = [line.strip() for line in action.splitlines() if line.strip()]
    assert statements == [
        "recordings.cancelOpenRequest()",
        "recordings.selectRecording(nil)",
        "recordings.filter = .recovery",
        "selection = .recordings",
    ]
    assert source.count("recordings.cancelOpenRequest()") == 1
    assert source.count("recordings.selectRecording(nil)") == 1


def test_follow_action_resets_observer_before_state_and_scroll():
    source = (
        ROOT / "native/ScarecrowMac/Views/ScarecrowMacContentView+Transcript.swift"
    ).read_text()
    action = source.split("Button {", 1)[1].split("} label:", 1)[0]
    expected = [
        'ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "transcript") {',
        "model.jumpToLatestTranscript()",
        'proxy.scrollTo("scarecrow.mac.liveTranscript.bottom", anchor: .bottom)',
        "}",
    ]
    assert [line.strip() for line in action.splitlines() if line.strip()] == expected
    assert "private func scrollTranscriptToLatest" in source
    assert ".onChange(of: model.isFollowingTranscript)" in source


@pytest.mark.parametrize(
    "guard",
    [
        'scenario == "recovery-success" && Set(present) == Set(names)',
        "recordBytes(files[0], maximum: 64 * 1024)",
        "recordBytes(files[1], maximum: 0).isEmpty",
        "CFGetTypeID(number) != CFBooleanGetTypeID()",
        "requiredKeys.isSubset(of: Set(body.keys))",
        "Set(body.keys).isSubset(of: "
        'requiredKeys.union(["selection", "libraryAnchor"]))',
        "lstat(root.path, &info) == 0",
        'body["libraryIdentity"] as? String == identity',
        'body["query"] as? String == ""',
        'addresses.contains(body[key] as? String ?? "")',
        "Set(anchors.keys).isSubset(of: addresses)",
        "Set(tabs.keys).isSubset(of: addresses)",
        "$0.utf8.count <= 256",
        '["Transcript", "Summary"].contains($0)',
    ],
)
def test_library_ui_negative_guards_are_present_before_inventory_and_cleanup(guard):
    """CPU source guards, not execution of the Swift validator."""
    source = (ROOT / "native/ScarecrowMacUITests/RootFixtureEvidence.swift").read_text()
    validator = source.split("static func libraryUIFiles(", 1)[1].split(
        "static func recordInventory", 1
    )[0]
    assert guard in validator
    assert ".recording-library-ui-state.json" in validator
    assert ".recording-library-ui-state.lock" in validator
    assert '"2026-10-08_12-00-03", "2026-10-08_12-00-05"' in validator
    inventory = source.split("static func recordInventory", 1)[1].split(
        "static func validateRouting", 1
    )[0]
    assert inventory.index(
        "try libraryUIFiles(root: root, scenario: scenario)"
    ) < inventory.index("for child in children")
    assert '"Foreign recordings child sha256=' in inventory
    assert '"Foreign recording leaf"' in inventory
    cleanup = source.split("static func removeRecords", 1)[1]
    assert cleanup.index("try validatedRecords") < cleanup.index("try fm.removeItem")
    assert (
        "let sidecars = try libraryUIFiles(root: root, scenario: scenarios[method])"
        in cleanup
    )
    regular = source.split("static func recordBytes", 1)[1].split(
        "static func parseRetiredRunIDs", 1
    )[0]
    assert "values.isRegular == true" in regular or "v.isRegularFile == true" in regular
    assert "v.isSymbolicLink != true" in regular


def test_archive_locks_are_exact_empty_owned_state_with_hashed_rejection():
    """CPU source contract; root executes the native validator and UI cleanup."""
    source = (ROOT / "native/ScarecrowMacUITests/RootFixtureEvidence.swift").read_text()
    locks = source.split("static func archiveLockState(", 1)[1].split(
        "static func recordInventory", 1
    )[0]
    assert 'scenario == "recovery-success"' in locks
    assert 'root.appendingPathComponent(".trash-intents", isDirectory: true)' in locks
    assert "try recordDirectory(directory)" in locks
    assert 'let addresses = ["2026-10-08_12-00-03", "2026-10-08_12-00-05"]' in locks
    assert "SHA256.hash(data: Data(address.utf8))" in locks
    assert 'joined() + ".lock"' in locks
    assert '} + ["transaction.lock"])' in locks
    assert "names.count <= 3 && Set(names).isSubset(of: allowed)" in locks
    assert "recordBytes(file, maximum: 0).isEmpty" in locks
    inventory = source.split("static func recordInventory", 1)[1].split(
        "static func validateRouting", 1
    )[0]
    assert inventory.index(
        "try archiveLockState(root: root, scenario: scenario)"
    ) < inventory.index("for child in children")
    assert "child.path == archive.directory.path" in inventory
    assert "SHA256.hash(data: Data(child.lastPathComponent.utf8))" in inventory
    assert '"Foreign recordings child sha256=\\(nameDigest)"' in inventory
    assert '"Foreign recordings child \\(child' not in inventory
    cleanup = source.split("static func removeRecords", 1)[1]
    assert cleanup.index("try archiveLockState") < cleanup.index("try fm.removeItem")
    assert "for file in archive.files { try fm.removeItem(at: file) }" in cleanup
    assert "try fm.removeItem(at: archive.directory)" in cleanup
