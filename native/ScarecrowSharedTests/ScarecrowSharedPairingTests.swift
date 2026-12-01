import CryptoKit
import Foundation
import XCTest
@testable import ScarecrowShared

extension ScarecrowSharedTests {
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
                "  Owner\u{0007}\u{202E}’s\u{2066} iPhone  "),
            "Owner’s iPhone")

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
            role: .phone, identity: phoneIdentity, displayName: "Owner’s iPhone")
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
            role: .phone, identity: phoneIdentity, displayName: "Owner’s iPhone")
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
            role: .phone, identity: phoneIdentity, displayName: "Owner’s iPhone")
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
            role: .phone, identity: phoneIdentity, displayName: "Owner’s iPhone")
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
}
