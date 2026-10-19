import XCTest
@testable import ScarecrowMac

/// A paired peer must not be able to fill the disk: phone imports share one
/// aggregate reservation against the volume's free space minus a floor.
final class ScarecrowImportQuotaTests: XCTestCase {
    private let gib: Int64 = 1_024 * 1_024 * 1_024

    private func quota(available: Int64, floor: Int64) -> ScarecrowMacImportQuota {
        ScarecrowMacImportQuota(floorBytes: floor) { available }
    }

    func testPackageThatWouldCrossTheFloorIsRefused() {
        let quota = quota(available: 10 * gib, floor: 5 * gib)
        // Stage plus canonical copy: 3 GiB declared needs 6 GiB, leaving 4 < 5.
        XCTAssertThrowsError(try quota.reserve(audioBytes: 3 * gib, eventsBytes: nil)) { error in
            XCTAssertEqual(
                error as? ScarecrowMacImportQuotaError,
                ScarecrowMacImportQuotaError(requiredBytes: 11 * gib, availableBytes: 10 * gib))
            XCTAssertTrue(error.localizedDescription.contains("free disk space"))
        }
        XCTAssertEqual(quota.reservedBytes, 0)
        XCTAssertNoThrow(try quota.reserve(audioBytes: 2 * gib, eventsBytes: gib / 2))
    }

    func testConcurrentTransfersAccumulateAndReleaseFreesSpace() throws {
        let quota = quota(available: 12 * gib, floor: 4 * gib)
        let first = try quota.reserve(audioBytes: 2 * gib, eventsBytes: nil)
        XCTAssertEqual(quota.reservedBytes, 4 * gib)
        let second = try quota.reserve(audioBytes: 2 * gib, eventsBytes: nil)
        XCTAssertEqual(quota.reservedBytes, 8 * gib)
        XCTAssertThrowsError(try quota.reserve(audioBytes: 1, eventsBytes: nil))

        quota.release(first)
        XCTAssertEqual(quota.reservedBytes, 4 * gib)
        let third = try quota.reserve(audioBytes: 2 * gib, eventsBytes: nil)
        quota.release(second)
        quota.release(third)
        quota.release(third)
        XCTAssertEqual(quota.reservedBytes, 0)
    }

    func testOverflowingOrNegativeDeclarationsAreRefusedWithoutTrapping() {
        let quota = quota(available: .max, floor: 0)
        XCTAssertThrowsError(try quota.reserve(audioBytes: .max, eventsBytes: 1))
        XCTAssertThrowsError(try quota.reserve(audioBytes: .max / 2 + 1, eventsBytes: nil))
        XCTAssertThrowsError(try quota.reserve(audioBytes: -1, eventsBytes: nil))
        XCTAssertThrowsError(try quota.reserve(audioBytes: 1, eventsBytes: -1))
        XCTAssertEqual(quota.reservedBytes, 0)
    }

    func testCapacityReadFailureRefusesTheImport() {
        let quota = ScarecrowMacImportQuota(floorBytes: 0) { throw CocoaError(.fileReadUnknown) }
        XCTAssertThrowsError(try quota.reserve(audioBytes: 1, eventsBytes: nil))
        XCTAssertEqual(quota.reservedBytes, 0)
    }

    func testRealCapacityReadsTheNearestExistingAncestor() throws {
        let missing = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-quota-\(UUID().uuidString)/library", isDirectory: true)
        XCTAssertGreaterThan(try ScarecrowMacImportQuota.availableCapacity(near: missing), 0)
        XCTAssertFalse(FileManager.default.fileExists(atPath: missing.path))
    }
}
