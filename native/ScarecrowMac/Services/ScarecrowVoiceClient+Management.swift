import Foundation
import ScarecrowShared

public extension ScarecrowVoiceClient {
    func managedReferences(personID: String) async throws -> ScarecrowManagedReferencesResponse {
        let response: ScarecrowManagedReferencesResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.managedReferencesPayload(personID: personID)
        )
        guard response.schema == ScarecrowManagedReferencesResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("managed_references schema mismatch")
        }
        return response
    }

    /// One bounded, person-first evidence scan. Normal request deadlines are too
    /// short for a large catalog; progress stays visible in the enrollment card.
    func managedPersonEvidence(personID: String) async throws -> ScarecrowPersonEvidenceResponse {
        let response: ScarecrowPersonEvidenceResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.managedPersonEvidencePayload(personID: personID),
            timeout: Self.personEvidenceDeadline
        )
        var seen = Set<String>()
        let selectable = response.sameSpeaker + response.differentSpeaker + response.unlinked
        let rows = selectable + response.unusable
        guard response.schema == ScarecrowPersonEvidenceResponse.schemaName,
              response.personID == personID,
              response.sameSpeaker.allSatisfy({ $0.personID == personID }),
              response.differentSpeaker.allSatisfy({ $0.personID != nil && $0.personID != personID }),
              response.unlinked.allSatisfy({ $0.personID == nil }),
              selectable.allSatisfy({ Self.validEvidenceRow($0, requirePersonName: true) }),
              response.unusable.allSatisfy({ Self.validEvidenceRow($0, requirePersonName: false) }),
              rows.allSatisfy({ seen.insert($0.id).inserted }),
              response.missing.count <= 16,
              response.missing.allSatisfy({ !$0.isEmpty && $0.count <= 64 }),
              response.scannedRecordings >= 0,
              response.unreadableRecordings >= 0 else {
            throw ScarecrowVoiceClipError.pageRejected("managed_person_evidence response does not match request")
        }
        return response
    }

    private static func validEvidenceRow(
        _ row: ScarecrowPersonEvidenceCandidate,
        requirePersonName: Bool
    ) -> Bool {
        let boundIdentity: Bool
        if let personID = row.personID {
            boundIdentity = !personID.isEmpty
                && (!requirePersonName || !(row.personName?.isEmpty ?? true))
        } else {
            boundIdentity = row.personName == nil
        }
        return !row.recordingID.isEmpty
            && !row.entryID.isEmpty
            && ["mic", "sys"].contains(row.source)
            && row.startSeconds.isFinite
            && row.endSeconds.isFinite
            && row.durationSeconds.isFinite
            && row.startSeconds >= 0
            && row.endSeconds >= row.startSeconds
            && row.revision >= 0
            && boundIdentity
    }

    func managedDeletedPeople() async throws -> ScarecrowDeletedPeopleResponse {
        let response: ScarecrowDeletedPeopleResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.managedDeletedPeoplePayload()
        )
        guard response.schema == ScarecrowDeletedPeopleResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("managed_deleted_people schema mismatch")
        }
        return response
    }

    func managedChangePreview(
        personID: String,
        operation: String,
        referenceID: String? = nil
    ) async throws -> ScarecrowReferenceChangePreviewResponse {
        let response: ScarecrowReferenceChangePreviewResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.managedChangePreviewPayload(
                personID: personID,
                operation: operation,
                referenceID: referenceID
            )
        )
        guard response.schema == ScarecrowReferenceChangePreviewResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("reference_change_preview schema mismatch")
        }
        return response
    }

    func managedChangeApply(
        personID: String,
        operation: String,
        previewDigest: String,
        confirmed: Bool,
        referenceID: String? = nil
    ) async throws -> ScarecrowReferenceChangeResultResponse {
        let response: ScarecrowReferenceChangeResultResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.managedChangeApplyPayload(
                personID: personID,
                operation: operation,
                previewDigest: previewDigest,
                confirmed: confirmed,
                referenceID: referenceID
            )
        )
        guard response.schema == ScarecrowReferenceChangeResultResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("reference_change_result schema mismatch")
        }
        return response
    }

    func managedRecordings() async throws -> ScarecrowManagedRecordingsResponse {
        var cursor: String?
        var seenCursors = Set<String>()
        var seenIDs = Set<String>()
        var all: [ScarecrowManagedRecording] = []
        for _ in 0..<512 {
            let page: ScarecrowManagedRecordingsResponse = try await request(
                ScarecrowVoiceWire.referenceCommand,
                id: makeRequestID(),
                payload: ScarecrowVoiceWire.managedRecordingsPayload(cursor: cursor)
            )
            guard page.schema == ScarecrowManagedRecordingsResponse.schemaName else {
                throw ScarecrowVoiceClipError.pageRejected("managed_recordings schema mismatch")
            }
            guard page.recordings.allSatisfy({ !$0.recordingID.isEmpty && !$0.title.isEmpty }),
                  page.recordings.allSatisfy({ seenIDs.insert($0.recordingID).inserted }) else {
                throw ScarecrowVoiceClipError.pageRejected("managed_recordings contains invalid or duplicate rows")
            }
            all.append(contentsOf: page.recordings)
            guard let next = try Self.nextCursor(page.hasMore, page.nextCursor, seen: &seenCursors) else {
                return ScarecrowManagedRecordingsResponse(recordings: all)
            }
            cursor = next
        }
        throw ScarecrowVoiceClipError.pageRejected("managed_recordings exceeded the page limit")
    }

    func managedPassages(recordingID: String) async throws -> ScarecrowManagedPassagesResponse {
        var cursor: String?
        var seenCursors = Set<String>()
        var seenIDs = Set<String>()
        var revision: Int?
        var projectionDigest: String?
        var all: [ScarecrowManagedPassage] = []
        for _ in 0..<128 {
            let page: ScarecrowManagedPassagesResponse = try await request(
                ScarecrowVoiceWire.referenceCommand,
                id: makeRequestID(),
                payload: ScarecrowVoiceWire.managedPassagesPayload(recordingID: recordingID, cursor: cursor)
            )
            guard page.schema == ScarecrowManagedPassagesResponse.schemaName,
                  page.recordingID == recordingID,
                  page.revision >= 0,
                  ScarecrowHex.isLowercaseSHA256(page.projectionDigest) else {
                throw ScarecrowVoiceClipError.pageRejected("managed_passages response does not match request")
            }
            if let revision {
                guard page.revision == revision, page.projectionDigest == projectionDigest else {
                    throw ScarecrowVoiceClipError.pageRejected("managed_passages changed between pages")
                }
            } else {
                revision = page.revision
                projectionDigest = page.projectionDigest
            }
            guard page.passages.allSatisfy({
                !$0.entryID.isEmpty && !$0.displayName.isEmpty && !$0.label.isEmpty
                    && ["bound", "needs_person_binding"].contains($0.status)
                    && (($0.status == "bound") == ($0.libraryPersonID?.isEmpty == false))
            }), page.passages.allSatisfy({ seenIDs.insert($0.entryID).inserted }) else {
                throw ScarecrowVoiceClipError.pageRejected("managed_passages contains invalid or duplicate rows")
            }
            all.append(contentsOf: page.passages)
            guard let next = try Self.nextCursor(page.hasMore, page.nextCursor, seen: &seenCursors) else {
                return ScarecrowManagedPassagesResponse(
                    recordingID: recordingID,
                    revision: revision ?? page.revision,
                    projectionDigest: projectionDigest ?? page.projectionDigest,
                    passages: all.map { $0.withRevision(revision ?? page.revision) }
                )
            }
            cursor = next
        }
        throw ScarecrowVoiceClipError.pageRejected("managed_passages exceeded the page limit")
    }

    func managedBindPassage(
        recordingID: String,
        entryID: String,
        personID: String,
        expectedRevision: Int,
        confirmed: Bool
    ) async throws -> ScarecrowManagedPassageBindingResponse {
        let response: ScarecrowManagedPassageBindingResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.managedBindPassagePayload(
                recordingID: recordingID,
                entryID: entryID,
                personID: personID,
                expectedRevision: expectedRevision,
                confirmed: confirmed
            )
        )
        guard response.schema == ScarecrowManagedPassageBindingResponse.schemaName,
              response.recordingID == recordingID,
              response.entryID == entryID,
              response.personID == personID,
              response.revision >= expectedRevision,
              ScarecrowHex.isLowercaseSHA256(response.sourceDigest),
              ScarecrowHex.isLowercaseSHA256(response.projectionDigest),
              response.bound else {
            throw ScarecrowVoiceClipError.pageRejected("managed_passage_bind response does not match request")
        }
        return response
    }

    func managedEnrollmentPreview(
        personID: String,
        enrollment: ScarecrowEnrollmentItem,
        holdouts: [ScarecrowEnrollmentItem]
    ) async throws -> ScarecrowManagedEnrollmentPreviewResponse {
        let response: ScarecrowManagedEnrollmentPreviewResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.managedEnrollmentPreviewPayload(
                personID: personID,
                enrollment: enrollment,
                holdouts: holdouts
            ),
            timeout: Self.enrollmentPreviewDeadline
        )
        guard response.schema == ScarecrowManagedEnrollmentPreviewResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("managed_enrollment_preview schema mismatch")
        }
        return response
    }

    func managedEnrollmentApply(
        personID: String,
        enrollment: ScarecrowEnrollmentItem,
        holdouts: [ScarecrowEnrollmentItem],
        previewDigest: String,
        confirmed: Bool
    ) async throws -> ScarecrowReferenceChangeResultResponse {
        let response: ScarecrowReferenceChangeResultResponse = try await request(
            ScarecrowVoiceWire.referenceCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.managedEnrollmentApplyPayload(
                personID: personID,
                enrollment: enrollment,
                holdouts: holdouts,
                previewDigest: previewDigest,
                confirmed: confirmed
            )
        )
        guard response.schema == ScarecrowReferenceChangeResultResponse.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("reference_change_result schema mismatch")
        }
        return response
    }

    private static let enrollmentPreviewDeadline: TimeInterval = 600
    private static let personEvidenceDeadline: TimeInterval = 60

    private static func nextCursor(
        _ hasMore: Bool,
        _ cursor: String?,
        seen: inout Set<String>
    ) throws -> String? {
        guard hasMore else {
            guard cursor == nil else {
                throw ScarecrowVoiceClipError.pageRejected("unexpected pagination cursor")
            }
            return nil
        }
        guard let cursor, !cursor.isEmpty, seen.insert(cursor).inserted else {
            throw ScarecrowVoiceClipError.pageRejected("invalid pagination cursor")
        }
        return cursor
    }
}
