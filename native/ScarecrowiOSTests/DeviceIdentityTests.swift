import XCTest

/// R4.1's write-side rule, on the device side: **never stamp an id that was not
/// persisted.**  An in-memory-only id matches nothing on the next read, so under
/// INV-5's protect-when-unsure bias the session is not merely uncleanable but
/// invisible — dropped from recovery, reporting and cleanup at once.  A missing
/// id degrades to the legacy shape and is evaluated locally, which is the
/// truthful reading for a session that really is local.
final class DeviceIdentityTests: XCTestCase {
    private var suiteName: String!
    private var defaults: UserDefaults!

    override func setUpWithError() throws {
        suiteName = "scarecrow-ios-tests-\(UUID().uuidString)"
        defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
    }

    override func tearDownWithError() throws {
        UserDefaults.standard.removePersistentDomain(forName: suiteName)
    }

    func testAMintedIdIsStableAcrossCalls() throws {
        let first = try XCTUnwrap(DeviceIdentity.stableID(defaults: defaults))
        XCTAssertNotNil(UUID(uuidString: first), "the id is opaque, not derived from the device")
        XCTAssertEqual(DeviceIdentity.stableID(defaults: defaults), first)
    }

    func testAnIdThatCouldNotBeConfirmedOnDiskIsNotReturned() {
        XCTAssertNil(DeviceIdentity.stableID(defaults: UnwritableDefaults(suiteName: suiteName)!))
    }

    /// The failure that matters is *silent*: `set` reports nothing, and reading
    /// the key straight back is answered from the in-memory cache, so the naive
    /// implementation cannot tell a persisted id from a volatile one.
    func testTheVolatileIdIsNotLeftBehindForALaterRunToFind() {
        _ = DeviceIdentity.stableID(defaults: UnwritableDefaults(suiteName: suiteName)!)
        XCTAssertNil(defaults.string(forKey: "dev.zdelta.scarecrow.device-id"))
    }
}

/// A store whose writes never reach disk.  Overriding `synchronize()` is the
/// only way to reproduce it: the real condition (protected data unavailable, no
/// space, a corrupt preferences file) is invisible through every other API.
private final class UnwritableDefaults: UserDefaults {
    override func synchronize() -> Bool { false }
}
