import XCTest
@testable import ScarecrowMac

final class ScarecrowParticipantMetadataTests: XCTestCase {
    func testStructuredOrganizationNeverChangesSpeakersNote() throws {
        var rows = ScarecrowParticipantRows(note: #"mic:"Alice""#)
        let note = rows.note; let id = rows.rows[0].id
        rows.setOrganization("Example", for: id); rows.setOrganizationRole(.internal, for: id)
        try rows.bindMetadata(context: ["version": 1, "note_sha256": String(repeating: "a", count: 64), "roster_revision": "roster1"],
            members: [["id": "ls:1", "name": "Alice", "home": "mic"]], metadata: nil)
        let value = try rows.metadataEnvelope()
        XCTAssertEqual(rows.note, note); XCTAssertEqual(value.participants[0].memberID, "ls:1")
        XCTAssertEqual(value.participants[0].organization, "Example")
        XCTAssertEqual(ScarecrowParticipantMetadataEnvelope.decode(value.dictionary), value)
    }
    func testInvalidOrganizationAndBooleanRevisionRejected() {
        let row = ScarecrowParticipantMetadata(participantID: UUID(), memberID: "ls:1", name: "Alice", home: "mic")
        var value = row.dictionary; value["organization"] = "two\nlines"
        XCTAssertNil(ScarecrowParticipantMetadata.decode(value))
        for separator in ["\u{2028}", "\u{2029}", "\u{b}", "\u{c}", "\u{85}", "\0"] {
            value = row.dictionary; value["organization"] = "two" + separator + "lines"
            XCTAssertNil(ScarecrowParticipantMetadata.decode(value))
        }
        value = row.dictionary; value["organization"] = String(repeating: "x", count: 81)
        XCTAssertNil(ScarecrowParticipantMetadata.decode(value))
        value = row.dictionary; value["revision"] = true
        XCTAssertNil(ScarecrowParticipantMetadata.decode(value))
        value = row.dictionary; value["organizationRole"] = "partner"
        XCTAssertNil(ScarecrowParticipantMetadata.decode(value))
    }
    func testStaleMetadataPreservesDraftAndUUID() throws {
        let participant = ScarecrowParticipantMetadata(participantID: UUID(), revision: 1, memberID: "ls:1", name: "Alice", home: "mic")
        let context: [String: Any] = ["version": 1, "note_sha256": String(repeating: "a", count: 64), "roster_revision": "roster1"]
        let members: [[String: Any]] = [["id": "ls:1", "name": "Alice", "home": "mic"]]
        var rows = ScarecrowParticipantRows(note: #"mic:"Alice""#)
        try rows.bindMetadata(context: context, members: members, metadata: .init(noteSHA256: String(repeating: "a", count: 64), rosterRevision: "roster1", participants: [participant]))
        rows.setOrganization("Owner draft", for: rows.rows[0].id)
        var changed = participant; changed.revision = 2
        XCTAssertThrowsError(try rows.bindMetadata(context: context, members: members,
            metadata: .init(noteSHA256: String(repeating: "a", count: 64), rosterRevision: "roster1", participants: [changed])))
        XCTAssertEqual(rows.rows[0].organization, "Owner draft")
        XCTAssertEqual(rows.rows[0].participantID, participant.participantID)
    }
    func testRestoredNoteWithFreshRosterRetainsDraftAndOriginalAssociation() throws {
        let digest = String(repeating: "a", count: 64)
        var rows = ScarecrowParticipantRows(note: #"mic:"Alice""#)
        let context: [String: Any] = ["version": 1, "note_sha256": digest, "roster_revision": "roster1"]
        try rows.bindMetadata(context: context, members: [["id": "ls:1", "name": "Alice", "home": "mic"]], metadata: nil)
        rows.setOrganization("Owner draft", for: rows.rows[0].id)
        let draft = rows
        let restoredContext: [String: Any] = ["version": 1, "note_sha256": digest, "roster_revision": "roster2"]
        XCTAssertThrowsError(try rows.bindMetadata(context: restoredContext,
            members: [["id": "ls:3", "name": "Alice", "home": "mic"]], metadata: nil)) { error in
            guard case ScarecrowBridgeClientError.commandFailed(let message, let code) = error else {
                return XCTFail("Expected an explicit association conflict")
            }
            XCTAssertEqual(code, "stale")
            XCTAssertTrue(message.contains("Your draft is kept"))
        }
        XCTAssertEqual(rows, draft)
        XCTAssertEqual(try rows.metadataEnvelope().participants[0].memberID, "ls:1")
    }
    func testOrganizationRevisionKeepsCurrentRosterAssociation() throws {
        let digest = String(repeating: "a", count: 64)
        let context: [String: Any] = ["version": 1, "note_sha256": digest, "roster_revision": "roster1"]
        let members: [[String: Any]] = [["id": "ls:1", "name": "Alice", "home": "mic"]]
        var rows = ScarecrowParticipantRows(note: #"mic:"Alice""#)
        try rows.bindMetadata(context: context, members: members, metadata: nil)
        let participant = ScarecrowParticipantMetadata(participantID: UUID(), revision: 2,
            memberID: "ls:1", name: "Alice", home: "mic", organization: "Example")
        try rows.bindMetadata(context: context, members: members,
            metadata: .init(noteSHA256: digest, rosterRevision: "roster1", participants: [participant]))
        XCTAssertEqual(rows.rows[0].memberID, "ls:1")
        XCTAssertEqual(rows.rows[0].participantID, participant.participantID)
        XCTAssertEqual(rows.rows[0].metadataRevision, 2)
    }

    @MainActor
    func testSavedParticipantMetadataCanBeWrittenAcrossSupportedDocumentVersions() async throws {
        let address = "2026-10-01_09-00-00"
        let digest = String(repeating: "a", count: 64)
        let note = ScarecrowRecordingEntry(id: "speaker-note", lineIndex: -1, sourceDigest: "",
            entryType: "note", source: "", elapsed: 0, timestamp: "", text: #"mic:"Alice""#,
            originalText: #"mic:"Alice""#, annotationID: "speaker-note", tag: "SPEAKERS")
        for version in [1, 2, 3, 4] {
            let metadata = version >= 3
                ? ScarecrowParticipantMetadataEnvelope(noteSHA256: digest, rosterRevision: "roster1", participants: [])
                : nil
            let document = ScarecrowRecordingDocument(sessionID: address, sourceSHA256: digest, revision: 3,
                entries: [note], documentVersion: version, participantMetadata: metadata)
            let model = ScarecrowRecordingDetailViewModel(load: { _ in document },
                edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
                undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
            await model.select(ScarecrowRecordingDetailTests.row(address))

            var rows = ScarecrowParticipantRows(note: #"mic:"Alice""#)
            try rows.bindMetadata(context: ["version": 1, "note_sha256": digest, "roster_revision": "roster1"],
                members: [["id": "ls:1", "name": "Alice", "home": "mic"]], metadata: nil)
            let bridge = MockDocumentBridge()
            try await model.saveArchiveParticipants(rows, bridge: bridge)

            XCTAssertEqual(bridge.sentCommands.map(\.name), ["recording_edit"], "document version \(version)")
            XCTAssertNotNil(bridge.sentCommands.first?.payload["participant_metadata"], "document version \(version)")
        }
    }
}
