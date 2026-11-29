import CryptoKit
import Foundation
import ScarecrowShared
@testable import ScarecrowMac

/// Synthetic, in-memory bridge for person-first voice evidence tests.
@MainActor
final class VoiceManagementTestBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var calls: [(name: String, payload: [String: Any])] = []
    var requestTimeouts: [(name: String, timeout: TimeInterval)] = []
    var enrollmentPreviewPayloads: [[String: Any]] = []
    var enrollmentApplyPayloads: [[String: Any]] = []
    var bindPayloads: [[String: Any]] = []
    var evidenceCalls: [String] = []
    var paginateRecordings = false
    var paginatePassagesForRecording: String?
    var refuseEnrollmentPreview = false
    var enrollmentPreviewDelayNanoseconds: UInt64 = 0
    var evidenceDelayNanoseconds: UInt64 = 0
    var evidenceFailuresRemaining: [String: Int] = [:]
    var missingByPerson: [String: [String]] = [:]
    var scannedRecordings = 7
    var truncatedEvidence = false
    var misgroupEvidence = false
    var failPreview = false
    var failApply = false
    var pageDelayNanoseconds: UInt64 = 0
    var mismatchedReferenceEcho = false
    let pcm = Data((0..<160).flatMap { i in withUnsafeBytes(of: Float(i) / 160) { Array($0) } })

    var legacyOnlyReferences = false

    var people: [ScarecrowPerson] = [
        ScarecrowPerson(
            personID: "PersonA",
            preferredName: "Target Person",
            aliases: [],
            memberIdentities: ["member-PersonA"],
            referenceCount: 2
        ),
        ScarecrowPerson(
            personID: "PersonB",
            preferredName: "Other Person",
            aliases: [],
            memberIdentities: ["member-PersonB"],
            referenceCount: 1
        ),
    ]

    var references: [ScarecrowManagedReferenceRow] = [
        ScarecrowManagedReferenceRow(
            referenceID: "ref-exact-1",
            sourceKind: "exact",
            recordingTitle: "Weekly sync",
            channel: "sys",
            startSeconds: 1.0,
            endSeconds: 4.5,
            durationSeconds: 3.5,
            playable: true
        ),
        ScarecrowManagedReferenceRow(
            referenceID: "ref-legacy-2",
            sourceKind: "legacy",
            recordingTitle: "Interview",
            legacySeconds: 5.0,
            playable: false
        ),
    ]

    var deletedPeople: [ScarecrowDeletedPerson] = [
        ScarecrowDeletedPerson(personID: "del-p1", displayName: "Former Colleague")
    ]

    /// Identity is carried only by personID/personName. Excerpts deliberately
    /// disagree with the binding to prove the UI never infers identity from names.
    var evidenceCandidates: [ScarecrowPersonEvidenceCandidate] = [
        ScarecrowPersonEvidenceCandidate(
            recordingID: "rec-1", entryID: "pass-a",
            recordingTitle: "Weekly sync", recordingDate: "2026-05-12",
            startSeconds: 2, endSeconds: 10, durationSeconds: 8, source: "sys",
            excerpt: "Target Person",
            personID: "PersonA", personName: "Target Person", revision: 1
        ),
        ScarecrowPersonEvidenceCandidate(
            recordingID: "rec-1", entryID: "pass-a-alt",
            recordingTitle: "Weekly sync", recordingDate: "2026-05-12",
            startSeconds: 20, endSeconds: 31, durationSeconds: 11, source: "sys",
            excerpt: "A different name",
            personID: "PersonA", personName: "Target Person", revision: 1
        ),
        ScarecrowPersonEvidenceCandidate(
            recordingID: "rec-2", entryID: "pass-b",
            recordingTitle: "Planning call", recordingDate: "2026-05-13",
            startSeconds: 5, endSeconds: 15, durationSeconds: 10, source: "mic",
            excerpt: "Definitely Other Person",
            personID: "PersonA", personName: "Target Person", revision: 1
        ),
        ScarecrowPersonEvidenceCandidate(
            recordingID: "rec-3", entryID: "pass-c",
            recordingTitle: "Separate interview", recordingDate: "2026-05-14",
            startSeconds: 0, endSeconds: 9, durationSeconds: 9, source: "sys",
            excerpt: "Target Person",
            personID: "PersonB", personName: "Other Person", revision: 1
        ),
        ScarecrowPersonEvidenceCandidate(
            recordingID: "rec-4", entryID: "pass-d",
            recordingTitle: "Old notes", recordingDate: "2026-05-01",
            startSeconds: 14, endSeconds: 22, durationSeconds: 8, source: "sys",
            excerpt: "Unlinked corrected turn", revision: 1
        ),
        ScarecrowPersonEvidenceCandidate(
            recordingID: "rec-5", entryID: "pass-e",
            recordingTitle: "Damaged audio", recordingDate: "2026-04-20",
            startSeconds: 0, endSeconds: 0, durationSeconds: 0, source: "sys",
            excerpt: "Cannot be verified",
            personID: "PersonA", personName: "Target Person", revision: 1,
            reason: "audio_unavailable"
        ),
    ]

    // Legacy client-shape fixtures retained for pagination coverage.
    var recordings: [ScarecrowManagedRecording] = [
        ScarecrowManagedRecording(recordingID: "rec-1", title: "Project Sync"),
        ScarecrowManagedRecording(recordingID: "rec-2", title: "Team Huddle"),
        ScarecrowManagedRecording(recordingID: "rec-3", title: "Planning Call"),
    ]

    var passages: [String: [ScarecrowManagedPassage]] = [
        "rec-1": [
            ScarecrowManagedPassage(
                entryID: "pass-a", displayName: "Target speaker", label: "00:15 - 00:22",
                status: "bound", libraryPersonID: "PersonA", expectedRevision: 1
            ),
            ScarecrowManagedPassage(
                entryID: "pass-a-alt", displayName: "Target speaker follow-up", label: "00:30 - 00:38",
                status: "bound", libraryPersonID: "PersonA", expectedRevision: 1
            ),
        ],
        "rec-2": [
            ScarecrowManagedPassage(
                entryID: "pass-b", displayName: "Target speaker holdout", label: "00:10 - 00:18",
                status: "bound", libraryPersonID: "PersonA", expectedRevision: 1
            )
        ],
        "rec-3": [
            ScarecrowManagedPassage(
                entryID: "pass-c", displayName: "Other speaker holdout", label: "00:42 - 00:50",
                status: "needs_person_binding", libraryPersonID: nil, expectedRevision: 1
            )
        ],
    ]
    var passageRevisions = ["rec-1": 1, "rec-2": 1, "rec-3": 1]

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String, timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse {
        requestTimeouts.append((name, timeout))
        return try await sendDocumentCommand(name: name, payload: payload, requestID: requestID)
    }

    private func hex(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
    private var cursor: String { String(repeating: "c", count: 64) }

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append((name, payload))

        func fail(_ code: String, _ message: String) -> ScarecrowRecordingDocumentResponse {
            .init(requestID: requestID, command: name, ok: false, state: "idle", errorCode: code, error: message)
        }
        func ok(_ body: [String: Any]) -> ScarecrowRecordingDocumentResponse {
            let data = (try? JSONSerialization.data(withJSONObject: body)) ?? Data()
            return .init(requestID: requestID, command: name, ok: true, state: "idle", payloadData: data)
        }

        if name == ScarecrowVoiceWire.openCommand {
            guard let personID = payload["person_id"] as? String,
                  let refID = payload["reference_id"] as? String,
                  !personID.isEmpty, !refID.isEmpty else {
                return fail("document_validation", "invalid reference open")
            }
            let pcmMeta: [String: Any] = [
                "source_start_frame": 0, "frame_count": 160, "sample_rate": 16000, "channels": 1,
                "total_bytes": pcm.count, "sha256": hex(pcm), "format": "f32le_interleaved",
                "spec": "scarecrow.canonical_pcm.v1"
            ]
            let snapDigest = hex(Data("ref-snapshot".utf8))
            let manifest: [String: Any] = [
                "pcm": pcmMeta, "page_bytes": pcm.count, "spec": "scarecrow.pcm_pages.v1", "request_id": requestID,
                "source_digest": hex(Data("ref-source".utf8)), "snapshot_digest": snapDigest,
                "request_digest": hex(Data("ref-request".utf8))
            ]
            return ok([
                "clip_request_id": requestID,
                "manifest": manifest,
                "manifest_id": hex(Data("managed-manifest".utf8)),
                "cursor": cursor,
                "offset": 0,
                "expires_in_seconds": 30.0,
                "person_id": personID,
                "reference_id": mismatchedReferenceEcho ? "different-reference" : refID
            ])
        }

        if name == ScarecrowVoiceWire.pageCommand {
            if pageDelayNanoseconds > 0 {
                try await Task.sleep(nanoseconds: pageDelayNanoseconds)
            }
            return ok([
                "clip_request_id": payload["clip_request_id"] as? String ?? "",
                "manifest_id": hex(Data("managed-manifest".utf8)), "index": 0, "offset": 0,
                "data": pcm.base64EncodedString(), "sha256": hex(pcm),
                "cursor": cursor, "next_cursor": cursor, "complete": true
            ])
        }

        if name == ScarecrowVoiceWire.cancelCommand {
            return ok([
                "clip_request_id": payload["clip_request_id"] as? String ?? "",
                "cancelled": true
            ])
        }

        guard name == ScarecrowVoiceWire.referenceCommand else {
            return fail("unavailable", "unsupported command")
        }

        let action = payload["action"] as? String ?? ""
        switch action {
        case "people_list":
            return ok([
                "schema": "people_list_v1", "revision": 3,
                "people": people.map { person -> [String: Any] in
                    [
                        "person_id": person.personID, "preferred_name": person.preferredName,
                        "aliases": person.aliases,
                        "member_identities": person.memberIdentities,
                        "reference_count": person.referencesCount,
                        "suggestions_enabled": person.suggestionsEnabled,
                        "can_undo": person.canUndo, "revision": person.revision
                    ]
                }
            ])

        case "managed_references":
            let visible = legacyOnlyReferences
                ? references.filter { $0.sourceKind == "legacy" }
                : references
            let refDicts = visible.map { ref -> [String: Any] in
                var d: [String: Any] = [
                    "reference_id": ref.referenceID,
                    "source_kind": ref.sourceKind,
                    "playable": ref.playable
                ]
                if let t = ref.recordingTitle { d["recording_title"] = t }
                if let id = ref.sourceRecordingID { d["source_recording_id"] = id }
                if let c = ref.channel { d["channel"] = c }
                if let s = ref.startSeconds { d["start_seconds"] = s }
                if let e = ref.endSeconds { d["end_seconds"] = e }
                if let dur = ref.durationSeconds { d["duration_seconds"] = dur }
                if let l = ref.legacySeconds { d["legacy_seconds"] = l }
                return d
            }
            let exactSeconds = legacyOnlyReferences
                ? 0
                : visible.filter(\.isVerified).reduce(0) { $0 + ($1.durationSeconds ?? 0) }
            return ok([
                "schema": "managed_references_v1",
                "references": refDicts,
                "exact_seconds": exactSeconds,
                "legacy_count": visible.filter { $0.sourceKind == "legacy" }.count,
                "undo_available": true
            ])

        case "managed_person_evidence":
            guard let personID = payload["person_id"] as? String,
                  people.contains(where: { $0.personID == personID }) else {
                return fail("document_validation", "unknown saved person")
            }
            evidenceCalls.append(personID)
            if evidenceDelayNanoseconds > 0 {
                try await Task.sleep(nanoseconds: evidenceDelayNanoseconds)
            }
            if let remaining = evidenceFailuresRemaining[personID], remaining > 0 {
                evidenceFailuresRemaining[personID] = remaining - 1
                return fail("unavailable", "synthetic evidence failure")
            }
            return ok(evidenceBody(personID: personID))

        case "managed_deleted_people":
            return ok([
                "schema": "managed_deleted_people_v1",
                "deleted_people": deletedPeople.map { ["person_id": $0.personID, "display_name": $0.displayName] }
            ])

        case "managed_change_preview":
            if failPreview { return fail("document_validation", "synthetic preview failure") }
            let op = payload["operation"] as? String ?? ""
            return ok([
                "schema": "reference_change_preview_v1",
                "preview_digest": hex(Data("preview-digest".utf8)),
                "affected_references": 1,
                "affected_people": 1,
                "operation": op
            ])

        case "managed_change_apply":
            if failApply { return fail("document_validation", "synthetic apply failure") }
            guard payload["confirmed"] as? Bool == true else {
                return ok(["schema": "reference_change_result_v1", "applied": false])
            }
            let op = payload["operation"] as? String ?? ""
            if op == "remove_reference", let rid = payload["reference_id"] as? String {
                references.removeAll { $0.referenceID == rid }
            } else if op == "delete_person", let pid = payload["person_id"] as? String {
                references.removeAll()
                deletedPeople.append(ScarecrowDeletedPerson(personID: pid, displayName: pid))
            } else if op == "undo", let pid = payload["person_id"] as? String {
                deletedPeople.removeAll { $0.personID == pid }
            } else if op == "forget", let pid = payload["person_id"] as? String {
                deletedPeople.removeAll { $0.personID == pid }
                references.removeAll()
            }
            return ok(["schema": "reference_change_result_v1", "applied": true])

        case "managed_recordings":
            let cursorValue = payload["cursor"] as? String
            let rows: [ScarecrowManagedRecording]
            let nextCursor: Any
            let hasMore: Bool
            if paginateRecordings, cursorValue == nil {
                rows = Array(recordings.prefix(2))
                nextCursor = "recordings-page-2"
                hasMore = true
            } else if paginateRecordings {
                rows = Array(recordings.dropFirst(2))
                nextCursor = NSNull()
                hasMore = false
            } else {
                rows = recordings
                nextCursor = NSNull()
                hasMore = false
            }
            return ok([
                "schema": "managed_recordings_v1",
                "recordings": rows.map { ["recording_id": $0.recordingID, "title": $0.title] },
                "next_cursor": nextCursor,
                "has_more": hasMore
            ])

        case "managed_passages":
            let recID = payload["recording_id"] as? String ?? ""
            let cursorValue = payload["cursor"] as? String
            let allRows = passages[recID] ?? []
            let list: [ScarecrowManagedPassage]
            let nextCursor: Any
            let hasMore: Bool
            if paginatePassagesForRecording == recID, cursorValue == nil, allRows.count > 1 {
                list = Array(allRows.prefix(1))
                nextCursor = "passages-page-2"
                hasMore = true
            } else if paginatePassagesForRecording == recID {
                list = Array(allRows.dropFirst(1))
                nextCursor = NSNull()
                hasMore = false
            } else {
                list = allRows
                nextCursor = NSNull()
                hasMore = false
            }
            let revision = passageRevisions[recID] ?? 1
            return ok([
                "schema": "managed_passages_v1",
                "recording_id": recID,
                "revision": revision,
                "projection_digest": hex(Data("projection-\(recID)-\(revision)".utf8)),
                "passages": list.map { p in
                    var d: [String: Any] = [
                        "entry_id": p.entryID,
                        "display_name": p.displayName,
                        "label": p.label,
                        "status": p.libraryPersonID == nil ? "needs_person_binding" : "bound"
                    ]
                    if let lpid = p.libraryPersonID { d["library_person_id"] = lpid }
                    return d
                },
                "next_cursor": nextCursor,
                "has_more": hasMore
            ])

        case "managed_bind_passage":
            bindPayloads.append(payload)
            let recID = payload["recording_id"] as? String ?? ""
            let entryID = payload["entry_id"] as? String ?? ""
            let personID = payload["person_id"] as? String ?? ""
            guard payload["confirmed"] as? Bool == true,
                  people.contains(where: { $0.personID == personID }),
                  let index = evidenceCandidates.firstIndex(where: {
                      $0.recordingID == recID && $0.entryID == entryID
                  }),
                  evidenceCandidates[index].personID == nil,
                  evidenceCandidates[index].revision == payload["expected_revision"] as? Int else {
                return ok([
                    "schema": "managed_passage_bind_v1", "recording_id": recID,
                    "entry_id": entryID, "person_id": personID, "revision": 1,
                    "source_digest": hex(Data("source-\(recID)".utf8)),
                    "projection_digest": hex(Data("projection-\(recID)-1".utf8)),
                    "bound": false
                ])
            }
            let old = evidenceCandidates[index]
            let name = people.first(where: { $0.personID == personID })?.preferredName ?? personID
            let nextRevision = old.revision + 1
            evidenceCandidates[index] = ScarecrowPersonEvidenceCandidate(
                recordingID: old.recordingID, entryID: old.entryID,
                recordingTitle: old.recordingTitle, recordingDate: old.recordingDate,
                startSeconds: old.startSeconds, endSeconds: old.endSeconds,
                durationSeconds: old.durationSeconds, source: old.source,
                excerpt: old.excerpt, personID: personID, personName: name,
                revision: nextRevision
            )
            if var list = passages[recID],
               let passageIndex = list.firstIndex(where: { $0.entryID == entryID }) {
                let passage = list[passageIndex]
                list[passageIndex] = ScarecrowManagedPassage(
                    entryID: passage.entryID, displayName: passage.displayName,
                    label: passage.label, status: "bound", libraryPersonID: personID,
                    expectedRevision: nextRevision
                )
                passages[recID] = list
                passageRevisions[recID] = nextRevision
            }
            return ok([
                "schema": "managed_passage_bind_v1", "recording_id": recID,
                "entry_id": entryID, "person_id": personID, "revision": nextRevision,
                "source_digest": hex(Data("source-\(recID)".utf8)),
                "projection_digest": hex(Data("projection-\(recID)-\(nextRevision)".utf8)),
                "bound": true
            ])

        case "managed_enrollment_preview":
            if enrollmentPreviewDelayNanoseconds > 0 {
                try await Task.sleep(nanoseconds: enrollmentPreviewDelayNanoseconds)
            }
            enrollmentPreviewPayloads.append(payload)
            if refuseEnrollmentPreview {
                return ok([
                    "schema": "managed_enrollment_preview_v1", "preview_digest": NSNull(),
                    "can_apply": false, "reason": "need_same_and_different_person_holdouts",
                    "conflicts": ["need_same_and_different_person_holdouts"],
                    "before": ["correct": 0, "wrong": 0, "rejected": 0],
                    "after": ["correct": 0, "wrong": 0, "rejected": 0]
                ])
            }
            return ok([
                "schema": "managed_enrollment_preview_v1",
                "preview_digest": hex(Data("enroll-digest".utf8)),
                "can_apply": true,
                "reason": NSNull(),
                "conflicts": [] as [String],
                "before": ["correct": 3.0, "wrong": 1.0, "rejected": 0.0],
                "after": ["correct": 4.0, "wrong": 0.0, "rejected": 0.0],
                "model_compatibility": "legacy_checkpoint_unverified"
            ])

        case "managed_enrollment_apply":
            enrollmentApplyPayloads.append(payload)
            guard payload["confirmed"] as? Bool == true else {
                return ok(["schema": "reference_change_result_v1", "applied": false])
            }
            references.append(ScarecrowManagedReferenceRow(
                referenceID: "ref-new-enrolled",
                sourceKind: "exact",
                recordingTitle: "Weekly sync",
                channel: "sys",
                durationSeconds: 8,
                playable: true
            ))
            return ok(["schema": "reference_change_result_v1", "applied": true])

        default:
            return fail("document_validation", "unknown action")
        }
    }

    private func evidenceBody(personID: String) -> [String: Any] {
        let same = evidenceCandidates.filter { $0.personID == personID && $0.reason == nil }
        let different = evidenceCandidates.filter {
            guard let bound = $0.personID else { return false }
            return bound != personID && $0.reason == nil
        }
        let unlinked = evidenceCandidates.filter { $0.personID == nil && $0.reason == nil }
        let unusable = evidenceCandidates.filter {
            guard $0.reason != nil else { return false }
            return $0.personID == nil || $0.personID == personID
        }
        let missing = missingByPerson[personID] ?? derivedMissing(
            same: same, different: different
        )
        return [
            "schema": ScarecrowPersonEvidenceResponse.schemaName,
            "person_id": personID,
            "same_speaker": (misgroupEvidence ? different : same).map(candidateDict),
            "different_speaker": (misgroupEvidence ? same : different).map(candidateDict),
            "unlinked": unlinked.map(candidateDict),
            "unusable": unusable.map(candidateDict),
            "missing": missing,
            "scanned_recordings": scannedRecordings,
            "unreadable_recordings": 0,
            "truncated": truncatedEvidence,
        ]
    }

    private func derivedMissing(
        same: [ScarecrowPersonEvidenceCandidate],
        different: [ScarecrowPersonEvidenceCandidate]
    ) -> [String] {
        if same.isEmpty { return ["no_linked_turns", "no_different_speaker_turns"] }
        var missing: [String] = []
        if Set(same.map(\.recordingID)).count < 2 { missing.append("no_second_linked_recording") }
        if different.isEmpty { missing.append("no_different_speaker_turns") }
        return missing
    }

    private func candidateDict(_ value: ScarecrowPersonEvidenceCandidate) -> [String: Any] {
        var row: [String: Any] = [
            "recording_id": value.recordingID,
            "entry_id": value.entryID,
            "recording_title": value.recordingTitle,
            "recording_date": value.recordingDate,
            "start_seconds": value.startSeconds,
            "end_seconds": value.endSeconds,
            "duration_seconds": value.durationSeconds,
            "source": value.source,
            "excerpt": value.excerpt,
            "person_id": value.personID ?? NSNull(),
            "person_name": value.personName ?? NSNull(),
            "revision": value.revision,
        ]
        if let reason = value.reason { row["reason"] = reason }
        if let canEnroll = value.canEnroll { row["can_enroll"] = canEnroll }
        return row
    }
}
