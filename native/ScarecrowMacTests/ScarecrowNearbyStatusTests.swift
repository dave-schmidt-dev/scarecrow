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

    func testReceivingFailureRetainsPhoneRetryAndReleasesFolderChange() throws {
        let suite = "ScarecrowNearbyStatus.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let keychain = ScarecrowNearbyKeychain(
            service: suite, defaults: defaults, useVolatileStore: true)
        let first = URL(fileURLWithPath: "/synthetic-recordings/first")
        let second = URL(fileURLWithPath: "/synthetic-recordings/second")
        let model = ScarecrowMacNearbyViewModel(
            keychain: keychain, recordingsDirectory: first,
            onRecordingCommitted: { XCTFail("Failed transfer published a recording") })
        XCTAssertEqual(model.state, .notPaired)
        XCTAssertFalse(model.isTransferActive)
        model.receiveReceiverStatus("Receiving direct recording")
        XCTAssertEqual(model.status, "Receiving direct recording")
        XCTAssertTrue(model.isTransferActive)
        XCTAssertFalse(model.reconfigure(recordingsDirectory: second))
        XCTAssertEqual(model.recordingsDirectory, first)

        model.receiveReceiverStatus(ScarecrowNearbyReceiver.transferFailureStatus)
        XCTAssertEqual(model.status,
            "Nearby transfer failed. The recording is still on your iPhone. Retry Nearby from your iPhone.")
        XCTAssertEqual(model.state, .notPaired, "Transfer failure must not invent pairing state")
        XCTAssertFalse(model.isTransferActive)
        XCTAssertFalse(model.status.contains("iCloud"))
        XCTAssertTrue(model.reconfigure(recordingsDirectory: second))
        XCTAssertEqual(model.recordingsDirectory, second)
        model.receiveReceiverStatus(ScarecrowNearbyReceiver.transferFailureStatus)
        XCTAssertFalse(model.isTransferActive)
        XCTAssertTrue(model.reconfigure(recordingsDirectory: first))
    }
}
