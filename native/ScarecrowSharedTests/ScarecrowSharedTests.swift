import CryptoKit
import Foundation
import XCTest
@testable import ScarecrowShared

final class ScarecrowSharedTests: XCTestCase {
    func testDesignSystemUsesExactDarkSemanticTokens() {
        XCTAssertEqual(ScarecrowDesign.Colors.backgroundHex, "#17191c")
        XCTAssertEqual(ScarecrowDesign.Colors.surfaceHex, "#232529")
        XCTAssertEqual(ScarecrowDesign.Colors.primaryTextHex, "#e9e7e2")
        XCTAssertEqual(ScarecrowDesign.Colors.secondaryTextHex, "#a7a6a2")
        XCTAssertEqual(ScarecrowDesign.Colors.mutedTextHex, "#919398")
        XCTAssertEqual(ScarecrowDesign.Colors.accentHex, "#daa520")
        XCTAssertEqual(ScarecrowDesign.Colors.accentStrongHex, "#e8c84a")
        XCTAssertEqual(ScarecrowDesign.Colors.accentInkHex, "#100d0a")
        XCTAssertEqual(ScarecrowDesign.Colors.recordingHex, "#db7059")
        XCTAssertEqual(ScarecrowDesign.Colors.successHex, "#8cb055")
        XCTAssertEqual(ScarecrowDesign.Colors.warningHex, "#da9236")
        XCTAssertEqual(ScarecrowDesign.Colors.errorHex, "#e08872")
        XCTAssertEqual(ScarecrowDesign.Colors.infoHex, "#5b94bf")
        XCTAssertEqual(ScarecrowDesign.Colors.borderHex, "#36393e")
    }

    func testDesignSystemNativeMetrics() {
        XCTAssertEqual(ScarecrowDesign.Metrics.cardCornerRadius, 12)
        XCTAssertEqual(ScarecrowDesign.Metrics.minimumHitTarget, 44)
        XCTAssertGreaterThanOrEqual(ScarecrowDesign.Metrics.minimumHitTarget, 44)
        XCTAssertEqual(ScarecrowDesign.Metrics.recordingCaptureControlDiameter, 72)
        XCTAssertGreaterThanOrEqual(ScarecrowDesign.Metrics.idleCaptureControlDiameter, 144)
    }

    func testDesignSystemExposesASingleSpacingScale() {
        XCTAssertEqual(ScarecrowDesign.Spacing.xs, 4)
        XCTAssertEqual(ScarecrowDesign.Spacing.s, 8)
        XCTAssertEqual(ScarecrowDesign.Spacing.m, 12)
        XCTAssertEqual(ScarecrowDesign.Spacing.l, 16)
        XCTAssertEqual(ScarecrowDesign.Spacing.xl, 24)
        XCTAssertEqual(ScarecrowDesign.Spacing.xxl, 32)
    }

    func testDesignSystemCornerRadiiAreAThreeStepScale() {
        XCTAssertEqual(ScarecrowDesign.Metrics.buttonCornerRadius, 6)
        XCTAssertEqual(ScarecrowDesign.Metrics.controlCornerRadius, 8)
        XCTAssertEqual(ScarecrowDesign.Metrics.cardCornerRadius, 12)
        XCTAssertLessThan(
            ScarecrowDesign.Metrics.buttonCornerRadius,
            ScarecrowDesign.Metrics.controlCornerRadius)
        XCTAssertLessThan(
            ScarecrowDesign.Metrics.controlCornerRadius,
            ScarecrowDesign.Metrics.cardCornerRadius)
    }

    func testSettingsCardContractHasExactlyThreeOrderedCards() {
        XCTAssertEqual(
            ScarecrowDesign.settingsCards.map(\.title),
            ["Device & transfer", "Recordings", "Access"])
        XCTAssertEqual(ScarecrowDesign.settingsCards.count, 3)
    }

    func testRecordingControlUsesExplicitExpandedPresentationState() throws {
        let sourceURL = try XCTUnwrap(
            Bundle(for: Self.self).url(forResource: "ScarecrowDesign", withExtension: "swift"))
        let source = try String(contentsOf: sourceURL, encoding: .utf8)

        XCTAssertTrue(source.contains("public let isExpanded: Bool"))
        XCTAssertTrue(source.contains("isExpanded && !isRecording"))
        XCTAssertFalse(source.contains(".animation("))
    }

    func testNearbyFrameRoundTripAndLimits() throws {
        let frame = try ScarecrowNearbyFrame(
            kind: .audio,
            sequence: 7,
            payload: Data(repeating: 0x5a, count: 4096))
        XCTAssertEqual(try ScarecrowNearbyFrameCodec.decode(ScarecrowNearbyFrameCodec.encode(frame)), frame)

        XCTAssertThrowsError(try ScarecrowNearbyFrame(
            kind: .audio,
            sequence: 0,
            payload: Data(repeating: 0, count: ScarecrowNearbyConstants.maximumFrameBytes + 1)))
        var oversized = Data([0x00, 0x10, 0x00, 0x01])
        oversized.append(0)
        XCTAssertThrowsError(try ScarecrowNearbyFrameCodec.decode(oversized))
    }

