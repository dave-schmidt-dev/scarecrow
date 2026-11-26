import Foundation

/// People management extension on ScarecrowVoiceClient
public extension ScarecrowVoiceClient {
    func listPeople() async throws -> ScarecrowPeopleListResponse {
        let response: ScarecrowPeopleListResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.peopleListPayload()
        )
        guard response.schema == ScarecrowPeopleListResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("people_list schema mismatch")
        }
        return response
    }

    func editPerson(
        personID: String,
        preferredName: String,
        aliases: [String],
        suggestionsEnabled: Bool,
        expectedRevision: Int
    ) async throws -> ScarecrowPeopleEditResponse {
        let response: ScarecrowPeopleEditResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.peopleEditPayload(
                personID: personID,
                preferredName: preferredName,
                aliases: aliases,
                suggestionsEnabled: suggestionsEnabled,
                expectedRevision: expectedRevision
            )
        )
        guard response.schema == ScarecrowPeopleEditResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("people_edit schema mismatch")
        }
        return response
    }

    func previewMerge(
        sourcePersonID: String,
        targetPersonID: String
    ) async throws -> ScarecrowPeoplePreviewResponse {
        let response: ScarecrowPeoplePreviewResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.peoplePreviewPayload(
                sourcePersonID: sourcePersonID,
                targetPersonID: targetPersonID
            )
        )
        guard response.schema == ScarecrowPeoplePreviewResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("people_preview schema mismatch")
        }
        return response
    }

    func mergePeople(
        sourcePersonID: String,
        targetPersonID: String,
        previewDigest: String,
        confirmed: Bool
    ) async throws -> ScarecrowPeopleMergeResponse {
        let response: ScarecrowPeopleMergeResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.peopleMergePayload(
                sourcePersonID: sourcePersonID,
                targetPersonID: targetPersonID,
                previewDigest: previewDigest,
                confirmed: confirmed
            )
        )
        guard response.schema == ScarecrowPeopleMergeResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("people_merge schema mismatch")
        }
        return response
    }

    func undoMerge(
        personID: String,
        undoRevision: Int,
        confirmed: Bool
    ) async throws -> ScarecrowPeopleUndoResponse {
        let response: ScarecrowPeopleUndoResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.peopleUndoPayload(
                personID: personID,
                undoRevision: undoRevision,
                confirmed: confirmed
            )
        )
        guard response.schema == ScarecrowPeopleUndoResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("people_undo schema mismatch")
        }
        return response
    }
}
