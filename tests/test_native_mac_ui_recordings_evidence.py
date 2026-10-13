"""Headless finite recording evidence guards; no GUI or recording payload export."""

# ruff: noqa: E501 - embedded executable Swift declarations

import copy
import hashlib
import importlib.util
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
    "case",
    [
        "testRootHelpFocusRecovery",
        *evidence.SCENARIOS,
    ],
)
def test_case_hash_only_audit_acceptance(case):
    evidence.validate_records_audit(synthetic_records_audit(case), case)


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


def test_actual_swift_record_inventory_and_seven_case_cleanup(tmp_path):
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
    "testRootLegacyRecoverySuccess", "testRootLegacyRecoveryRefusal"]
for method in cases {
    let directory = root.appendingPathComponent("scarecrow-mac-\(UUID().uuidString)")
    try fm.createDirectory(at: directory, withIntermediateDirectories: false)
    let records = directory.appendingPathComponent("recordings")
    let scenario = Records.scenarios[method]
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
    if scenario == "metadata-retry" || scenario == "recovery-success" {
        let id = UUID().uuidString
        let request = directory.appendingPathComponent("fixture-control-\(id).request.json")
        let operation = scenario == "metadata-retry" ? "release-metadata-blocker" : "remove-manual-fixture-marker"
        let body = ["nonce": String(directory.lastPathComponent.dropFirst("scarecrow-mac-".count)), "request_id": id, "scenario": scenario!, "operation": operation]
        try JSONSerialization.data(withJSONObject: body).write(to: request)
        try Records.validateControl(request, directory: directory, method: method)
        var wrong = body; wrong["nonce"] = UUID().uuidString
        try JSONSerialization.data(withJSONObject: wrong).write(to: request)
        rejected { try Records.validateControl(request, directory: directory, method: method) }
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
let remaining = try fm.contentsOfDirectory(atPath: root.path)
precondition(remaining.isEmpty)
print("SEVEN_CASE_FINITE_RECORD_CLEANUP_PASS")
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
    assert "SEVEN_CASE_FINITE_RECORD_CLEANUP_PASS" in result.stdout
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


@pytest.mark.parametrize("case", ["testRootLegacyRecoverySuccess"])
def test_new_visible_journeys_retain_render_before_completion(case):
    source = (
        ROOT / "native/ScarecrowMacUITests/ScarecrowMacVisibleJourneys.swift"
    ).read_text()
    body = source.split(f"func {case}()", 1)[1].split("\n    func ", 1)[0]
    assert body.index("attach(") < body.index("writeReceipt(completed: true)")
    transport = (ROOT / "scripts/native_mac_ui_evidence.py").read_text()
    assert "if not requests or referenced != set(observed):" in transport