    func testNearbyBinaryChunkFitsAfterJSONBase64Framing() throws {
        let payload = Data(repeating: 0x5a, count: ScarecrowNearbyConstants.maximumPayloadBytes)
        let frame = try ScarecrowNearbyFrame(kind: .audio, sequence: 16_383, payload: payload)
        let encoded = try ScarecrowNearbyFrameCodec.encode(frame)

        XCTAssertLessThanOrEqual(encoded.count - 4, ScarecrowNearbyConstants.maximumFrameBytes)
        XCTAssertEqual(try ScarecrowNearbyFrameCodec.decode(encoded), frame)
        XCTAssertThrowsError(try ScarecrowNearbyFrame(
            kind: .audio,
            sequence: 16_383,
            payload: Data(repeating: 0, count: ScarecrowNearbyConstants.maximumPayloadBytes + 1)))
    }

    func testNearbySessionIDsRejectTraversalAbsoluteSeparatorsAndMalformedUUIDs() throws {
        let valid = "00000000-0000-4000-8000-000000000001"
        XCTAssertEqual(try ScarecrowCanonicalSessionID.validate(valid), valid)
        for value in [
            "..", "../escape", "/tmp/escape", "folder\\escape",
            "folder/escape", "folder\u{2215}escape", "not-a-uuid",
            "aaaaaaaa-0000-4000-8000-000000000001".uppercased(),
        ] {
            XCTAssertThrowsError(try ScarecrowCanonicalSessionID.validate(value), value)
        }
    }

    func testNearbyDeadlinesTransitionAndConnectionCapFailClosed() throws {
        let start = Date(timeIntervalSince1970: 100)
        var deadline = ScarecrowNearbyTransferDeadline(
            now: start, handshakeInterval: 2, idleInterval: 3, overallInterval: 10)
        XCTAssertEqual(try deadline.remaining(at: start.addingTimeInterval(1), handshake: true), 1)
        XCTAssertThrowsError(try deadline.remaining(at: start.addingTimeInterval(2), handshake: true))
        deadline.noteActivity(at: start.addingTimeInterval(4))
        XCTAssertEqual(try deadline.remaining(at: start.addingTimeInterval(6), handshake: false), 1)
        XCTAssertThrowsError(try deadline.remaining(at: start.addingTimeInterval(7), handshake: false))
        XCTAssertThrowsError(try deadline.remaining(at: start.addingTimeInterval(10), handshake: false))

        let limiter = ScarecrowNearbyConnectionLimiter(limit: 2)
        let first = try limiter.acquire()
        let second = try limiter.acquire()
        XCTAssertEqual(limiter.activeCount, 2)
        XCTAssertThrowsError(try limiter.acquire()) { XCTAssertEqual($0 as? ScarecrowNearbyError, .connectionLimit) }
        limiter.release(first); limiter.release(second)
        XCTAssertEqual(limiter.activeCount, 0)
    }

    func testNearbyServiceConstantsRemainExact() {
        XCTAssertEqual(ScarecrowNearbyConstants.pairingServiceType, "_scarecrow-pair._tcp")
        XCTAssertEqual(ScarecrowNearbyConstants.transferServiceType, "_scarecrow-xfer._tcp")
        XCTAssertEqual(ScarecrowNearbyConstants.tlsVersionRaw, 0x0303)
        XCTAssertEqual(ScarecrowNearbyConstants.tlsCipherRaw, 0xCCAC)
    }

    func testNearbyContactStorePersistsLastDirectContactWithoutCredentials() {
        let suiteName = "ScarecrowNearbyContactStoreTests-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        let pairID = "pair-contact-test"
        let timestamp = Date(timeIntervalSince1970: 1_753_800_000)
        defer { ScarecrowTestSuite.remove(defaults, suite: suiteName) }

        XCTAssertNil(ScarecrowNearbyContactStore.lastSeen(pairID: pairID, defaults: defaults))
        ScarecrowNearbyContactStore.markSeen(pairID: pairID, at: timestamp, defaults: defaults)
        XCTAssertEqual(ScarecrowNearbyContactStore.lastSeen(pairID: pairID, defaults: defaults), timestamp)
        ScarecrowNearbyContactStore.remove(pairID: pairID, defaults: defaults)
        XCTAssertNil(ScarecrowNearbyContactStore.lastSeen(pairID: pairID, defaults: defaults))
    }

    func testPairingParametersUsePeerToPeerAndAreFresh() {
        let browserParameters = ScarecrowNearbyParameters.pairing()
        let connectionParameters = ScarecrowNearbyParameters.pairing()
        let transferParameters = ScarecrowNearbyParameters.transfer()

        XCTAssertTrue(browserParameters.includePeerToPeer)
        XCTAssertTrue(connectionParameters.includePeerToPeer)
        XCTAssertTrue(transferParameters.includePeerToPeer)
        XCTAssertFalse(browserParameters === connectionParameters)
    }

    func pairingOffer(
        identity: ScarecrowInstallIdentity,
        role: ScarecrowNearbyRole,
        nonce: UInt8,
        deadline: Date
    ) throws -> ScarecrowNearbyPairingOffer {
        try .init(
            role: role,
            installID: identity.installID,
            publicIdentity: identity.publicKeyRaw,
            ephemeralPublicKey: P256.KeyAgreement.PrivateKey().publicKey.rawRepresentation,
            nonce: Data(repeating: nonce, count: 32),
            expiresAt: deadline)
    }
}
