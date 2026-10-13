import Foundation
import XCTest

@MainActor
extension ScarecrowMacRootFlowUITests {
    private var recoverySuccessSession: String { "2026-10-08_12-00-03" }
    private var manualReviewSession: String { "2026-10-08_12-00-05" }

    func testRootLegacyRecoverySuccess() throws {
        try launch(scenario: "recovery-success")
        try openLegacyRecording(recoverySuccessSession, recoveryCount: 2)
        let beforeConfirmation = try recoveryAudit(try audit(), sessionID: recoverySuccessSession)
        let originalReconciliation = try XCTUnwrap(
            beforeConfirmation["marker_reconciliation"] as? [String: Any])
        pressApp("scarecrow.recording.recovery")
        let confirm = appElement("scarecrow.recording.recovery.confirm")
        waitFor(confirm, exists: true)
        waitFor(appText(containing: "does not resume that old decision"), exists: true)
        assertRecoveryCommandCount(0)
        pressApp("scarecrow.recording.recovery.cancel")
        waitFor(confirm, exists: false)
        assertRecoveryCommandCount(0)
        let afterCancel = try recoveryAudit(try audit(), sessionID: recoverySuccessSession)
        let cancelledReconciliation = try XCTUnwrap(
            afterCancel["marker_reconciliation"] as? [String: Any])
        XCTAssertEqual(try JSONSerialization.data(withJSONObject: cancelledReconciliation, options: [.sortedKeys]),
                       try JSONSerialization.data(withJSONObject: originalReconciliation, options: [.sortedKeys]),
                       "Cancel must leave the exact inspected marker and checkpoint state untouched")

        pressApp("scarecrow.recording.recovery")
        waitFor(confirm, exists: true)
        assertRecoveryCommandCount(0)
        pressApp("scarecrow.recording.recovery.confirm")
        try assertRecoveryAdmissionPending(sessionID: recoverySuccessSession,
            originalDigest: try XCTUnwrap(beforeConfirmation["selected_marker_sha256"] as? String))
        attach("recovery.success.pending")
        try releaseRecoveryValidation(scenario: "recovery-success")
        waitForAudit {
            guard let recovery = $0["recovery"] as? [String: Any] else { return false }
            return recovery["pipeline_finished"] as? Bool == true
                && recovery["success"] as? Bool == true
        }
        let result = try recoveryAudit(try audit(), sessionID: recoverySuccessSession)
        XCTAssertEqual(result["command_count"] as? Int, 1)
        XCTAssertEqual(result["confirmed_command_count"] as? Int, 1)
        XCTAssertEqual(result["pipeline_finished"] as? Bool, true)
        XCTAssertEqual(result["success"] as? Bool, true)
        XCTAssertEqual(result["selected_marker_sha256"] as? String,
                       (result["marker_reconciliation"] as? [String: Any])?["active_before_sha256"] as? String,
                       "Confirmed reprocess must send the exact inspected marker digest")
        let reconciliation = try XCTUnwrap(result["marker_reconciliation"] as? [String: Any])
        XCTAssertTrue(try XCTUnwrap(reconciliation["active_claimed_sha256"] as? String).count == 64)
        XCTAssertTrue(try XCTUnwrap(reconciliation["pipeline_created_sha256"] as? String).count == 64)
        XCTAssertEqual(reconciliation["active_after_present"] as? Bool, false)
        XCTAssertEqual(reconciliation["pipeline_after_present"] as? Bool, false)
        XCTAssertNil(reconciliation["active_after_sha256"] as? String)
        XCTAssertNil(reconciliation["pipeline_after_sha256"] as? String)
        assertExactRecoveryCommand(result, sessionID: recoverySuccessSession)
        let remainingNotice = appElement("scarecrow.recovery.notice")
        waitFor(remainingNotice, exists: true)
        waitFor(appText(containing: "1 interrupted legacy recording needs review"), exists: true)
        waitFor(appText(containing: "Some require manual review because their evidence is incomplete"),
               exists: true)
        pressApp("scarecrow.recovery.review-recordings")
        let manualRow = appElement("scarecrow.recordings.row.\(manualReviewSession).open")
        waitFor(manualRow, exists: true)
        attach("recovery.success.manual-review-remains")
        let beforeCleanup = try audit()
        let partialPath = "recordings/\(manualReviewSession)/audio.wav.partial"
        let markerPath = "recordings/\(manualReviewSession)/.active"
        let partialBefore = try XCTUnwrap(recordManifestEntry(beforeCleanup, path: partialPath))
        let markerBefore = try XCTUnwrap(recordManifestEntry(beforeCleanup, path: markerPath))
        let cleanupID = try writeFixtureControl(
            scenario: "recovery-success", operation: "remove-manual-fixture-marker")
        waitForAudit {
            let cleanup = $0["manual_marker_cleanup"] as? [String: Any]
            return cleanup?["request_id"] as? String == cleanupID
                && cleanup?["removed"] as? Bool == true
                && cleanup?["after_present"] as? Bool == false
        }
        let cleaned = try audit()
        let cleanup = try XCTUnwrap(cleaned["manual_marker_cleanup"] as? [String: Any])
        XCTAssertEqual(cleanup["before_sha256"] as? String, markerBefore["sha256"] as? String)
        XCTAssertNil(cleanup["resulting_marker_sha256"] as? String)
        XCTAssertNil(recordManifestEntry(cleaned, path: markerPath))
        let partialAfter = try XCTUnwrap(recordManifestEntry(cleaned, path: partialPath))
        XCTAssertEqual(partialAfter["sha256"] as? String, partialBefore["sha256"] as? String,
                       "Fixture cleanup must preserve the incomplete audio bytes")
        XCTAssertEqual(partialAfter["size"] as? Int, partialBefore["size"] as? Int)
        pressApp("scarecrow.recordings.refresh")
        waitFor(manualRow, exists: false)
        pressApp("scarecrow.nav.capture")
        waitFor(remainingNotice, exists: false)
        XCTAssertTrue(appElement("scarecrow.page.capture").exists,
                      "Successful refresh returns to Capture without a stale recovery notice")
        attach("recovery.success.notice-cleared")
        try writeReceipt(completed: true)
    }

