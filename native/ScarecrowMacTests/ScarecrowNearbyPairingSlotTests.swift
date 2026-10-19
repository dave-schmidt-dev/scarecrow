import XCTest
@testable import ScarecrowMac

/// A silent or stalled pairing peer must lose the only pairing slot after the
/// handshake lease, not hold it for the whole two-minute window.
final class ScarecrowNearbyPairingSlotTests: XCTestCase {
    private let silentPeer = NSObject()
    private let realPhone = NSObject()
    private let start = Date(timeIntervalSince1970: 1_000_000)
    private var window: Date { start.addingTimeInterval(120) }

    private func id(_ object: NSObject) -> ObjectIdentifier { ObjectIdentifier(object) }

    func testSilentPeerBlocksOthersOnlyUntilTheHandshakeLeaseLapses() {
        var slot = ScarecrowNearbyPairingSlot()
        XCTAssertTrue(slot.admit(id(silentPeer), now: start, window: window, handshake: 10))
        XCTAssertFalse(slot.admit(id(realPhone), now: start.addingTimeInterval(9), window: window, handshake: 10))
        XCTAssertFalse(slot.isExpired(id(silentPeer), now: start.addingTimeInterval(9)))

        let afterLease = start.addingTimeInterval(10)
        XCTAssertTrue(slot.isExpired(id(silentPeer), now: afterLease))
        XCTAssertTrue(slot.admit(id(realPhone), now: afterLease, window: window, handshake: 10))
        XCTAssertEqual(slot.holder, id(realPhone))
        XCTAssertEqual(slot.leaseDeadline, afterLease.addingTimeInterval(10))
    }

    func testLateReleaseFromAnEvictedPeerKeepsTheNewHolder() {
        var slot = ScarecrowNearbyPairingSlot()
        XCTAssertTrue(slot.admit(id(silentPeer), now: start, window: window, handshake: 10))
        XCTAssertTrue(slot.admit(id(realPhone), now: start.addingTimeInterval(11), window: window, handshake: 10))
        slot.release(id(silentPeer))
        XCTAssertEqual(slot.holder, id(realPhone))
        XCTAssertFalse(slot.isExpired(id(realPhone), now: start.addingTimeInterval(12)))
        XCTAssertTrue(slot.isExpired(id(silentPeer), now: start.addingTimeInterval(12)))
    }

    func testVerifiedRevealExtendsTheLeaseToTheWindowForTheHumanCodeCheck() {
        var slot = ScarecrowNearbyPairingSlot()
        XCTAssertTrue(slot.admit(id(realPhone), now: start, window: window, handshake: 10))
        XCTAssertTrue(slot.extend(id(realPhone), now: start.addingTimeInterval(2), window: window))
        XCTAssertEqual(slot.lease(for: id(realPhone)), window)
        XCTAssertFalse(slot.admit(id(silentPeer), now: start.addingTimeInterval(60), window: window, handshake: 10))
        XCTAssertTrue(slot.isExpired(id(realPhone), now: window))
    }

    func testLapsedOrForeignLeaseCannotBeExtended() {
        var slot = ScarecrowNearbyPairingSlot()
        XCTAssertTrue(slot.admit(id(silentPeer), now: start, window: window, handshake: 10))
        XCTAssertFalse(slot.extend(id(realPhone), now: start.addingTimeInterval(1), window: window))
        XCTAssertFalse(slot.extend(id(silentPeer), now: start.addingTimeInterval(10), window: window))
        XCTAssertNil(slot.lease(for: id(realPhone)))
    }

    func testNoAdmissionOutsideTheWindowAndLeaseNeverOutlivesIt() {
        var slot = ScarecrowNearbyPairingSlot()
        XCTAssertFalse(slot.admit(id(realPhone), now: start, window: nil, handshake: 10))
        XCTAssertFalse(slot.admit(id(realPhone), now: window, window: window, handshake: 10))
        let nearEnd = window.addingTimeInterval(-3)
        XCTAssertTrue(slot.admit(id(realPhone), now: nearEnd, window: window, handshake: 10))
        XCTAssertEqual(slot.leaseDeadline, window)
    }
}
