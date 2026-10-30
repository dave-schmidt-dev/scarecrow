import Foundation

extension ScarecrowRecordingDetailViewModel {
    /// Archive metadata shares the same source/version guards and mutation history.
    func participantRowsForArchive(bridge: any ScarecrowBridgeServing) async throws -> ScarecrowParticipantRows {
        guard canEdit, !hasDraft, let row, let document else { throw ScarecrowBridgeClientError.unsupportedDocuments }
        let id = row.canonicalDirectoryName
        let response = try await bridge.sendDocumentCommand(name: "recording_document",
            payload: ["session_id": id, "expected_revision": document.revision,
                      "expected_source_sha256": document.sourceSHA256, "participant_metadata_context": true], requestID: UUID().uuidString)
        guard response.ok, self.row?.canonicalDirectoryName == id, self.document?.revision == document.revision,
              let context = response.payloadDictionary["participant_metadata_context"] as? [String: Any],
              let members = response.payloadDictionary["participant_roster"] as? [[String: Any]],
              let note = document.entries.last(where: { $0.entryType == "note" && $0.tag == "SPEAKERS" && !$0.isDeleted }) else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Participant associations are unavailable. Your draft is kept.", code: response.errorCode)
        }
        var rows = ScarecrowParticipantRows(note: note.text)
        let metadata = (response.payloadDictionary["participant_metadata"] as? [String: Any]).flatMap(ScarecrowParticipantMetadataEnvelope.decode)
        try rows.bindMetadata(context: context, members: members, metadata: metadata)
        return rows
    }
    func saveArchiveParticipants(_ rows: ScarecrowParticipantRows, bridge: any ScarecrowBridgeServing) async throws {
        guard canEdit, !hasDraft, let row, let document, [1, 2, 3, 4].contains(document.documentVersion) else {
            throw ScarecrowBridgeClientError.unsupportedDocuments
        }
        let id = row.canonicalDirectoryName
        let response = try await bridge.sendDocumentCommand(name: "recording_edit",
            payload: ["session_id": id, "expected_revision": document.revision,
                      "expected_source_sha256": document.sourceSHA256, "mutation_id": UUID().uuidString,
                      "participant_metadata": try rows.metadataEnvelope().dictionary], requestID: UUID().uuidString)
        guard response.ok, self.row?.canonicalDirectoryName == id else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Participants changed. Your draft is kept; reload before saving.", code: response.errorCode)
        }
        await select(row)
    }
}
