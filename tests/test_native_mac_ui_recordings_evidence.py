"""Headless finite recording evidence guards; no GUI or recording payload export."""

# ruff: noqa: E501 - embedded executable Swift declarations

import copy
import hashlib
import importlib.util
import json
import re
import subprocess
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "records_evidence", ROOT / "scripts/native_mac_ui_evidence.py"
)
evidence = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evidence)


ROUTING_CASE = "testRootCaptureRoutingSelectionPendingAppliedFailureAndAllReturn"
FOLLOW_CASE = "testRootCaptureFollowAndParticipants"


def routing_audit(final=False):
    value = dict(
        synthetic_only=True,
        qualified=False,
        live_audio=False,
        revision=0,
        mode="all",
        included=[],
        excluded=[],
        state="unsupported",
        control_request_id=None,
        commands=[],
    )
    if final:
        value.update(
            revision=3,
            included=["test.synthetic.music"],
            state="active",
            control_request_id=str(uuid.uuid4()).upper(),
            commands=[
                {"changes": {"routing_mode": "include"}, "revision": 1},
                {
                    "changes": {"include_bundle_ids": ["test.synthetic.music"]},
                    "revision": 2,
                },
                {"changes": {"routing_mode": "all"}, "revision": 3},
            ],
        )
    return value


