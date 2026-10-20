import XCTest
@_spi(Testing) import ScarecrowShared
@_spi(Testing) @testable import ScarecrowMac

@MainActor
final class ScarecrowNearbyStatusTests: XCTestCase {
    func testDefaultKeychainUnderXCTestNeverPersists() throws {
        // A persisted read would hit the installed app's Keychain item and prompt.
        let first = try ScarecrowMacNearbyViewModel.defaultKeychain().loadOrCreateIdentity()
        let second = try ScarecrowMacNearbyViewModel.defaultKeychain().loadOrCreateIdentity()
        XCTAssertNotEqual(first.installID, second.installID)
    }

    private func makeModel(_ directory: URL) throws -> (ScarecrowMacNearbyViewModel, () -> Void) {
        let suite = "ScarecrowNearbyStatus.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        let keychain = ScarecrowNearbyKeychain(
            service: suite, defaults: defaults, useVolatileStore: true)
        let model = ScarecrowMacNearbyViewModel(
            keychain: keychain, recordingsDirectory: directory,
            onRecordingCommitted: { XCTFail("Failed transfer published a recording") })
        return (model, { ScarecrowTestSuite.remove(defaults, suite: suite) })
    }

    func testReceivingFailureRetainsPhoneRetryAndReleasesFolderChange() throws {
        let first = URL(fileURLWithPath: "/synthetic-recordings/first")
        let second = URL(fileURLWithPath: "/synthetic-recordings/second")
        let (model, cleanup) = try makeModel(first)
        defer { cleanup() }
        XCTAssertEqual(model.state, .notPaired)
        XCTAssertFalse(model.isTransferActive)
        model.receive(.receiving)
        XCTAssertEqual(model.status, "Receiving direct recording")
        XCTAssertTrue(model.isTransferActive)
        XCTAssertFalse(model.reconfigure(recordingsDirectory: second))
        XCTAssertEqual(model.recordingsDirectory, first)

        model.receive(.failed(error: "Nearby idle transfer timed out."))
        XCTAssertEqual(model.status,
            "Nearby transfer failed. The recording is still on your iPhone. Retry Nearby from your iPhone.")
        XCTAssertFalse(model.status.contains("timed out"), "Error text goes to the log, not the status")
        XCTAssertEqual(model.state, .notPaired, "Transfer failure must not invent pairing state")
        XCTAssertFalse(model.isTransferActive)
        XCTAssertFalse(model.status.contains("iCloud"))
        XCTAssertTrue(model.reconfigure(recordingsDirectory: second))
        XCTAssertEqual(model.recordingsDirectory, second)
        model.receive(.failed(error: "again"))
        XCTAssertFalse(model.isTransferActive)
        XCTAssertTrue(model.reconfigure(recordingsDirectory: first))
    }

    /// Regression for R12: a rejected package left the folder change blocked
    /// until restart, because the status text matched no inactive case.
    func testRejectedTransferReleasesActiveState() throws {
        let first = URL(fileURLWithPath: "/synthetic-recordings/first")
        let (model, cleanup) = try makeModel(first)
        defer { cleanup() }
        model.receive(.verifying)
        XCTAssertTrue(model.isTransferActive, "Verifying is the first step of a transfer")
        model.receive(.receiving)
        model.receive(.committing("Writing recording"))
        XCTAssertTrue(model.isTransferActive)
        XCTAssertEqual(model.status, "Writing recording")
        model.receive(.rejected(reason: "The received package failed canonical validation"))
        XCTAssertFalse(model.isTransferActive)
        XCTAssertEqual(model.status, "Direct recording rejected; source bytes retained on iPhone")
        XCTAssertTrue(model.reconfigure(recordingsDirectory: URL(fileURLWithPath: "/synthetic-recordings/second")))
    }

    func testBusyAndStatusNotesLeaveTransferActivityUnchanged() throws {
        let (model, cleanup) = try makeModel(URL(fileURLWithPath: "/synthetic-recordings/first"))
        defer { cleanup() }
        model.receive(.receiving)
        model.receive(.receiverBusy)
        XCTAssertTrue(model.isTransferActive)
        model.receiveReceiverStatus("Wait for the current direct transfer to finish before changing folders.")
        XCTAssertTrue(model.isTransferActive)
        model.receive(.listenerPaused)
        XCTAssertFalse(model.isTransferActive)
        model.receiveReceiverStatus("Receiving direct recording")
        XCTAssertFalse(model.isTransferActive, "Status text alone never marks a transfer active")
    }

    func testEveryTerminalEventClearsTransferActivity() {
        let terminal: [ScarecrowNearbyReceiverEvent] = [
            .listenerReady, .listenerStopped, .listenerPaused, .committed,
            .rejected(reason: "x"), .failed(error: "y"),
        ]
        for event in terminal {
            XCTAssertEqual(event.transferActivity, false, "\(event)")
            XCTAssertFalse(event.statusText.isEmpty)
        }
    }

    func testUndecodableVerifiedEventsAreATerminalContentErrorAndHealthyEventsPass() throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("nearby-events-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let poisoned = directory.appendingPathComponent("poisoned.jsonl")
        try Data(#"{"type":"transcript","text":"hi","elapsed":\#(Int.max)}"#.utf8).write(to: poisoned)
        let healthy = directory.appendingPathComponent("healthy.jsonl")
        try Data(#"{"type":"transcript","text":"hi","elapsed":3}"#.utf8).write(to: healthy)

        let error = try ScarecrowNearbyReceiverRuntime.eventsContentError(at: poisoned)
        XCTAssertEqual(error as? ScarecrowEventDecodingError, .invalidMetadata("elapsed"))
        XCTAssertNil(try ScarecrowNearbyReceiverRuntime.eventsContentError(at: healthy))
        XCTAssertThrowsError(
            try ScarecrowNearbyReceiverRuntime.eventsContentError(at: directory.appendingPathComponent("missing.jsonl")),
            "a read failure is not a content verdict")
    }
}
