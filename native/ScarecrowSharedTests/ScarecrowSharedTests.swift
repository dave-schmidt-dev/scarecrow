import CloudKit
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

    func testNearbySignedHelloRejectsIdentityRolePairNonceReplayAndTamper() throws {
        let sessionID = "20000000-0000-4000-8000-000000000001"
        let tamperedSessionID = "20000000-0000-4000-8000-000000000002"
        let phone = ScarecrowInstallIdentity.make()
        let mac = ScarecrowInstallIdentity.make()
        let phonePair = try ScarecrowNearbyPairRecord(
            pairID: "pair-1",
            peerInstallID: mac.installID,
            peerPublicIdentity: mac.publicKeyRaw,
            psk: Data(repeating: 1, count: 32),
            pskIdentity: Data(repeating: 2, count: 24))
        let localNonce = Data(repeating: 3, count: 32)
        let peerNonce = Data(repeating: 4, count: 32)
        let hello = try ScarecrowNearbyHello.make(
            role: .mac,
            identity: mac,
            pairID: "pair-1",
            sessionID: sessionID,
            nonce: peerNonce,
            peerNonce: localNonce,
            transcriptDigest: String(repeating: "a", count: 64))
        XCTAssertEqual(hello.version, 1)
        var consumed = Set<Data>()
        try hello.validate(
            pair: phonePair,
            expectedRole: .mac,
            expectedSessionID: sessionID,
            expectedPeerNonce: localNonce,
            consumedNonces: &consumed)
        XCTAssertThrowsError(try hello.validate(
            pair: phonePair,
            expectedRole: .mac,
            expectedSessionID: sessionID,
            expectedPeerNonce: localNonce,
            consumedNonces: &consumed)) { XCTAssertEqual($0 as? ScarecrowNearbyError, .replay) }

        var fresh = Set<Data>()
        XCTAssertThrowsError(try hello.validate(
            pair: phonePair,
            expectedRole: .phone,
            expectedSessionID: sessionID,
            expectedPeerNonce: localNonce,
            consumedNonces: &fresh)) { XCTAssertEqual($0 as? ScarecrowNearbyError, .wrongRole) }
        XCTAssertThrowsError(try hello.validate(
            pair: phonePair,
            expectedRole: .mac,
            expectedSessionID: sessionID,
            expectedPeerNonce: Data(repeating: 8, count: 32),
            consumedNonces: &fresh)) { XCTAssertEqual($0 as? ScarecrowNearbyError, .nonceMismatch) }

        let wrongPair = try ScarecrowNearbyPairRecord(
            pairID: "pair-2",
            peerInstallID: mac.installID,
            peerPublicIdentity: mac.publicKeyRaw,
            psk: Data(repeating: 1, count: 32),
            pskIdentity: Data(repeating: 2, count: 24))
        XCTAssertThrowsError(try hello.validate(
            pair: wrongPair,
            expectedRole: .mac,
            expectedSessionID: sessionID,
            expectedPeerNonce: localNonce,
            consumedNonces: &fresh)) { XCTAssertEqual($0 as? ScarecrowNearbyError, .wrongPair) }

        let spoofed = try ScarecrowNearbyPairRecord(
            pairID: "pair-1",
            peerInstallID: mac.installID,
            peerPublicIdentity: phone.publicKeyRaw,
            psk: Data(repeating: 1, count: 32),
            pskIdentity: Data(repeating: 2, count: 24))
        XCTAssertThrowsError(try hello.validate(
            pair: spoofed,
            expectedRole: .mac,
            expectedSessionID: sessionID,
            expectedPeerNonce: localNonce,
            consumedNonces: &fresh)) { XCTAssertEqual($0 as? ScarecrowNearbyError, .identityMismatch) }

        let tampered = ScarecrowNearbyHello(
            version: hello.version,
            role: hello.role,
            installID: hello.installID,
            publicIdentity: hello.publicIdentity,
            pairID: hello.pairID,
            sessionID: tamperedSessionID,
            nonce: hello.nonce,
            peerNonce: hello.peerNonce,
            transcriptDigest: hello.transcriptDigest,
            signature: hello.signature)
        XCTAssertThrowsError(try tampered.validate(
            pair: phonePair,
            expectedRole: .mac,
            expectedSessionID: tamperedSessionID,
            expectedPeerNonce: localNonce,
            consumedNonces: &fresh)) { XCTAssertEqual($0 as? ScarecrowNearbyError, .signatureInvalid) }
    }

    func testNearbyPairingTranscriptIsRoleIndependentAndExpires() throws {
        let phone = ScarecrowInstallIdentity.make()
        let mac = ScarecrowInstallIdentity.make()
        let deadline = Date().addingTimeInterval(60)
        let phoneOffer = try ScarecrowNearbyPairingOffer(
            role: .phone,
            installID: phone.installID,
            publicIdentity: phone.publicKeyRaw,
            ephemeralPublicKey: P256.KeyAgreement.PrivateKey().publicKey.rawRepresentation,
            nonce: Data(repeating: 1, count: 32),
            expiresAt: deadline)
        let macOffer = try ScarecrowNearbyPairingOffer(
            role: .mac,
            installID: mac.installID,
            publicIdentity: mac.publicKeyRaw,
            ephemeralPublicKey: P256.KeyAgreement.PrivateKey().publicKey.rawRepresentation,
            nonce: Data(repeating: 2, count: 32),
            expiresAt: deadline)
        let first = try ScarecrowNearbyPairingTranscript.make(local: phoneOffer, peer: macOffer)
        let second = try ScarecrowNearbyPairingTranscript.make(local: macOffer, peer: phoneOffer)
        XCTAssertEqual(first, second)
        XCTAssertEqual(first.shortCode.count, 8)
        XCTAssertThrowsError(try ScarecrowNearbyPairingOffer(
            role: .phone,
            installID: phone.installID,
            publicIdentity: phone.publicKeyRaw,
            ephemeralPublicKey: Data(),
            nonce: Data(repeating: 1, count: 32),
            expiresAt: Date().addingTimeInterval(-1)))
    }

    func testNearbyPairingDisplayNamesAreNormalizedBoundedAndLegacyCompatible() throws {
        let identity = ScarecrowInstallIdentity.make()
        let longName = String(repeating: "👨‍👩‍👧‍👦", count: 90)
        let offer = try ScarecrowNearbyPairingOffer(
            role: .phone,
            installID: identity.installID,
            displayName: " \n\(longName)\t ",
            publicIdentity: identity.publicKeyRaw,
            ephemeralPublicKey: P256.KeyAgreement.PrivateKey().publicKey.rawRepresentation,
            nonce: Data(repeating: 1, count: 32),
            expiresAt: Date().addingTimeInterval(60))
        XCTAssertEqual(offer.displayName, String(longName.prefix(80)))
        XCTAssertEqual(offer.displayName?.count, 80)
        XCTAssertNil(ScarecrowNearbyPairingOffer.normalizedDisplayName(" \n\t "))
        XCTAssertEqual(
            ScarecrowNearbyPairingOffer.normalizedDisplayName(
                "  Dave\u{0007}\u{202E}’s\u{2066} iPhone  "),
            "Dave’s iPhone")

        let legacy = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerPublicIdentity: identity.publicKeyRaw)
        let decoded = try JSONDecoder().decode(
            ScarecrowNearbyPairRecord.self,
            from: JSONEncoder().encode(legacy))
        XCTAssertNil(decoded.peerDisplayName)
    }

    func testNearbyPairingDisplayNameIsAuthenticatedByTranscript() throws {
        let phoneIdentity = ScarecrowInstallIdentity.make()
        let macIdentity = ScarecrowInstallIdentity.make()
        let phone = try ScarecrowNearbyPairingSession(
            role: .phone, identity: phoneIdentity, displayName: "Dave’s iPhone")
        let mac = try ScarecrowNearbyPairingSession(
            role: .mac, identity: macIdentity, displayName: "Studio Mac")
        let confirmation = try phone.confirmation(for: mac.offer, role: .phone)
        let tampered = try ScarecrowNearbyPairingOffer(
            role: phone.offer.role,
            installID: phone.offer.installID,
            displayName: "Different iPhone",
            publicIdentity: phone.offer.publicIdentity,
            ephemeralPublicKey: phone.offer.ephemeralPublicKey,
            nonce: phone.offer.nonce,
            expiresAt: phone.offer.expiresAt)
        XCTAssertThrowsError(try mac.validateConfirmation(confirmation, from: tampered)) {
            XCTAssertEqual($0 as? ScarecrowNearbyError, .identityMismatch)
        }
    }

    func testNearbyPairingRejectsMixedProtocolVersionsExplicitly() throws {
        let phoneIdentity = ScarecrowInstallIdentity.make()
        let macIdentity = ScarecrowInstallIdentity.make()
        let phone = try ScarecrowNearbyPairingSession(
            role: .phone, identity: phoneIdentity, displayName: "Dave’s iPhone")
        let mac = try ScarecrowNearbyPairingSession(
            role: .mac, identity: macIdentity, displayName: "Studio Mac")
        var legacyJSON = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(phone.offer)) as? [String: Any])
        legacyJSON["version"] = 1
        let legacyOffer = try JSONDecoder().decode(
            ScarecrowNearbyPairingOffer.self,
            from: JSONSerialization.data(withJSONObject: legacyJSON))

        XCTAssertThrowsError(
            try ScarecrowNearbyPairingTranscript.make(local: legacyOffer, peer: mac.offer)
        ) {
            XCTAssertEqual(
                $0 as? ScarecrowNearbyError,
                .pairingProtocolMismatch)
        }
        let frame = try ScarecrowNearbyFrame(kind: .pairingOffer, sequence: 0, payload: Data())
        XCTAssertEqual(frame.version, 1)
        XCTAssertEqual(ScarecrowNearbyConstants.protocolVersion, 1)
        XCTAssertEqual(ScarecrowNearbyConstants.pairingProtocolVersion, 3)
        XCTAssertEqual(phone.offer.version, 3)
    }

    func testNearbyPairingCommitmentRejectsMismatchedReveal() throws {
        let phone = ScarecrowInstallIdentity.make()
        let mac = ScarecrowInstallIdentity.make()
        let deadline = Date().addingTimeInterval(60)
        let offered = try pairingOffer(identity: phone, role: .phone, nonce: 1, deadline: deadline)
        let replacement = try pairingOffer(identity: phone, role: .phone, nonce: 9, deadline: deadline)
        let macOffer = try pairingOffer(identity: mac, role: .mac, nonce: 2, deadline: deadline)
        let commitment = try ScarecrowNearbyPairingCommitment(
            offerBytes: try ScarecrowNearbyPairingOffer.canonicalBytes(offered))

        XCTAssertThrowsError(try commitment.verify(
            reveal: ScarecrowNearbyPairingOffer.canonicalBytes(replacement))) {
            XCTAssertEqual($0 as? ScarecrowNearbyError, .pairingCommitmentMismatch)
        }
        XCTAssertNoThrow(try commitment.verify(
            reveal: ScarecrowNearbyPairingOffer.canonicalBytes(offered)))
        XCTAssertNotEqual(
            try ScarecrowNearbyPairingTranscript.make(local: offered, peer: macOffer).digest,
            try ScarecrowNearbyPairingTranscript.make(local: replacement, peer: macOffer).digest)
    }

    func testNearbyPairingCommitmentBindsPhoneOfferBeforeMacOffer() throws {
        let phone = ScarecrowInstallIdentity.make()
        let mac = ScarecrowInstallIdentity.make()
        let deadline = Date().addingTimeInterval(60)
        let committedOffer = try pairingOffer(identity: phone, role: .phone, nonce: 3, deadline: deadline)
        let replacementOffer = try pairingOffer(identity: phone, role: .phone, nonce: 4, deadline: deadline)
        let responderOffer = try pairingOffer(identity: mac, role: .mac, nonce: 5, deadline: deadline)
        let commitment = try ScarecrowNearbyPairingCommitment(
            offerBytes: try ScarecrowNearbyPairingOffer.canonicalBytes(committedOffer))

        XCTAssertNoThrow(try commitment.verify(
            reveal: ScarecrowNearbyPairingOffer.canonicalBytes(committedOffer)))
        XCTAssertThrowsError(try commitment.verify(
            reveal: ScarecrowNearbyPairingOffer.canonicalBytes(replacementOffer)))
        XCTAssertNotEqual(
            try ScarecrowNearbyPairingTranscript.make(local: committedOffer, peer: responderOffer).digest,
            try ScarecrowNearbyPairingTranscript.make(local: replacementOffer, peer: responderOffer).digest)
    }

    func testNearbyPairingCommitmentRejectsOldVersionPeerExplicitly() throws {
        let identity = ScarecrowInstallIdentity.make()
        let offer = try pairingOffer(
            identity: identity,
            role: .phone,
            nonce: 6,
            deadline: Date().addingTimeInterval(60))
        let commitment = try ScarecrowNearbyPairingCommitment(
            offerBytes: try ScarecrowNearbyPairingOffer.canonicalBytes(offer))
        var legacyJSON = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(commitment)) as? [String: Any])
        legacyJSON["version"] = 2
        let legacy = try JSONDecoder().decode(
            ScarecrowNearbyPairingCommitment.self,
            from: JSONSerialization.data(withJSONObject: legacyJSON))

        XCTAssertThrowsError(try legacy.verify(
            reveal: ScarecrowNearbyPairingOffer.canonicalBytes(offer))) {
            XCTAssertEqual($0 as? ScarecrowNearbyError, .pairingProtocolMismatch)
        }
    }

    func testNearbyPairingRequiresMatchingRoleBoundConfirmationHMACs() throws {
        let phoneIdentity = ScarecrowInstallIdentity.make()
        let macIdentity = ScarecrowInstallIdentity.make()
        let phone = try ScarecrowNearbyPairingSession(
            role: .phone, identity: phoneIdentity, displayName: "Dave’s iPhone")
        let mac = try ScarecrowNearbyPairingSession(
            role: .mac, identity: macIdentity, displayName: "Studio Mac")
        let phoneConfirmation = try phone.confirmation(for: mac.offer, role: .phone)
        let macConfirmation = try mac.confirmation(for: phone.offer, role: .mac)
        try mac.validateConfirmation(phoneConfirmation, from: phone.offer)
        try phone.validateConfirmation(macConfirmation, from: mac.offer)

        let mismatch = ScarecrowNearbyPairingConfirmation(
            role: .phone,
            transcriptDigest: phoneConfirmation.transcriptDigest,
            authenticator: Data(repeating: 0, count: 32))
        XCTAssertThrowsError(try mac.validateConfirmation(mismatch, from: phone.offer)) {
            XCTAssertEqual($0 as? ScarecrowNearbyError, .pairingDenied)
        }
        XCTAssertThrowsError(try phone.confirmation(for: mac.offer, role: .mac)) {
            XCTAssertEqual($0 as? ScarecrowNearbyError, .wrongRole)
        }
    }

    func testNearbyPairingMaterialIsEncryptedAndCreatesPeerSpecificRecords() throws {
        let phoneIdentity = ScarecrowInstallIdentity.make()
        let macIdentity = ScarecrowInstallIdentity.make()
        let phone = try ScarecrowNearbyPairingSession(
            role: .phone, identity: phoneIdentity, displayName: "Dave’s iPhone")
        let mac = try ScarecrowNearbyPairingSession(
            role: .mac, identity: macIdentity, displayName: "Studio Mac")
        let transcript = try phone.transcript(with: mac.offer)
        let material = try ScarecrowNearbyPairingMaterial.make(transcriptDigest: transcript.digest)
        let sealed = try mac.sealMaterial(material, for: phone.offer)
        XCTAssertFalse(sealed.contains(material.psk))
        let opened = try phone.openMaterial(sealed, from: mac.offer)
        XCTAssertEqual(opened, material)
        let pair = try opened.pairRecord(for: mac.offer)
        XCTAssertEqual(pair.peerInstallID, macIdentity.installID)
        XCTAssertEqual(pair.peerDisplayName, "Studio Mac")

        var tampered = sealed
        tampered[tampered.startIndex] ^= 0xff
        XCTAssertThrowsError(try phone.openMaterial(tampered, from: mac.offer))
    }

    func testNearbyPairSecretAndOpaqueIdentityAreFresh() throws {
        let identity = ScarecrowInstallIdentity.make()
        let first = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerPublicIdentity: identity.publicKeyRaw)
        let second = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerPublicIdentity: identity.publicKeyRaw)
        XCTAssertEqual(first.psk.count, 32)
        XCTAssertNotEqual(first.psk, second.psk)
        XCTAssertNotEqual(first.pskIdentity, second.pskIdentity)
        XCTAssertFalse(String(decoding: first.pskIdentity, as: UTF8.self).contains(identity.installID))
    }

    func testNearbySenderSelectionRequiresExactlyOneCurrentPair() throws {
        let identity = ScarecrowInstallIdentity.make()
        let first = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerPublicIdentity: identity.publicKeyRaw)
        let second = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerPublicIdentity: identity.publicKeyRaw)
        XCTAssertNil(try ScarecrowNearbyPairSelection.select([]))
        XCTAssertEqual(try ScarecrowNearbyPairSelection.select([first]), first)
        XCTAssertThrowsError(try ScarecrowNearbyPairSelection.select([first, second]))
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

    func testNearbyHeaderRejectsMalformedAndAggregateOverLimitDeclarations() throws {
        let record = ScarecrowOutboxRecord(
            sessionID: "00000000-0000-4000-8000-000000000002",
            createdAt: Date(timeIntervalSince1970: 1),
            audioByteCount: 1,
            audioSHA256: String(repeating: "a", count: 64),
            eventsFileName: "iphone_events.jsonl",
            eventsByteCount: 1,
            eventsSHA256: String(repeating: "b", count: 64),
            manifestDigest: String(repeating: "c", count: 64))
        let valid = try ScarecrowNearbyPackageHeader(record: record)
        try valid.validate()
        var json = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(valid)) as? [String: Any])
        json["audioBytes"] = ScarecrowNearbyConstants.maximumAudioBytes + 1
        let malformed = try JSONDecoder().decode(
            ScarecrowNearbyPackageHeader.self,
            from: JSONSerialization.data(withJSONObject: json))
        XCTAssertThrowsError(try malformed.validate())

        json["audioBytes"] = ScarecrowNearbyConstants.maximumAudioBytes
        json["eventsBytes"] = ScarecrowNearbyConstants.maximumEventsBytes
        let aggregate = try JSONDecoder().decode(
            ScarecrowNearbyPackageHeader.self,
            from: JSONSerialization.data(withJSONObject: json))
        XCTAssertThrowsError(try aggregate.validate())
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
        defer { defaults.removePersistentDomain(forName: suiteName) }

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
    final class FakeCloudTransport: ScarecrowCloudTransport, @unchecked Sendable {
        var records: [CKRecord.ID: CKRecord] = [:]
        var saved: [CKRecord] = []
        var createdZones: Set<CKRecordZone.ID> = []
        var changePages: [ScarecrowZoneChangesResult] = []
        var changePagePointer = 0
        var shouldExpireTokenOnce = false
        var shouldFailPartiallyOnce = false
        var customError: ScarecrowCloudError?

        init(records: [CKRecord] = []) {
            for record in records {
                self.records[record.recordID] = record
            }
        }

        func createCustomZoneIfNeeded(zoneID: CKRecordZone.ID) async throws {
            if let customError { throw customError }
            createdZones.insert(zoneID)
        }

        func save(_ record: CKRecord) async throws -> CKRecord {
            if let customError { throw customError }
            saved.append(record)
            records[record.recordID] = record
            return record
        }

        func save(records: [CKRecord], recordIDsToDelete: [CKRecord.ID]) async throws -> [CKRecord] {
            if let customError { throw customError }
            if shouldFailPartiallyOnce {
                shouldFailPartiallyOnce = false
                throw ScarecrowCloudError.partialFailure(["item-0": "network timeout"])
            }
            for rec in records {
                saved.append(rec)
                self.records[rec.recordID] = rec
            }
            for id in recordIDsToDelete {
                self.records.removeValue(forKey: id)
            }
            return records
        }

        func record(for recordID: CKRecord.ID) async throws -> CKRecord {
            if let customError { throw customError }
            guard let record = records[recordID] else {
                throw ScarecrowCloudError.recordNotFound(recordID.recordName)
            }
            return record
        }

        func fetchZoneChanges(
            zoneID: CKRecordZone.ID,
            since token: ScarecrowServerChangeToken?
        ) async throws -> ScarecrowZoneChangesResult {
            if let customError { throw customError }
            if shouldExpireTokenOnce && token != nil {
                shouldExpireTokenOnce = false
                throw ScarecrowCloudError.changeTokenExpired
            }
            if changePagePointer < changePages.count {
                let page = changePages[changePagePointer]
                changePagePointer += 1
                return page
            }
            return ScarecrowZoneChangesResult(
                changedRecords: Array(records.values),
                deletedRecordIDs: [],
                serverChangeToken: ScarecrowServerChangeToken(tokenString: "final-token"),
                moreComing: false
            )
        }
    }

    func testDeterministicNamesAndCanonicalManifest() throws {
        // Test v2 manifest (with events)
        let madeV2 = try SessionManifestDocument.make(
            sessionID: "session-v2",
            chunkSHA256: String(repeating: "a", count: 64),
            chunkBytes: 1024,
            eventsSHA256: String(repeating: "e", count: 64),
            eventsBytes: 256,
            createdAt: Date(timeIntervalSince1970: 0)
        )

        XCTAssertEqual(ScarecrowRecordNames.manifest(sessionID: "session-v2"), "manifest-session-v2")
        XCTAssertEqual(madeV2.manifestDigest.count, 64)
        XCTAssertEqual(madeV2.document.v, 2)
        XCTAssertEqual(
            madeV2.document.chunkRecordName,
            "chunk-session-v2-\(madeV2.manifestDigest.prefix(16))-0"
        )
        XCTAssertEqual(
            madeV2.document.eventsRecordName,
            "events-session-v2-\(madeV2.manifestDigest.prefix(16))"
        )
        XCTAssertEqual(try madeV2.document.validatedManifestDigest(), madeV2.manifestDigest)

        let dataV2 = try madeV2.document.canonicalData()
        XCTAssertEqual(try SessionManifestDocument.decodeCanonical(dataV2), madeV2.document)
        let jsonV2 = try XCTUnwrap(String(data: dataV2, encoding: .utf8))
        XCTAssertTrue(jsonV2.contains("\"v\":2"))
        XCTAssertTrue(jsonV2.contains("\"sample_rate\":16000"))
        XCTAssertTrue(jsonV2.contains("\"channel_count\":1"))
        XCTAssertTrue(jsonV2.contains("\"pcm_encoding\":\"wav-lpcm-16000-mono-int16-le\""))
        XCTAssertTrue(jsonV2.contains("\"events_bytes\":256"))

        // Test v1 manifest (legacy audio-only)
        let madeV1 = try SessionManifestDocument.make(
            sessionID: "session-v1",
            chunkSHA256: String(repeating: "b", count: 64),
            chunkBytes: 512,
            createdAt: Date(timeIntervalSince1970: 0)
        )
        XCTAssertEqual(madeV1.document.v, 1)
        XCTAssertNil(madeV1.document.eventsRecordName)
        XCTAssertEqual(try madeV1.document.validatedManifestDigest(), madeV1.manifestDigest)
    }

    func testCanonicalJSONLEventsAssetAndCounts() throws {
        let timestamp = Date(timeIntervalSince1970: 1000)
        let events = [
            ScarecrowSessionEvent.note(text: "User note", timestamp: timestamp, id: "note-1"),
            ScarecrowSessionEvent.context(text: "Safari context", key: "browser", timestamp: timestamp, id: "ctx-1"),
            ScarecrowSessionEvent.task(text: "Follow up with team", completed: false, timestamp: timestamp, id: "task-1"),
            ScarecrowSessionEvent.speakerHint(label: "SPEAKER_00", name: "Alice", timestamp: timestamp, id: "spk-1"),
            ScarecrowSessionEvent.lifecycle(event: "recording_started", timestamp: timestamp, id: "life-1"),
            ScarecrowSessionEvent.lifecycle(event: "recording_stopped", timestamp: timestamp, id: "life-2")
        ]

        let asset = ScarecrowEventsAsset(events: events)
        let jsonlData = try asset.canonicalJSONLData()
        let jsonlString = String(decoding: jsonlData, as: UTF8.self)

        let lines = jsonlString.split(separator: "\n")
        XCTAssertEqual(lines.count, 6)

        let decodedAsset = try ScarecrowEventsAsset.decodeCanonicalJSONL(jsonlData)
        XCTAssertEqual(decodedAsset.events.count, 6)
        XCTAssertEqual(decodedAsset.events[0].id, "note-1")
        XCTAssertEqual(decodedAsset.events[0].kind, .note)
        XCTAssertEqual(decodedAsset.events[0].text, "User note")

        let counts = decodedAsset.eventCounts()
        XCTAssertEqual(counts["note"], 1)
        XCTAssertEqual(counts["context"], 1)
        XCTAssertEqual(counts["task"], 1)
        XCTAssertEqual(counts["speaker_hint"], 1)
        XCTAssertEqual(counts["lifecycle"], 2)

        let digest = try asset.sha256()
        XCTAssertEqual(digest.count, 64)
    }

    func testCanonicalEventJSONLUsesRawUnicodeAndIntegralStringMetadata() throws {
        let event = ScarecrowSessionEvent.transcriptSegment(
            text: "Héllo 😀\n\t\u{0001}",
            rangeStartMilliseconds: 12,
            rangeEndMilliseconds: 42,
            captureOffsetMilliseconds: 9,
            commitSequence: 7,
            sourceID: "  mic-main  ",
            timestamp: Date(timeIntervalSince1970: 1_000),
            id: "transcript-1")
        let data = try ScarecrowEventsAsset(events: [event]).canonicalJSONLData()
        let expected = #"{"id":"transcript-1","kind":"transcript_segment","metadata":{"annotation_source_id":"  mic-main  ","capture_offset_ms":"9","commit_sequence":"7","range_end_ms":"42","range_start_ms":"12"},"text":"Héllo 😀\n\t\u0001","timestamp":"1970-01-01T00:16:40Z"}"# + "\n"
        XCTAssertEqual(String(decoding: data, as: UTF8.self), expected)
        XCTAssertFalse(String(decoding: data, as: UTF8.self).contains("\\u00e9"))

        let decoded = try ScarecrowEventsAsset.decodeCanonicalJSONL(data)
        XCTAssertEqual(decoded.events, [
            .init(
                id: "transcript-1",
                kind: .transcriptSegment,
                timestamp: Date(timeIntervalSince1970: 1_000),
                text: "Héllo 😀\n\t\u{0001}",
                metadata: [
                    "annotation_source_id": "mic-main",
                    "capture_offset_ms": "9",
                    "commit_sequence": "7",
                    "range_end_ms": "42",
                    "range_start_ms": "12",
                ]),
        ])
    }

    func testLegacyElapsedOverflowIsRejectedNotTrapped() throws {
        let row = #"{"type":"transcript","text":"hi","elapsed":\#(Int.max)}"#
        XCTAssertThrowsError(try ScarecrowEventsAsset.decodeCanonicalJSONL(Data(row.utf8))) { error in
            XCTAssertEqual(error as? ScarecrowEventDecodingError, .invalidMetadata("elapsed"))
        }
        let valid = #"{"type":"transcript","text":"hi","elapsed":3}"#
        let asset = try ScarecrowEventsAsset.decodeCanonicalJSONL(Data(valid.utf8))
        XCTAssertEqual(
            asset.events.first?.metadata?[ScarecrowEventMetadataKey.captureOffsetMilliseconds], "3000")
    }

    func testLegacyProjectionKeepsCanonicalIdentitySeparate() throws {
        let started = Date(timeIntervalSince1970: 1_000)
        let asset = ScarecrowEventsAsset(events: [
            .lifecycle(event: "recording_started", timestamp: started, id: "start"),
            .context(text: "Weekly sync", key: "recording_name", timestamp: started, id: "title"),
            .transcriptSegment(
                text: "hello phone",
                rangeStartMilliseconds: 1_000,
                rangeEndMilliseconds: 4_500,
                captureOffsetMilliseconds: 1_000,
                commitSequence: 1,
                timestamp: started,
                id: "speech"),
            .speakerHint(label: "SPEAKER_00", name: "Ada", timestamp: started, id: "hint"),
            .lifecycle(
                event: "transcript_coverage_gap",
                metadata: [
                    ScarecrowEventMetadataKey.rangeStartMilliseconds: "4500",
                    ScarecrowEventMetadataKey.rangeEndMilliseconds: "6000",
                ],
                timestamp: started,
                id: "gap"),
            .lifecycle(event: "recording_stopped", timestamp: started, id: "stop"),
        ])
        let canonical = try asset.canonicalJSONLData()
        let legacy = try asset.legacyTranscriptJSONL(sessionDirectory: "2026-08-24_phone")
        let rows = try legacy.split(separator: 0x0A).filter { !$0.isEmpty }.map {
            try JSONSerialization.jsonObject(with: Data($0)) as! [String: Any]
        }

        XCTAssertNotEqual(canonical, legacy)
        XCTAssertTrue(rows.contains { $0["type"] as? String == "session_start" })
        XCTAssertTrue(rows.contains { ($0["source"] as? String) == "mic" })
        XCTAssertFalse(rows.contains { ($0["tag"] as? String) == "SPEAKERS" })
        XCTAssertTrue(rows.contains { ($0["text"] as? String) == "Phone speaker hint: Ada" })
        XCTAssertTrue(rows.contains { ($0["text"] as? String) == "Transcript coverage unavailable from 4500ms to 6000ms." })
        XCTAssertTrue(rows.contains { $0["type"] as? String == "session_metrics" && ($0["elapsed"] as? Int) == 6 })
    }

    func testEventDecoderImportsLegacyRowsSkipsUnknownKindsAndKeepsFixedCounts() throws {
        let legacy = #"{"schema_version":1,"text":"hello","type":"transcript"}"#
        let future = #"{"id":"future-1","kind":"future_annotation","timestamp":"1970-01-01T00:00:00Z"}"#
        let asset = try ScarecrowEventsAsset.decodeCanonicalJSONL(Data("\(legacy)\n\(future)\n".utf8))
        XCTAssertEqual(asset.events.count, 1)
        XCTAssertEqual(asset.events[0].kind, .transcriptSegment)
        XCTAssertEqual(asset.events[0].text, "hello")
        XCTAssertEqual(asset.eventCounts(), [
            "context": 0,
            "lifecycle": 0,
            "note": 0,
            "speaker_hint": 0,
            "task": 0,
            "transcript_segment": 1,
        ])
    }

    func testEventDecoderRejectsUnboundedAnnotationSourceIDs() throws {
        for sourceID in ["   ", String(repeating: "a", count: 129)] {
            let event = ScarecrowSessionEvent(
                id: "source-test",
                kind: .note,
                timestamp: Date(timeIntervalSince1970: 0),
                text: "note",
                metadata: ["annotation_source_id": sourceID])
            let data = try ScarecrowEventsAsset(events: [event]).canonicalJSONLData()
            XCTAssertThrowsError(try ScarecrowEventsAsset.decodeCanonicalJSONL(data)) {
                XCTAssertEqual($0 as? ScarecrowEventDecodingError, .invalidAnnotationSourceID)
            }
        }
    }

    func testDeterministicPhoneImportReceipt() throws {
        let receipt = PhoneImportReceipt(
            sessionID: "session-receipt-01",
            manifestDigest: String(repeating: "1", count: 64),
            audioSHA256: String(repeating: "2", count: 64),
            eventsSHA256: String(repeating: "3", count: 64),
            audioByteCount: 16000,
            eventsByteCount: 500,
            importedAt: Date(timeIntervalSince1970: 500),
            eventCounts: ["note": 2, "task": 1, "context": 1, "speaker_hint": 1, "lifecycle": 2],
            status: "imported"
        )

        let canonicalData = try receipt.canonicalData()
        let decoded = try PhoneImportReceipt.decodeCanonical(canonicalData)
        XCTAssertEqual(decoded, receipt)
        XCTAssertEqual(receipt.eventCounts.count, ScarecrowEventKind.allCases.count)
        XCTAssertEqual(receipt.eventCounts["transcript_segment"], 0)

        let digest = try receipt.receiptDigest()
        XCTAssertEqual(digest.count, 64)
    }

    func testExactCloudKitRecordFieldContractWithCustomZone() throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        let manifestURL = directory.appendingPathComponent("manifest.json")
        let audioURL = directory.appendingPathComponent("audio.wav")
        let eventsURL = directory.appendingPathComponent("iphone_events.jsonl")
        let receiptURL = directory.appendingPathComponent("phone_import.json")

        try Data("manifest".utf8).write(to: manifestURL)
        try Data([1, 2, 3]).write(to: audioURL)
        try Data("events".utf8).write(to: eventsURL)
        try Data("receipt".utf8).write(to: receiptURL)

        let digest = String(repeating: "b", count: 64)
        let zoneID = ScarecrowZoneConfig.defaultZoneID

        let manifest = try SessionManifestRecord(
            sessionID: "s1",
            manifestDigest: digest,
            manifest: CKAsset(fileURL: manifestURL),
            totalBytes: 3,
            version: 2,
            eventsAsset: CKAsset(fileURL: eventsURL),
            eventsBytes: 6,
            eventsSHA256: String(repeating: "e", count: 64),
            zoneID: zoneID
        ).record()

        XCTAssertEqual(manifest.recordType, "SessionManifest")
        XCTAssertEqual(manifest.recordID.recordName, "manifest-s1")
        XCTAssertEqual(manifest.recordID.zoneID.zoneName, ScarecrowZoneConfig.zoneName)
        XCTAssertEqual(Set(manifest.allKeys()), Set([
            "session_id", "manifest_digest", "manifest", "chunk_count", "total_bytes", "v",
            "events_asset", "events_bytes", "events_sha256"
        ]))

        let chunk = try SessionChunkRecord(
            sessionID: "s1",
            sha256: String(repeating: "c", count: 64),
            manifestDigest: digest,
            bytes: CKAsset(fileURL: audioURL),
            zoneID: zoneID
        ).record()

        XCTAssertEqual(chunk.recordType, "SessionChunk")
        XCTAssertEqual(chunk.recordID.recordName, "chunk-s1-\(digest.prefix(16))-0")
        XCTAssertEqual(chunk.recordID.zoneID.zoneName, ScarecrowZoneConfig.zoneName)

        let eventsRecord = try SessionEventsRecord(
            sessionID: "s1",
            sha256: String(repeating: "e", count: 64),
            manifestDigest: digest,
            events: CKAsset(fileURL: eventsURL),
            totalBytes: 6,
            zoneID: zoneID
        ).record()

        XCTAssertEqual(eventsRecord.recordType, "SessionEvents")
        XCTAssertEqual(eventsRecord.recordID.recordName, "events-s1-\(digest.prefix(16))")
        XCTAssertEqual(eventsRecord.recordID.zoneID.zoneName, ScarecrowZoneConfig.zoneName)

        let ackRecord = try SessionAckRecord(
            sessionID: "s1",
            receiptDigest: String(repeating: "f", count: 64),
            receipt: CKAsset(fileURL: receiptURL),
            zoneID: zoneID
        ).record()

        XCTAssertEqual(ackRecord.recordType, "SessionAck")
        XCTAssertEqual(ackRecord.recordID.recordName, "ack-s1")
        XCTAssertEqual(ackRecord.recordID.zoneID.zoneName, ScarecrowZoneConfig.zoneName)
    }

    func testUploaderSavesChunkAndEventsBeforeManifest() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        let audio = Data([82, 73, 70, 70, 1, 2, 3, 4])
        let audioURL = directory.appendingPathComponent("audio.wav")
        try audio.write(to: audioURL)
        let audioDigest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()

        let eventAsset = ScarecrowEventsAsset(events: [
            .note(text: "Test Note", timestamp: Date(timeIntervalSince1970: 0), id: "n1")
        ])
        let eventsData = try eventAsset.canonicalJSONLData()
        let eventsURL = directory.appendingPathComponent("iphone_events.jsonl")
        try eventsData.write(to: eventsURL)
        let eventsDigest = try eventAsset.sha256()

        let manifestURL = directory.appendingPathComponent("manifest.json")
        let transport = FakeCloudTransport()
        var phases: [ScarecrowProgress.Phase] = []

        let result = try await ScarecrowSessionUploader(database: transport).upload(
            sessionID: "session-upload-test",
            createdAt: Date(timeIntervalSince1970: 0),
            audioURL: audioURL,
            manifestURL: manifestURL,
            byteCount: Int64(audio.count),
            audioSHA256: audioDigest,
            eventsURL: eventsURL,
            eventsSHA256: eventsDigest,
            eventsByteCount: Int64(eventsData.count),
            zoneID: ScarecrowZoneConfig.defaultZoneID,
            onProgress: { phases.append($0.phase) }
        )

        // Verify INV-10: chunk & events saved FIRST, manifest saved SECOND
        XCTAssertEqual(
            transport.saved.map(\.recordType),
            ["SessionChunk", "SessionEvents", "SessionManifest"]
        )
        XCTAssertEqual(result.manifestRecordName, "manifest-session-upload-test")
        XCTAssertTrue(transport.createdZones.contains(ScarecrowZoneConfig.defaultZoneID))
        XCTAssertEqual(phases, [
            .validating,
            .stagingEvents,
            .stagingManifest,
            .savingChunk,
            .savingEvents,
            .savingManifest,
            .complete
        ])
    }

    func testUploaderRejectsMalformedPackagesAndIntegrityMismatches() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        let audioURL = directory.appendingPathComponent("audio.wav")
        try Data([1, 2, 3]).write(to: audioURL)
        let manifestURL = directory.appendingPathComponent("manifest.json")
        let transport = FakeCloudTransport()

        // Size mismatch
        do {
            _ = try await ScarecrowSessionUploader(database: transport).upload(
                sessionID: "session-bad",
                createdAt: Date(),
                audioURL: audioURL,
                manifestURL: manifestURL,
                byteCount: 99,
                audioSHA256: String(repeating: "0", count: 64),
                onProgress: { _ in }
            )
            XCTFail("Expected integrity mismatch for byte count")
        } catch let error as ScarecrowCloudError {
            guard case .integrityMismatch = error else { return XCTFail("Unexpected error: \(error)") }
        }

        // SHA mismatch
        do {
            _ = try await ScarecrowSessionUploader(database: transport).upload(
                sessionID: "session-bad",
                createdAt: Date(),
                audioURL: audioURL,
                manifestURL: manifestURL,
                byteCount: 3,
                audioSHA256: String(repeating: "0", count: 64),
                onProgress: { _ in }
            )
            XCTFail("Expected integrity mismatch for SHA256")
        } catch let error as ScarecrowCloudError {
            guard case .integrityMismatch = error else { return XCTFail("Unexpected error: \(error)") }
        }

        XCTAssertTrue(transport.saved.isEmpty)
    }

    func testCustomZoneCreationAndIdempotency() async throws {
        let transport = FakeCloudTransport()
        let zoneID = ScarecrowZoneConfig.defaultZoneID

        try await transport.createCustomZoneIfNeeded(zoneID: zoneID)
        XCTAssertTrue(transport.createdZones.contains(zoneID))

        // Repeat creation should succeed idempotently
        try await transport.createCustomZoneIfNeeded(zoneID: zoneID)
        XCTAssertTrue(transport.createdZones.contains(zoneID))
    }

    func testZoneChangePaginationAndMultiplePendingPackages() async throws {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        // Create 2 fixture packages
        func makeFixtureRecords(sessionID: String) throws -> [CKRecord] {
            let sessDir = tempDir.appendingPathComponent("stage-\(sessionID)")
            try FileManager.default.createDirectory(at: sessDir, withIntermediateDirectories: true)
            let audioData = Data([82, 73, 70, 70, UInt8(sessionID.count)])
            let audioURL = sessDir.appendingPathComponent("audio.wav")
            try audioData.write(to: audioURL)
            let audioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()

            let eventsAsset = ScarecrowEventsAsset(events: [
                .note(text: "Note for \(sessionID)", timestamp: Date(timeIntervalSince1970: 0))
            ])
            let eventsData = try eventsAsset.canonicalJSONLData()
            let eventsURL = sessDir.appendingPathComponent("iphone_events.jsonl")
            try eventsData.write(to: eventsURL)
            let eventsSHA = try eventsAsset.sha256()

            let made = try SessionManifestDocument.make(
                sessionID: sessionID,
                chunkSHA256: audioSHA,
                chunkBytes: Int64(audioData.count),
                eventsSHA256: eventsSHA,
                eventsBytes: Int64(eventsData.count),
                createdAt: Date(timeIntervalSince1970: 0)
            )
            let manifestURL = sessDir.appendingPathComponent("manifest.json")
            try made.document.canonicalData().write(to: manifestURL)

            let chunk = try SessionChunkRecord(
                sessionID: sessionID,
                sha256: audioSHA,
                manifestDigest: made.manifestDigest,
                bytes: CKAsset(fileURL: audioURL)
            ).record()

            let eventsRec = try SessionEventsRecord(
                sessionID: sessionID,
                sha256: eventsSHA,
                manifestDigest: made.manifestDigest,
                events: CKAsset(fileURL: eventsURL),
                totalBytes: Int64(eventsData.count)
            ).record()

            let manifestRec = try SessionManifestRecord(
                sessionID: sessionID,
                manifestDigest: made.manifestDigest,
                manifest: CKAsset(fileURL: manifestURL),
                totalBytes: Int64(audioData.count),
                version: 2,
                eventsAsset: CKAsset(fileURL: eventsURL),
                eventsBytes: Int64(eventsData.count),
                eventsSHA256: eventsSHA
            ).record()

            return [chunk, eventsRec, manifestRec]
        }

        let pkg1Records = try makeFixtureRecords(sessionID: "session-1")
        let pkg2Records = try makeFixtureRecords(sessionID: "session-2")

        let transport = FakeCloudTransport()
        transport.changePages = [
            ScarecrowZoneChangesResult(
                changedRecords: pkg1Records,
                serverChangeToken: ScarecrowServerChangeToken(tokenString: "token-page-1"),
                moreComing: true
            ),
            ScarecrowZoneChangesResult(
                changedRecords: pkg2Records,
                serverChangeToken: ScarecrowServerChangeToken(tokenString: "token-page-2"),
                moreComing: false
            )
        ]

        let cursorStore = ScarecrowInMemoryCursorStore()
        let importer = ScarecrowPackageImporter(transport: transport, cursorStore: cursorStore)

        let destDir = tempDir.appendingPathComponent("imported")
        var progressPhases: [ScarecrowProgress.Phase] = []
        let imported = try await importer.importPendingPackages(
            destinationDirectory: destDir,
            onProgress: { progressPhases.append($0.phase) }
        )

        XCTAssertEqual(imported.count, 2)
        XCTAssertEqual(imported.map(\.sessionID).sorted(), ["session-1", "session-2"])
        XCTAssertTrue(progressPhases.contains(.fetchingChanges))
        XCTAssertTrue(progressPhases.contains(.importingPackage))
        XCTAssertTrue(progressPhases.contains(.acknowledging))
        XCTAssertTrue(progressPhases.contains(.complete))

        // Check that cursor was updated to final token
        let finalToken = try await cursorStore.loadToken(for: ScarecrowZoneConfig.defaultZoneID)
        XCTAssertEqual(finalToken?.stringValue, "token-page-2")

        // Verify acknowledgements were saved
        let ackRecordTypes = transport.saved.filter { $0.recordType == ScarecrowRecordType.sessionAck.rawValue }
        XCTAssertEqual(ackRecordTypes.count, 2)
    }

    func testExpiredChangeTokenResetsCursorAndResyncs() async throws {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let sessDir = tempDir.appendingPathComponent("stage-expired")
        try FileManager.default.createDirectory(at: sessDir, withIntermediateDirectories: true)
        let audioData = Data([82, 73, 70, 70, 99])
        let audioURL = sessDir.appendingPathComponent("audio.wav")
        try audioData.write(to: audioURL)
        let audioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()

        let made = try SessionManifestDocument.make(
            sessionID: "session-expired",
            chunkSHA256: audioSHA,
            chunkBytes: Int64(audioData.count),
            createdAt: Date(timeIntervalSince1970: 0)
        )
        let manifestURL = sessDir.appendingPathComponent("manifest.json")
        try made.document.canonicalData().write(to: manifestURL)

        let chunk = try SessionChunkRecord(
            sessionID: "session-expired",
            sha256: audioSHA,
            manifestDigest: made.manifestDigest,
            bytes: CKAsset(fileURL: audioURL)
        ).record()

        let manifestRec = try SessionManifestRecord(
            sessionID: "session-expired",
            manifestDigest: made.manifestDigest,
            manifest: CKAsset(fileURL: manifestURL),
            totalBytes: Int64(audioData.count)
        ).record()

        let transport = FakeCloudTransport(records: [chunk, manifestRec])
        transport.shouldExpireTokenOnce = true

        let cursorStore = ScarecrowInMemoryCursorStore(initialTokens: [
            ScarecrowZoneConfig.defaultZoneID: ScarecrowServerChangeToken(tokenString: "old-expired-token")
        ])

        let importer = ScarecrowPackageImporter(transport: transport, cursorStore: cursorStore)
        let imported = try await importer.importPendingPackages(
            destinationDirectory: tempDir.appendingPathComponent("imported"),
            onProgress: { _ in }
        )

        XCTAssertEqual(imported.count, 1)
        XCTAssertEqual(imported[0].sessionID, "session-expired")
        let finalToken = try await cursorStore.loadToken(for: ScarecrowZoneConfig.defaultZoneID)
        XCTAssertEqual(finalToken?.stringValue, "final-token")
    }

    func testDurableCursorPersistence() async throws {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let fileStore = ScarecrowFileCursorStore(directoryURL: tempDir)
        let zoneID = ScarecrowZoneConfig.defaultZoneID

        let initialToken = try await fileStore.loadToken(for: zoneID)
        XCTAssertNil(initialToken)

        let token = ScarecrowServerChangeToken(tokenString: "persisted-token-123")
        try await fileStore.saveToken(token, for: zoneID)

        let loaded = try await fileStore.loadToken(for: zoneID)
        XCTAssertEqual(loaded, token)

        try await fileStore.resetToken(for: zoneID)
        let resetToken = try await fileStore.loadToken(for: zoneID)
        XCTAssertNil(resetToken)
    }

    func testPartialFailureHandling() async throws {
        let transport = FakeCloudTransport()
        transport.shouldFailPartiallyOnce = true

        let dummyRecord = CKRecord(recordType: "Dummy", recordID: CKRecord.ID(recordName: "d1"))
        do {
            _ = try await transport.save(records: [dummyRecord], recordIDsToDelete: [])
            XCTFail("Expected partial failure")
        } catch let error as ScarecrowCloudError {
            guard case .partialFailure = error else { return XCTFail("Unexpected error: \(error)") }
        }
    }

    func testLegacyV1PackageCompatibility() async throws {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let sessDir = tempDir.appendingPathComponent("legacy-v1")
        try FileManager.default.createDirectory(at: sessDir, withIntermediateDirectories: true)
        let audioData = Data([82, 73, 70, 70, 77])
        let audioURL = sessDir.appendingPathComponent("audio.wav")
        try audioData.write(to: audioURL)
        let audioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()

        let made = try SessionManifestDocument.make(
            sessionID: "legacy-sess",
            chunkSHA256: audioSHA,
            chunkBytes: Int64(audioData.count),
            createdAt: Date(timeIntervalSince1970: 0)
        )
        XCTAssertEqual(made.document.v, 1)

        let manifestURL = sessDir.appendingPathComponent("manifest.json")
        try made.document.canonicalData().write(to: manifestURL)

        let chunk = try SessionChunkRecord(
            sessionID: "legacy-sess",
            sha256: audioSHA,
            manifestDigest: made.manifestDigest,
            bytes: CKAsset(fileURL: audioURL)
        ).record()

        let manifestRec = try SessionManifestRecord(
            sessionID: "legacy-sess",
            manifestDigest: made.manifestDigest,
            manifest: CKAsset(fileURL: manifestURL),
            totalBytes: Int64(audioData.count),
            version: 1
        ).record()

        let transport = FakeCloudTransport(records: [chunk, manifestRec])
        let cursorStore = ScarecrowInMemoryCursorStore()
        let importer = ScarecrowPackageImporter(transport: transport, cursorStore: cursorStore)

        let imported = try await importer.importPendingPackages(
            destinationDirectory: tempDir.appendingPathComponent("imported"),
            onProgress: { _ in }
        )

        XCTAssertEqual(imported.count, 1)
        XCTAssertEqual(imported[0].sessionID, "legacy-sess")
        XCTAssertNil(imported[0].eventsURL)
        XCTAssertNil(imported[0].receipt.eventsSHA256)
        XCTAssertEqual(imported[0].receipt.audioByteCount, Int64(audioData.count))
    }

    func testRejectDigestConflictsAndReceiptMismatches() async throws {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let sessDir = tempDir.appendingPathComponent("conflict")
        try FileManager.default.createDirectory(at: sessDir, withIntermediateDirectories: true)
        let audioData = Data([82, 73, 70, 70, 1])
        let audioURL = sessDir.appendingPathComponent("audio.wav")
        try audioData.write(to: audioURL)

        // Make manifest with conflicting hash
        let made = try SessionManifestDocument.make(
            sessionID: "conflict-sess",
            chunkSHA256: String(repeating: "f", count: 64),
            chunkBytes: Int64(audioData.count),
            createdAt: Date(timeIntervalSince1970: 0)
        )
        let manifestURL = sessDir.appendingPathComponent("manifest.json")
        try made.document.canonicalData().write(to: manifestURL)

        let chunk = try SessionChunkRecord(
            sessionID: "conflict-sess",
            sha256: String(repeating: "f", count: 64),
            manifestDigest: made.manifestDigest,
            bytes: CKAsset(fileURL: audioURL)
        ).record()

        let manifestRec = try SessionManifestRecord(
            sessionID: "conflict-sess",
            manifestDigest: made.manifestDigest,
            manifest: CKAsset(fileURL: manifestURL),
            totalBytes: Int64(audioData.count)
        ).record()

        let transport = FakeCloudTransport(records: [chunk, manifestRec])
        let importer = ScarecrowPackageImporter(
            transport: transport,
            cursorStore: ScarecrowInMemoryCursorStore()
        )

        do {
            _ = try await importer.importPendingPackages(
                destinationDirectory: tempDir.appendingPathComponent("imported"),
                onProgress: { _ in }
            )
            XCTFail("Expected digest conflict")
        } catch let error as ScarecrowCloudError {
            guard case .digestConflict = error else { return XCTFail("Unexpected error: \(error)") }
        }
    }

    func testPhoneImportReceiptValidationSuccessAndMismatches() throws {
        let receipt = PhoneImportReceipt(
            sessionID: "valid-session",
            manifestDigest: String(repeating: "1", count: 64),
            audioSHA256: String(repeating: "2", count: 64),
            eventsSHA256: String(repeating: "3", count: 64),
            audioByteCount: 16000,
            eventsByteCount: 500,
            importedAt: Date(timeIntervalSince1970: 100),
            eventCounts: ["note": 1],
            status: "imported"
        )

        // Exact match succeeds
        XCTAssertNoThrow(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000,
                expectedEventsSHA256: String(repeating: "3", count: 64),
                expectedEventsByteCount: 500
            )
        )

        // Session ID mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "other-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Manifest digest mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "9", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Audio SHA mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "9", count: 64),
                expectedAudioByteCount: 16000
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Audio byte count mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 999
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Events SHA mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000,
                expectedEventsSHA256: String(repeating: "9", count: 64),
                expectedEventsByteCount: 500
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Events byte count mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000,
                expectedEventsSHA256: String(repeating: "3", count: 64),
                expectedEventsByteCount: 999
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Invalid status
        let badStatusReceipt = PhoneImportReceipt(
            sessionID: "valid-session",
            manifestDigest: String(repeating: "1", count: 64),
            audioSHA256: String(repeating: "2", count: 64),
            audioByteCount: 16000,
            importedAt: Date(timeIntervalSince1970: 100),
            eventCounts: [:],
            status: "failed"
        )
        XCTAssertThrowsError(
            try badStatusReceipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000
            )
        ) { error in
            guard case ScarecrowCloudError.invalidRecord = error else {
                return XCTFail("Expected invalidRecord but got \(error)")
            }
        }
    }

    func testOutboxRecordSerializationAndDefaults() throws {
        let record = ScarecrowOutboxRecord(
            sessionID: "sess-outbox-01",
            createdAt: Date(timeIntervalSince1970: 500),
            audioFileName: "audio.wav",
            audioByteCount: 32000,
            audioSHA256: String(repeating: "a", count: 64),
            eventsFileName: "iphone_events.jsonl",
            eventsByteCount: 128,
            eventsSHA256: String(repeating: "e", count: 64),
            manifestDigest: String(repeating: "m", count: 64),
            state: .queued,
            lastError: nil,
            retryCount: 0,
            updatedAt: Date(timeIntervalSince1970: 500),
            isMarkedIncomplete: false
        )

        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(record)

        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let decoded = try decoder.decode(ScarecrowOutboxRecord.self, from: data)

        XCTAssertEqual(decoded, record)
        XCTAssertEqual(decoded.id, "sess-outbox-01")
        XCTAssertEqual(decoded.sessionID, "sess-outbox-01")
        XCTAssertEqual(decoded.audioByteCount, 32000)
        XCTAssertEqual(decoded.eventsByteCount, 128)
        XCTAssertEqual(decoded.state, .queued)
        XCTAssertFalse(decoded.isMarkedIncomplete)

        // Test all states
        for state in ScarecrowOutboxPackageState.allCases {
            var r = record
            r.state = state
            let d = try encoder.encode(r)
            let dec = try decoder.decode(ScarecrowOutboxRecord.self, from: d)
            XCTAssertEqual(dec.state, state)
        }
    }

    private func pairingOffer(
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