def synthetic_records_audit(case):
    """Transport fixture model; actual filesystem guards are separately compiled."""
    scenario = evidence.SCENARIOS.get(case)
    audit = {"records_manifest": []}
    if scenario is None:
        return audit
    audit["scenario"] = scenario
    session = evidence.SESSIONS.get(scenario)
    leaves = ["audio.wav", "transcript.jsonl"] if session else []
    if scenario == "metadata-retry":
        leaves += ["manifest.json"]
    if scenario == "recovery-refusal":
        leaves += [".active"]
    entries = {f"recordings/{session}/{leaf}": b"{}" for leaf in leaves}
    if scenario == "metadata-retry":
        entries["recordings/.recording-library-metadata.json"] = b"{}"
        audit["metadata_retry_release"] = {
            "request_id": str(uuid.uuid4()).upper(),
            "released": True,
            "permissions_restored": True,
        }
    if scenario == "recovery-success":
        entries["recordings/2026-10-08_12-00-05/audio.wav.partial"] = b""
        audit["manual_marker_cleanup"] = {
            "request_id": str(uuid.uuid4()).upper(),
            "before_sha256": hashlib.sha256(b"{}").hexdigest(),
            "removed": True,
            "resulting_marker_sha256": None,
            "after_present": False,
        }
    audit["records_manifest"] = [
        {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for path, data in sorted(entries.items())
    ]
    if scenario == "capture-follow":
        audit["capture_follow"] = {
            "seeded_rows": 80,
            "seed_batches": 1,
            "appended_rows": 2,
            "append_request_id": str(uuid.uuid4()).upper(),
            "follow_transitions": [],
            "screen_frame": {"x": 0, "y": 0, "width": 1440, "height": 900},
            "visible_frame": {"x": 0, "y": 24, "width": 1440, "height": 840},
            "window_frame": {"x": 360, "y": 44, "width": 720, "height": 800},
            "idle_entered": True,
            "idle_request_id": str(uuid.uuid4()).upper(),
            "annotation_snapshot_reads": 1,
            "annotation_snapshot_payload_shape": "empty",
            "session_id": "capture-follow",
            "live_speaker_snapshot_reads": 1,
            "live_speaker_snapshot_payload_shape": "snapshot",
            "live_summary_snapshot_reads": 1,
            "live_summary_snapshot_payload_shape": "session-id-only",
        }
    if scenario == "capture-follow":
        audit["capture_routing"] = routing_audit(case == ROUTING_CASE)
    if case == ROUTING_CASE:
        audit["capture_follow"].update(
            appended_rows=0,
            append_request_id=None,
            idle_entered=False,
            idle_request_id=None,
        )
    if scenario in {"recovery-success", "recovery-refusal"}:
        digest = hashlib.sha256(b"{}").hexdigest()
        success = scenario == "recovery-success"
        audit["recovery_validation_release"] = {
            "request_id": str(uuid.uuid4()).upper(),
            "released": True,
        }
        audit["recovery"] = {
            "session_id": session,
            "selected_marker_sha256": digest,
            "command_count": 1,
            "admission_pending": False,
            "commands": [
                {
                    "name": "recover",
                    "payload": {
                        "session_dir": session,
                        "action": "reprocess_legacy",
                        "expected_marker_digest": digest,
                    },
                }
            ],
            "pipeline_finished": success,
            "success": success,
            "marker_reconciliation": {
                "active_before_sha256": digest,
                "pipeline_before_sha256": None,
                "active_claimed_sha256": digest if success else None,
                "pipeline_created_sha256": digest if success else None,
                "active_after_sha256": None if success else digest,
                "pipeline_after_sha256": None,
                "active_after_present": not success,
                "pipeline_after_present": False,
            },
        }
    if scenario == "voices-retry":
        audit["voice_library"] = {
            "capability_advertised": True,
            "initial_name": "Ada",
            "rename_attempts": [
                {
                    "label": "S1",
                    "name": "Grace Hopper",
                    "ok": False,
                    "error": "Synthetic refusal",
                },
                {"label": "S1", "name": "Grace Hopper", "ok": True},
            ],
            "final_name": "Grace Hopper",
        }
    return audit


@pytest.mark.parametrize(
    "case,reads",
    [(case, 1) for case in ["testRootHelpFocusRecovery", *evidence.SCENARIOS]]
    + [("testRootCaptureFollowAndParticipants", reads) for reads in (2, 3)],
)
def test_case_hash_only_audit_acceptance(case, reads):
    audit = synthetic_records_audit(case)
    if "capture_follow" in audit:
        for key in (
            "annotation_snapshot_reads",
            "live_speaker_snapshot_reads",
            "live_summary_snapshot_reads",
        ):
            audit["capture_follow"][key] = reads
    evidence.validate_records_audit(audit, case)


@pytest.mark.parametrize(
    "mutation",
    [
        "seeded_rows",
        "seed_batches",
        "malformed_follow_trace",
        "oversized_follow_trace",
        "malformed_window_frame",
        "outside_visible_frame",
        "appended_rows",
        "request_id",
        "idle_entered",
        "idle_request_id",
        "annotation_snapshot_reads",
        "annotation_snapshot_payload_shape",
        "session_id",
        "live_speaker_snapshot_reads",
        "live_speaker_snapshot_payload_shape",
        "live_summary_snapshot_reads",
        "live_summary_snapshot_payload_shape",
        "zero_read_counts",
        "boolean_read_counts",
        "extra_field",
    ],
)
def test_capture_follow_audit_requires_exact_synthetic_proof(mutation):
    case = "testRootCaptureFollowAndParticipants"
    audit = synthetic_records_audit(case)
    proof = audit["capture_follow"]
    if mutation in {"seeded_rows", "appended_rows"}:
        proof[mutation] -= 1
    elif mutation == "seed_batches":
        proof[mutation] = True
    elif mutation == "malformed_follow_trace":
        proof["follow_transitions"] = [0]
    elif mutation == "oversized_follow_trace":
        proof["follow_transitions"] = [False] * 17
    elif mutation == "malformed_window_frame":
        proof["window_frame"]["width"] = "720"
    elif mutation == "outside_visible_frame":
        proof["window_frame"]["x"] = 900
    elif mutation == "request_id":
        proof["append_request_id"] = uuid.uuid4().hex
    elif mutation == "idle_entered":
        proof["idle_entered"] = False
    elif mutation == "idle_request_id":
        proof["idle_request_id"] = uuid.uuid4().hex
    elif mutation.endswith("_snapshot_reads"):
        proof[mutation] = 4
    elif mutation in {"zero_read_counts", "boolean_read_counts"}:
        count = 0 if mutation == "zero_read_counts" else True
        for key in (
            "annotation_snapshot_reads",
            "live_speaker_snapshot_reads",
            "live_summary_snapshot_reads",
        ):
            proof[key] = count
    elif mutation == "annotation_snapshot_payload_shape":
        proof["annotation_snapshot_payload_shape"] = "nonempty"
    elif mutation == "session_id":
        proof[mutation] = "foreign-session"
    elif mutation == "live_speaker_snapshot_payload_shape":
        proof[mutation] = "mutation"
    elif mutation == "live_summary_snapshot_payload_shape":
        proof[mutation] = "foreign-session-only"
    else:
        proof["unexpected"] = True
    with pytest.raises(ValueError):
        evidence.validate_records_audit(audit, case)


def test_capture_follow_audit_cannot_be_attached_to_another_case():
    audit = synthetic_records_audit("testRootLegacyRecoverySuccess")
    audit["capture_follow"] = synthetic_records_audit(FOLLOW_CASE)["capture_follow"]
    with pytest.raises(ValueError):
        evidence.validate_records_audit(audit, "testRootLegacyRecoverySuccess")


def test_capture_follow_fixture_bounds_reads_seeds_once_and_disables_window_restore():
    fixture = (
        ROOT / "native/ScarecrowMacUIFixture/ScarecrowRecoveryEditorFixture.swift"
    ).read_text()
    assert all(
        fragment in fixture
        for fragment in (
            "payload.isEmpty,",
            'payload.count == 1, payload["op"] as? String == "snapshot"',
            'payload.count == 1, payload["session_id"] as? String == "capture-follow"',
            "guard (0..<3).contains(current)",
            'captureFollowAudit?["seed_batches"] = 1',
            "if scenario == .captureFollow, !captureFollowSeededRows {",
            "captureFollowState = .idle",
            "state: captureFollowState.rawValue",
            '"speakers": [[String: Any]](), "assignments": [String: String]()',
            '"ok": true, "revision": 0',
            'fatalError("Forbidden document command in fixture: \\(name)")',
        )
    )
    root_flow = (
        ROOT / "native/ScarecrowMacUITests/ScarecrowMacRootFlowUITests.swift"
    ).read_text()
    journey = (
        ROOT / "native/ScarecrowMacUITests/ScarecrowMacVisibleJourneys.swift"
    ).read_text()
    app = (
        ROOT / "native/ScarecrowMacUIFixture/ScarecrowMacUIFixtureApp.swift"
    ).read_text()
    assert "scenarioValue == .captureFollow" in app
    assert "recorder.$isFollowingTranscript.removeDuplicates().sink" in app
    assert "recordCaptureFollowTransition(following)" in app
    assert "transitions.count < 16" in fixture
    assert all(
        fragment in app
        for fragment in (
            "NSScreen.screens.first",
            "window.setContentSize(NSSize(width: width, height: 800))",
            "frame.width <= visible.width, frame.height <= visible.height",
            "window.setFrameOrigin",
            "visible.contains(window.frame)",
            "NSApp.activate(ignoringOtherApps: true)",
            "window.makeKeyAndOrderFront(nil)",
            "recordCaptureFollowWindowGeometry(screenFrame:",
        )
    )
    assert '"-ApplePersistenceIgnoreState", "YES"' in root_flow
    assert '"-NSQuitAlwaysKeepsWindows", "NO"' in root_flow
    assert (
        "ownedFixtureWindow()" in journey
        and "func ownedFixtureWindow() -> XCUIElement { window }" in root_flow
    )
    assert "window.isRestorable = false" in app


@pytest.mark.parametrize(
    "mutation",
    [
        "foreign",
        "traversal",
        "oversize",
        "duplicate",
        "digest",
        "false_success",
        "lost_refusal",
        "manual",
        "pending_admission",
        "unreleased_admission",
    ],
)
def test_record_audit_rejects_foreign_or_false_terminal_proof(mutation):
    case = (
        "testRootLegacyRecoveryRefusal"
        if mutation == "lost_refusal"
        else "testRootLegacyRecoverySuccess"
    )
    audit = synthetic_records_audit(case)
    entry = audit["records_manifest"][0]
    if mutation == "foreign":
        entry["path"] = "recordings/foreign/audio.wav"
    elif mutation == "traversal":
        entry["path"] = "recordings/../private/audio.wav"
    elif mutation == "oversize":
        entry["size"] = 9999
    elif mutation == "duplicate":
        audit["records_manifest"].append(copy.deepcopy(entry))
    elif mutation == "digest":
        entry["sha256"] = "not-a-digest"
    elif mutation == "false_success":
        audit["recovery"]["marker_reconciliation"]["active_after_present"] = True
    elif mutation == "lost_refusal":
        audit["recovery"]["marker_reconciliation"]["active_after_sha256"] = None
    elif mutation == "pending_admission":
        audit["recovery"]["admission_pending"] = True
    elif mutation == "unreleased_admission":
        audit["recovery_validation_release"]["released"] = False
    else:
        audit["manual_marker_cleanup"]["removed"] = False
    with pytest.raises(ValueError):
        evidence.validate_records_audit(audit, case)


def test_actual_swift_record_inventory_and_eight_case_cleanup(tmp_path):
    source = (ROOT / "native/ScarecrowMacUITests/RootFixtureEvidence.swift").read_text()
    helper = source.split("// BEGIN ROOT FIXTURE RECORDS", 1)[1].split(
        "// END ROOT FIXTURE RECORDS", 1
    )[0]
    tail = source.split("    private static func require(", 1)[1]
    program = tmp_path / "records.swift"
    program.write_text(
        "import Foundation\nimport CryptoKit\nenum Records {\n"
        + helper
        + "    private static func require("
        + tail
        + r"""
let fm = FileManager.default
let input = URL(fileURLWithPath: CommandLine.arguments[1])
try fm.createDirectory(at: input, withIntermediateDirectories: true)
let root = input.resolvingSymlinksInPath()
func rejected(_ action: () throws -> Void) {
    do { try action(); fatalError("Accepted foreign recording evidence") } catch {}
}
let cases = ["testRootNavigationDraftAndSavedReference", "testRootHelpFocusRecovery",
    "testRootExpandedMetadataReachability", "testRootMetadataDraftRetry", "testRootVoiceDraftRetry",
    "testRootLegacyRecoverySuccess", "testRootLegacyRecoveryRefusal",
    "testRootCaptureFollowAndParticipants"]
for method in cases {
    let directory = root.appendingPathComponent("scarecrow-mac-\(UUID().uuidString)")
    try fm.createDirectory(at: directory, withIntermediateDirectories: false)
    let records = directory.appendingPathComponent("recordings")
    let scenario = Records.scenarios[method]
    if scenario == "capture-follow" {
        try fm.createDirectory(at: records, withIntermediateDirectories: false)
    }
    if let session = Records.sessions[scenario ?? ""] {
        let folder = records.appendingPathComponent(session)
        try fm.createDirectory(at: folder, withIntermediateDirectories: true)
        for leaf in ["audio.wav", "transcript.jsonl"] { try Data("{}".utf8).write(to: folder.appendingPathComponent(leaf)) }
        if scenario == "metadata-retry" {
            try Data("{}".utf8).write(to: folder.appendingPathComponent("manifest.json"))
            try Data("{}".utf8).write(to: records.appendingPathComponent(".recording-library-metadata.json"))
        }
        if scenario == "recovery-refusal" { try Data("{}".utf8).write(to: folder.appendingPathComponent(".active")) }
        if scenario == "recovery-success" {
            let manual = records.appendingPathComponent("2026-10-08_12-00-05")
            try fm.createDirectory(at: manual, withIntermediateDirectories: false)
            try Data().write(to: manual.appendingPathComponent("audio.wav.partial"))
        }
        let foreign = folder.appendingPathComponent("foreign.txt")
        try Data().write(to: foreign)
        rejected { _ = try Records.recordInventory(directory: directory, method: method) }
        try fm.removeItem(at: foreign)
        let audio = folder.appendingPathComponent("audio.wav")
        try fm.removeItem(at: audio)
        try fm.createSymbolicLink(at: audio, withDestinationURL: root)
        rejected { _ = try Records.recordInventory(directory: directory, method: method) }
        try fm.removeItem(at: audio)
        try Data("{}".utf8).write(to: audio)
    }
    var audit: [String: Any] = ["records_manifest": try Records.recordInventory(directory: directory, method: method)]
    if let scenario { audit["scenario"] = scenario }
    let auditURL = directory.appendingPathComponent("audit.json")
    try JSONSerialization.data(withJSONObject: audit).write(to: auditURL)
    _ = try Records.validatedRecords(directory: directory, method: method)
    if scenario == "metadata-retry" {
        let before = try Records.recordInventory(directory: directory, method: method)
        let canonicalBefore = before.filter { entry in
            let leaf = URL(fileURLWithPath: entry["path"] as! String).lastPathComponent
            return ["audio.wav", "transcript.jsonl", "manifest.json"].contains(leaf)
        }
        let sidecar = records.appendingPathComponent(".recording-library-metadata.json")
        let saved: [String: Any] = ["2026-10-08_12-00-01":
            ["displayTitle": "Retain this exact title", "details": "Original details"]]
        try JSONSerialization.data(withJSONObject: saved, options: [.sortedKeys]).write(to: sidecar)
        rejected { _ = try Records.validatedRecords(directory: directory, method: method) }
        let refreshed = try Records.recordInventory(directory: directory, method: method)
        audit["records_manifest"] = refreshed
        try JSONSerialization.data(withJSONObject: audit).write(to: auditURL)
        _ = try Records.validatedRecords(directory: directory, method: method)
        let canonicalAfter = refreshed.filter { entry in
            let leaf = URL(fileURLWithPath: entry["path"] as! String).lastPathComponent
            return ["audio.wav", "transcript.jsonl", "manifest.json"].contains(leaf)
        }
        let baseline = try JSONSerialization.data(withJSONObject: canonicalBefore, options: [.sortedKeys])
        let current = try JSONSerialization.data(withJSONObject: canonicalAfter, options: [.sortedKeys])
        precondition(baseline == current)
        let audio = records.appendingPathComponent("2026-10-08_12-00-01/audio.wav")
        let originalAudio = try Data(contentsOf: audio)
        try Data("unexpected immutable mutation".utf8).write(to: audio)
        rejected { _ = try Records.validatedRecords(directory: directory, method: method) }
        try originalAudio.write(to: audio)
        _ = try Records.validatedRecords(directory: directory, method: method)
    }
    let originalAudit = try Data(contentsOf: auditURL)
    audit["records_manifest"] = [["path": "recordings/foreign", "size": 0, "sha256": "bad"]]
    try JSONSerialization.data(withJSONObject: audit).write(to: auditURL)
    rejected { _ = try Records.validatedRecords(directory: directory, method: method) }
    try originalAudit.write(to: auditURL)
    if scenario == "metadata-retry" || scenario == "recovery-success" || scenario == "capture-follow" {
        let id = UUID().uuidString
        let request = directory.appendingPathComponent("fixture-control-\(id).request.json")
        let operation = scenario == "metadata-retry" ? "release-metadata-blocker" :
            scenario == "capture-follow" ? "append-late-transcript" : "remove-manual-fixture-marker"
        let body = ["nonce": String(directory.lastPathComponent.dropFirst("scarecrow-mac-".count)), "request_id": id, "scenario": scenario!, "operation": operation]
        try JSONSerialization.data(withJSONObject: body).write(to: request)
        try Records.validateControl(request, directory: directory, method: method)
        var wrong = body; wrong["nonce"] = UUID().uuidString
        try JSONSerialization.data(withJSONObject: wrong).write(to: request)
        rejected { try Records.validateControl(request, directory: directory, method: method) }
        if scenario == "capture-follow" {
            wrong = body; wrong["operation"] = "enter-idle"
            try JSONSerialization.data(withJSONObject: wrong).write(to: request)
            try Records.validateControl(request, directory: directory, method: method)
            wrong["operation"] = "arbitrary-command"
            try JSONSerialization.data(withJSONObject: wrong).write(to: request)
            rejected { try Records.validateControl(request, directory: directory, method: method) }
        }
        try fm.removeItem(at: request)
        try fm.createSymbolicLink(at: request, withDestinationURL: auditURL)
        rejected { try Records.validateControl(request, directory: directory, method: method) }
        try fm.removeItem(at: request)
    }
    if scenario == "recovery-success" || scenario == "recovery-refusal" {
        let id = UUID().uuidString
        let request = directory.appendingPathComponent("fixture-control-\(id).request.json")
        var body = ["nonce": String(directory.lastPathComponent.dropFirst("scarecrow-mac-".count)),
            "request_id": id, "scenario": scenario!, "operation": "release-recovery-validation"]
        try JSONSerialization.data(withJSONObject: body).write(to: request)
        try Records.validateControl(request, directory: directory, method: method)
        body["operation"] = "arbitrary-cleanup"
        try JSONSerialization.data(withJSONObject: body).write(to: request)
        rejected { try Records.validateControl(request, directory: directory, method: method) }
        try fm.removeItem(at: request)
    }
    if scenario == "metadata-retry" { try fm.setAttributes([.posixPermissions: 0o500], ofItemAtPath: records.path) }
    try Records.removeRecords(directory: directory, method: method)
    precondition(!fm.fileExists(atPath: records.path))
    try fm.removeItem(at: directory)
}
let routingMethod = "testRootCaptureRoutingSelectionPendingAppliedFailureAndAllReturn"
var route: [String: Any] = ["synthetic_only": true, "qualified": false, "live_audio": false, "revision": 0, "mode": "all", "included": [String](), "excluded": [String](), "state": "unsupported", "control_request_id": NSNull(), "commands": [[String: Any]]()]
try Records.validateRouting(["capture_routing": route], method: "testRootCaptureFollowAndParticipants")
rejected { try Records.validateRouting(["capture_routing": route], method: routingMethod) }
route["revision"] = 3; route["state"] = "active"; route["included"] = ["test.synthetic.music"]; route["control_request_id"] = UUID().uuidString
route["commands"] = [["changes": ["routing_mode": "include"], "revision": 1], ["changes": ["include_bundle_ids": ["test.synthetic.music"]], "revision": 2], ["changes": ["routing_mode": "all"], "revision": 3]]
try Records.validateRouting(["capture_routing": route], method: routingMethod)
rejected { try Records.validateRouting(["capture_routing": route], method: "testRootCaptureFollowAndParticipants") }
var badRoute = route; badRoute["live_audio"] = true; rejected { try Records.validateRouting(["capture_routing": badRoute], method: routingMethod) }
let routeFolder = root.appendingPathComponent("scarecrow-mac-" + UUID().uuidString); try fm.createDirectory(at: routeFolder, withIntermediateDirectories: false); let routeID = UUID().uuidString; let routeControl = routeFolder.appendingPathComponent("fixture-control-\(routeID).request.json")
var routeBody = ["nonce": String(routeFolder.lastPathComponent.dropFirst("scarecrow-mac-".count)), "request_id": routeID, "scenario": "capture-follow", "operation": "routing-active"]; try JSONSerialization.data(withJSONObject: routeBody).write(to: routeControl); try Records.validateControl(routeControl, directory: routeFolder, method: routingMethod); rejected { try Records.validateControl(routeControl, directory: routeFolder, method: "testRootCaptureFollowAndParticipants") }
routeBody["operation"] = "append-late-transcript"; try JSONSerialization.data(withJSONObject: routeBody).write(to: routeControl); rejected { try Records.validateControl(routeControl, directory: routeFolder, method: routingMethod) }
try fm.removeItem(at: routeControl); try fm.removeItem(at: routeFolder)
let remaining = try fm.contentsOfDirectory(atPath: root.path)
precondition(remaining.isEmpty)
print("EIGHT_CASE_FINITE_RECORD_CLEANUP_PASS")
"""
    )
    result = subprocess.run(
        [
            "/usr/bin/swift",
            "-module-cache-path",
            str(ROOT / ".build/native-ui-derived-data/ModuleCache.noindex"),
            str(program),
            str(tmp_path / "cases"),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EIGHT_CASE_FINITE_RECORD_CLEANUP_PASS" in result.stdout
    assert '.filter { $0.lastPathComponent != "recordings" }' in source
    assert "Unbounded evidence payload" in source
    fixture = (
        ROOT / "native/ScarecrowMacUIFixture/ScarecrowMacUIFixtureApp.swift"
    ).read_text()
    renderer = fixture.split("private func renderOwnedContent", 1)[1]
    assert renderer.index("bridge.audit()") < renderer.index(
        "try JSONSerialization.data(withJSONObject: response).write(to: file"
    )


def test_host_cleanup_preserves_unvalidated_remaining_leaves(tmp_path, monkeypatch):
    from scripts import native_mac_ui_gate as gate

    nonce = str(uuid.uuid4()).upper()
    directory = tmp_path / f"scarecrow-mac-{nonce}"
    directory.mkdir()
    foreign = directory / "foreign.txt"
    foreign.write_bytes(b"preserve")
    monkeypatch.setattr(gate, "_process_executable", lambda _: None)
    record = {"nonce": nonce, "directory": str(directory), "pid": 654321}
    with pytest.raises(SystemExit, match="unvalidated remaining"):
        gate.cleanup_owned_fixture(record, tmp_path / "fixture.app", case_root=tmp_path)
    assert foreign.read_bytes() == b"preserve"
    foreign.unlink()
    link = directory / "redirect"
    link.symlink_to(tmp_path)
    with pytest.raises(SystemExit, match="unvalidated remaining"):
        gate.cleanup_owned_fixture(record, tmp_path / "fixture.app", case_root=tmp_path)
    assert link.is_symlink()


def test_retired_runner_ids_are_bounded_and_passed_to_xctestrun():
    from scripts import native_mac_ui_gate as gate

    current = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    retired = "BBBBBBBB-BBBB-4BBB-8BBB-BBBBBBBBBBBB"
    assert gate.parse_retired_run_ids(None, current_run_id=current) == []
    assert gate.parse_retired_run_ids(
        json.dumps([retired]), current_run_id=current
    ) == [retired]
    invalid = [
        "not-json",
        json.dumps({"run_id": retired}),
        json.dumps([current]),
        json.dumps([retired, retired]),
        json.dumps([retired.lower()]),
        json.dumps([str(uuid.UUID(int=index)).upper() for index in range(1, 10)]),
    ]
    for value in invalid:
        with pytest.raises(ValueError):
            gate.parse_retired_run_ids(value, current_run_id=current)
    target = {gate.SCHEME: {"EnvironmentVariables": {"existing": "preserved"}}}
    environment = gate.add_runner_environment(
        target,
        product=Path("/fixture.app"),
        staging=Path("/staging"),
        run_id=current,
        temporary=Path("/protected/tmp"),
        scratch=Path("/protected/tmp/scarecrow-mac-ui-" + current),
        retired_run_ids=[retired],
    )
    assert environment["existing"] == "preserved"
    assert json.loads(environment["SCARECROW_UI_RETIRED_RUN_IDS"]) == [retired]


def test_swift_runner_retirement_removes_only_owned_empty_roots(tmp_path):
    source = (ROOT / "native/ScarecrowMacUITests/RootFixtureEvidence.swift").read_text()
    record_helpers = source.split("    static func recordDirectory(", 1)[1].split(
        "    static func parseRetiredRunIDs(", 1
    )[0]
    retirement_helpers = source.split("    static func parseRetiredRunIDs(", 1)[
        1
    ].split("    static func recordInventory(", 1)[0]
    tail = source.split("    private static func require(", 1)[1]
    program = tmp_path / "retire.swift"
    program.write_text(
        "import Foundation\nimport Darwin\nenum Retire {\n"
        + "    static func recordDirectory("
        + record_helpers
        + "    static func parseRetiredRunIDs("
        + retirement_helpers
        + "    private static func require("
        + tail
        + r"""
let fm = FileManager.default
let temporary = URL(fileURLWithPath: CommandLine.arguments[1]).resolvingSymlinksInPath()
try fm.createDirectory(at: temporary, withIntermediateDirectories: true)
func create(_ id: String, bundle: String = "com.zerodelta.scarecrow.mac.project-root-ui-tests.xctrunner") throws -> URL {
    let run = temporary.appendingPathComponent("scarecrow-mac-ui-\(id)")
    try fm.createDirectory(at: run, withIntermediateDirectories: false)
    for name in ["cases", "ownership", "renders"] {
        try fm.createDirectory(at: run.appendingPathComponent(name), withIntermediateDirectories: false)
    }
    let body = ["run_id": id, "temporary_root": temporary.path, "bundle_id": bundle]
    try JSONSerialization.data(withJSONObject: body).write(to: run.appendingPathComponent("runner.json"))
    return run
}
func rejected(_ body: () throws -> Void) {
    do { try body(); fatalError("Accepted unsafe Runner retirement") } catch {}
}
let current = UUID().uuidString
let cleanID = UUID().uuidString
let clean = try create(cleanID)
let parsed = try Retire.parseRetiredRunIDs("[\"\(cleanID)\"]", currentRunID: current)
let removed = try Retire.retireEmptyRunnerRoots(parsed, currentRunID: current, temporary: temporary)
precondition(removed == [cleanID] && !fm.fileExists(atPath: clean.path))
let alreadyAbsent = try Retire.retireEmptyRunnerRoots([cleanID], currentRunID: current, temporary: temporary)
precondition(alreadyAbsent == [cleanID])
let occupiedID = UUID().uuidString
let occupied = try create(occupiedID)
let foreignLeaf = occupied.appendingPathComponent("cases/foreign")
try Data("keep".utf8).write(to: foreignLeaf)
rejected { _ = try Retire.retireEmptyRunnerRoots([occupiedID], currentRunID: current, temporary: temporary) }
precondition(fm.fileExists(atPath: foreignLeaf.path) && fm.fileExists(atPath: occupied.path))
let symlinkID = UUID().uuidString
let symlinkRun = try create(symlinkID)
let external = temporary.appendingPathComponent("external")
try fm.createDirectory(at: external, withIntermediateDirectories: false)
let sentinel = external.appendingPathComponent("keep")
try Data("keep".utf8).write(to: sentinel)
let renders = symlinkRun.appendingPathComponent("renders")
try fm.removeItem(at: renders)
try fm.createSymbolicLink(at: renders, withDestinationURL: external)
rejected { _ = try Retire.retireEmptyRunnerRoots([symlinkID], currentRunID: current, temporary: temporary) }
let linkValues = try renders.resourceValues(forKeys: [.isSymbolicLinkKey])
precondition(linkValues.isSymbolicLink == true && fm.fileExists(atPath: sentinel.path))
let foreignID = UUID().uuidString
let foreign = try create(foreignID, bundle: "foreign.runner")
rejected { _ = try Retire.retireEmptyRunnerRoots([foreignID], currentRunID: current, temporary: temporary) }
precondition(fm.fileExists(atPath: foreign.appendingPathComponent("runner.json").path))
let currentRun = try create(current)
rejected { _ = try Retire.retireEmptyRunnerRoots([current], currentRunID: current, temporary: temporary) }
precondition(fm.fileExists(atPath: currentRun.path))
rejected { _ = try Retire.parseRetiredRunIDs("[\"\(current)\"]", currentRunID: current) }
print("EMPTY_OWNED_RUNNER_RETIREMENT_PASS")
"""
    )
    temporary = str(tmp_path / "protected" / "tmp")
    if temporary.startswith("/private/var/"):
        temporary = temporary[len("/private") :]
    result = subprocess.run(
        ["/usr/bin/swift", str(program), temporary],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EMPTY_OWNED_RUNNER_RETIREMENT_PASS" in result.stdout


def test_ui_case_lists_agree_across_swift_and_the_gate():
    """The gate's CASES and its two Swift copies are synced by hand; pin them."""
    from scripts import native_mac_ui_gate as gate

    ui_tests = ROOT / "native/ScarecrowMacUITests"
    root_flow = (ui_tests / "ScarecrowMacRootFlowUITests.swift").read_text()
    copies = {
        "RootFixtureEvidence.cases": (
            (ui_tests / "RootFixtureEvidence.swift").read_text(),
            r"static let cases = \[([^\]]*)\]",
        ),
        "writeReceipt cases": (
            root_flow.split("func writeReceipt(", 1)[1],
            r"let cases = \[([^\]]*)\]",
        ),
    }
    for label, (source, pattern) in copies.items():
        found = re.search(pattern, source)
        assert found, f"{label}: no case list found"
        assert sorted(re.findall(r'"(\w+)"', found[1])) == sorted(gate.CASES), label


@pytest.mark.parametrize(
    "case",
    ["testRootLegacyRecoverySuccess", "testRootCaptureFollowAndParticipants"],
)
def test_new_visible_journeys_retain_render_before_completion(case):
    source = (
        ROOT / "native/ScarecrowMacUITests/ScarecrowMacVisibleJourneys.swift"
    ).read_text()
    body = source.split(f"func {case}()", 1)[1].split("\n    func ", 1)[0]
    assert body.index("attach(") < body.index("writeReceipt(completed: true)")
    if case == "testRootCaptureFollowAndParticipants":
        assert "latestSeed.isHittable" not in body and "newest.isHittable" not in body
        assert "ownedWindow.scrollViews.containing" in source
        assert "viewport.frame.contains(rowFrame)" in source
        assert "captureFollowRow(80, in: viewport)" in body
        assert "let newest = captureFollowTail(in: viewport)" in body
        assert "captureFollowRow(82" not in body
        assert 'let text = "Synthetic follow row 082"' in source
        assert 'format: "label CONTAINS %@ OR value CONTAINS %@"' in source
        assert "identifier == %@ AND (label CONTAINS %@ OR value CONTAINS %@)" in source
        assert "assertTranscriptIsAtBottom" in body
        click = body.index('pressApp("scarecrow.mac.liveTranscript.jumpToLatest")')
        rendered = body.index('attach("capture-follow.after-follow-click")', click)
        disappearance = body.index("waitFor(follow, exists: false)", click)
        assert click < rendered < disappearance
    transport = (ROOT / "scripts/native_mac_ui_evidence.py").read_text()
    assert "if not requests or referenced != set(observed):" in transport


@pytest.mark.parametrize(
    "mutation",
    [
        "qualified",
        "live_audio",
        "synthetic_only",
        "revision",
        "mode",
        "included",
        "excluded",
        "state",
        "control",
        "commands",
        "extra",
        "bool_revision",
    ],
)
def test_routing_journey_requires_exact_terminal_synthetic_audit(mutation):
    audit = synthetic_records_audit(ROUTING_CASE)
    route = audit["capture_routing"]
    if mutation in {"qualified", "live_audio"}:
        route[mutation] = True
    elif mutation == "synthetic_only":
        route[mutation] = 1
    elif mutation == "revision":
        route[mutation] = 2
    elif mutation == "bool_revision":
        route["commands"][0]["revision"] = True
    elif mutation in {"included", "excluded"}:
        route[mutation] = ["foreign.bundle"]
    elif mutation in {"mode", "state"}:
        route[mutation] = "pending"
    elif mutation == "control":
        route["control_request_id"] = "foreign"
    elif mutation == "commands":
        route["commands"].reverse()
    else:
        route["foreign"] = True
    with pytest.raises(ValueError):
        evidence.validate_records_audit(audit, ROUTING_CASE)


def test_routing_final_proof_is_method_specific_and_follow_requires_completed_proof():
    audit = synthetic_records_audit(ROUTING_CASE)
    evidence.validate_records_audit(audit, ROUTING_CASE)
    with pytest.raises(ValueError):
        evidence.validate_records_audit(audit, FOLLOW_CASE)
    audit = synthetic_records_audit(FOLLOW_CASE)
    evidence.validate_records_audit(audit, FOLLOW_CASE)
    for route in (routing_audit(True), None):
        audit["capture_routing"] = route
        with pytest.raises(ValueError):
            evidence.validate_records_audit(audit, FOLLOW_CASE)
    audit = synthetic_records_audit(ROUTING_CASE)
    audit["capture_follow"]["appended_rows"] = 2
    with pytest.raises(ValueError):
        evidence.validate_records_audit(audit, ROUTING_CASE)