    private func openLegacyRecording(_ sessionID: String, recoveryCount: Int) throws {
        if !appElement("scarecrow.page.capture").exists { pressApp("scarecrow.nav.capture") }
        let notice = appElement("scarecrow.recovery.notice")
        waitFor(notice, exists: true)
        let noticeText = recoveryCount == 1 ? "1 interrupted legacy recording needs review"
            : "\(recoveryCount) interrupted legacy recordings need review"
        waitFor(appText(containing: noticeText), exists: true)
        assertRecoveryCommandCount(0)
        pressApp("scarecrow.recovery.review-recordings")
        XCTAssertEqual(appElement("scarecrow.recordings.filter").value as? String, "Needs recovery")
        let row = appElement("scarecrow.recordings.row.\(sessionID).open")
        waitFor(row, exists: true)
        assertRecoveryCommandCount(0)
        row.click()
        attachTreeOnly("recovery.detail.before-button-lookup")
        waitFor(appElement("scarecrow.recording.recovery"), exists: true)
        assertRecoveryCommandCount(0)
    }

    private func assertRecoveryAdmissionPending(sessionID: String, originalDigest: String) throws {
        let progress = appElement("scarecrow.recovery.admission-progress")
        waitFor(progress, exists: true)
        XCTAssertTrue((progress.label + " " + String(describing: progress.value ?? ""))
            .contains("Checking recording for reprocessing"))
        attachTreeOnly("recovery.admission-pending")
        XCTAssertFalse(appElement("scarecrow.captureRing").isEnabled,
                       "Recording start must remain disabled during legacy admission")

        waitForAudit {
            guard let recovery = $0["recovery"] as? [String: Any] else { return false }
            return recovery["command_count"] as? Int == 1
                && recovery["admission_pending"] as? Bool == true
        }
        let current = try audit()
        let recovery = try recoveryAudit(current, sessionID: sessionID)
        XCTAssertEqual(recovery["confirmed_command_count"] as? Int, 1)
        XCTAssertEqual(recovery["selected_marker_sha256"] as? String, originalDigest)
        let entry = try XCTUnwrap(recordManifestEntry(
            current, path: "recordings/\(sessionID)/.active"))
        XCTAssertEqual(entry["sha256"] as? String, originalDigest,
                       "The fixture must preserve selected marker bytes while admission is pending")
        assertExactRecoveryCommand(recovery, sessionID: sessionID)
    }

    private func releaseRecoveryValidation(scenario: String) throws {
        let requestID = try writeFixtureControl(
            scenario: scenario, operation: "release-recovery-validation")
        waitForAudit {
            let release = $0["recovery_validation_release"] as? [String: Any]
            let recovery = $0["recovery"] as? [String: Any]
            return release?["request_id"] as? String == requestID
                && release?["released"] as? Bool == true
                && recovery?["admission_pending"] as? Bool == false
        }
    }

    private func writeFixtureControl(scenario: String, operation: String) throws -> String {
        let requestID = UUID().uuidString
        let url = try fixtureDirectory().appendingPathComponent(
            "fixture-control-\(requestID).request.json")
        XCTAssertFalse(FileManager.default.fileExists(atPath: url.path))
        let request = ["nonce": fixtureNonce, "request_id": requestID,
                       "scenario": scenario, "operation": operation]
        let bytes = try JSONSerialization.data(withJSONObject: request, options: [.sortedKeys])
        XCTAssertLessThanOrEqual(bytes.count, 4096)
        try bytes.write(to: url, options: .atomic)
        return requestID
    }

    private func recoveryAudit(_ audit: [String: Any], sessionID: String) throws -> [String: Any] {
        let result = try XCTUnwrap(audit["recovery"] as? [String: Any])
        XCTAssertEqual(result["session_id"] as? String, sessionID)
        return result
    }

    private func recordManifestEntry(_ audit: [String: Any], path: String) -> [String: Any]? {
        (audit["records_manifest"] as? [[String: Any]])?.first { $0["path"] as? String == path }
    }

    private func assertExactRecoveryCommand(_ recovery: [String: Any], sessionID: String,
                                            file: StaticString = #filePath, line: UInt = #line) {
        let commands = recovery["commands"] as? [[String: Any]]
        XCTAssertEqual(commands?.count, 1, file: file, line: line)
        XCTAssertEqual(commands?.first?["name"] as? String, "recover", file: file, line: line)
        let payload = commands?.first?["payload"] as? [String: String]
        XCTAssertEqual(payload?["session_dir"], sessionID, file: file, line: line)
        XCTAssertEqual(payload?["action"], "reprocess_legacy", file: file, line: line)
        XCTAssertEqual(payload?["expected_marker_digest"], recovery["selected_marker_sha256"] as? String,
                       "The command must carry the exact selected marker digest", file: file, line: line)
        XCTAssertEqual(payload?.count, 3, file: file, line: line)
    }

    private func assertRecoveryCommandCount(_ expected: Int, file: StaticString = #filePath,
                                           line: UInt = #line) {
        waitForAudit({ audit in
            (audit["recovery"] as? [String: Any])?["command_count"] as? Int == expected
        }, file: file, line: line)
    }

    private func waitForAudit(_ condition: ([String: Any]) -> Bool,
                              file: StaticString = #filePath, line: UInt = #line) {
        let deadline = Date().addingTimeInterval(10)
        while Date() < deadline {
            if let audit = currentAudit(), condition(audit) { return }
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.05))
        }
        XCTFail(
                       "Fixture audit did not reach the requested state", file: file, line: line)
    }

    private func currentAudit() -> [String: Any]? {
        guard let directory = try? fixtureDirectory(),
              let data = try? Data(contentsOf: directory.appendingPathComponent("audit.json")) else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }

    private func waitFor(_ item: XCUIElement, exists: Bool,
                         file: StaticString = #filePath, line: UInt = #line) {
        let expectation = XCTNSPredicateExpectation(
            predicate: NSPredicate(format: "exists == %@", NSNumber(value: exists)), object: item)
        XCTAssertEqual(XCTWaiter.wait(for: [expectation], timeout: 10), .completed,
                       "Expected UI element existence=\(exists): \(item)", file: file, line: line)
    }

}
