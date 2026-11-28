import AppKit
import CryptoKit
import ScarecrowShared
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class VoiceManagementTestBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var calls: [(name: String, payload: [String: Any])] = []
    var requestTimeouts: [(name: String, timeout: TimeInterval)] = []
    var enrollmentPreviewPayloads: [[String: Any]] = []
    var enrollmentApplyPayloads: [[String: Any]] = []
    var paginateRecordings = false
    var paginatePassagesForRecording: String?
    var refuseEnrollmentPreview = false
    var enrollmentPreviewDelayNanoseconds: UInt64 = 0

    var references: [ScarecrowManagedReferenceRow] = [
        ScarecrowManagedReferenceRow(
            referenceID: "ref-exact-1",
            sourceKind: "exact",
            recordingTitle: "Standup 10/12",
            channel: 1,
            startSeconds: 1.0,
            endSeconds: 4.5,
            durationSeconds: 3.5,
            playable: true
        ),
        ScarecrowManagedReferenceRow(referenceID: "ref-legacy-2", sourceKind: "legacy", recordingTitle: "Interview 09/01", legacySeconds: 5.0, playable: false),
    ]

    var deletedPeople: [ScarecrowDeletedPerson] = [
        ScarecrowDeletedPerson(personID: "del-p1", displayName: "Former Colleague")
    ]

    var recordings: [ScarecrowManagedRecording] = [
        ScarecrowManagedRecording(recordingID: "rec-1", title: "Project Sync"),
        ScarecrowManagedRecording(recordingID: "rec-2", title: "Team Huddle"),
        ScarecrowManagedRecording(recordingID: "rec-3", title: "Planning Call")
    ]

    var passages: [String: [ScarecrowManagedPassage]] = [
        "rec-1": [
            ScarecrowManagedPassage(
                entryID: "pass-a",
                displayName: "Target speaker",
                label: "00:15 - 00:22",
                status: "bound",
                libraryPersonID: "PersonA",
                expectedRevision: 1
            ),
            ScarecrowManagedPassage(
                entryID: "pass-a-alt",
                displayName: "Target speaker follow-up",
                label: "00:30 - 00:38",
                status: "bound",
                libraryPersonID: "PersonA",
                expectedRevision: 1
            )
        ],
        "rec-2": [
            ScarecrowManagedPassage(
                entryID: "pass-b",
                displayName: "Target speaker holdout",
                label: "00:10 - 00:18",
                status: "bound",
                libraryPersonID: "PersonA",
                expectedRevision: 1
            )
        ],
        "rec-3": [
            ScarecrowManagedPassage(
                entryID: "pass-c",
                displayName: "Other speaker holdout",
                label: "00:42 - 00:50",
                status: "needs_person_binding",
                libraryPersonID: nil,
                expectedRevision: 1
            )
        ]
    ]
    var passageRevisions = ["rec-1": 1, "rec-2": 1, "rec-3": 1]

    var failPreview = false
    var failApply = false
    var pageDelayNanoseconds: UInt64 = 0
    var mismatchedReferenceEcho = false
    let pcm = Data((0..<160).flatMap { i in withUnsafeBytes(of: Float(i) / 160) { Array($0) } })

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
            func savedPerson(_ id: String, _ name: String) -> [String: Any] {
                [
                    "person_id": id, "preferred_name": name, "aliases": [],
                    "member_identities": ["member-\(id)"], "reference_count": 2,
                    "suggestions_enabled": true, "can_undo": false, "revision": 1
                ]
            }
            return ok([
                "schema": "people_list_v1", "revision": 3,
                "people": [savedPerson("PersonA", "Target Person"), savedPerson("PersonB", "Other Person")]
            ])

        case "managed_references":
            let refDicts = references.map { ref -> [String: Any] in
                var d: [String: Any] = [
                    "reference_id": ref.referenceID,
                    "source_kind": ref.sourceKind,
                    "playable": ref.playable
                ]
                if let t = ref.recordingTitle { d["recording_title"] = t }
                if let c = ref.channel { d["channel"] = c }
                if let s = ref.startSeconds { d["start_seconds"] = s }
                if let e = ref.endSeconds { d["end_seconds"] = e }
                if let dur = ref.durationSeconds { d["duration_seconds"] = dur }
                if let l = ref.legacySeconds { d["legacy_seconds"] = l }
                return d
            }
            return ok([
                "schema": "managed_references_v1",
                "references": refDicts,
                "exact_seconds": 3.5,
                "legacy_count": 1,
                "undo_available": true
            ])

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
            let recID = payload["recording_id"] as? String ?? ""
            let entryID = payload["entry_id"] as? String ?? ""
            let personID = payload["person_id"] as? String ?? ""
            let oldRevision = passageRevisions[recID] ?? 1
            guard payload["confirmed"] as? Bool == true,
                  payload["expected_revision"] as? Int == oldRevision,
                  var list = passages[recID],
                  let index = list.firstIndex(where: { $0.entryID == entryID }),
                  list[index].libraryPersonID == nil else {
                return ok([
                    "schema": "managed_passage_bind_v1", "recording_id": recID,
                    "entry_id": entryID, "person_id": personID, "revision": oldRevision,
                    "source_digest": hex(Data("source-\(recID)".utf8)),
                    "projection_digest": hex(Data("projection-\(recID)-\(oldRevision)".utf8)),
                    "bound": false
                ])
            }
            let old = list[index]
            list[index] = ScarecrowManagedPassage(
                entryID: old.entryID, displayName: old.displayName, label: old.label,
                status: "bound", libraryPersonID: personID, expectedRevision: oldRevision + 1
            )
            passageRevisions[recID] = oldRevision + 1
            passages[recID] = list
            return ok([
                "schema": "managed_passage_bind_v1", "recording_id": recID,
                "entry_id": entryID, "person_id": personID, "revision": oldRevision + 1,
                "source_digest": hex(Data("source-\(recID)".utf8)),
                "projection_digest": hex(Data("projection-\(recID)-\(oldRevision + 1)".utf8)),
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
                recordingTitle: "New Enrollment",
                durationSeconds: 2.8,
                playable: true
            ))
            return ok(["schema": "reference_change_result_v1", "applied": true])

        default:
            return fail("document_validation", "unknown action")
        }
    }
}

@MainActor
final class ScarecrowVoiceManagementTests: XCTestCase {
    func testCapabilityNegotiation() {
        XCTAssertTrue(ScarecrowVoiceReferenceManagementCapability.isAvailable(in: ["voice_reference_management_v1"]))
        XCTAssertFalse(ScarecrowVoiceReferenceManagementCapability.isAvailable(in: ["saved_speaker_people_v1"]))
        XCTAssertFalse(ScarecrowVoiceReferenceManagementCapability.isAvailable(in: []))
    }

    func testCodableRoundTrip() throws {
        let original = ScarecrowManagedReferencesResponse(
            schema: "managed_references_v1",
            references: [
                ScarecrowManagedReferenceRow(
                    referenceID: "r1",
                    sourceKind: "exact",
                    recordingTitle: "Meeting",
                    channel: 1,
                    startSeconds: 0.5,
                    endSeconds: 3.0,
                    durationSeconds: 2.5,
                    playable: true
                )
            ],
            exactSeconds: 2.5,
            legacyCount: 0,
            undoAvailable: true
        )
        let data = try JSONEncoder().encode(original)
        let decoded = try JSONDecoder().decode(ScarecrowManagedReferencesResponse.self, from: data)
        XCTAssertEqual(original, decoded)
    }

    func testVoiceClientManagedCalls() async throws {
        let bridge = VoiceManagementTestBridge()
        let client = ScarecrowVoiceClient(transport: bridge)

        let refs = try await client.managedReferences(personID: "P1")
        XCTAssertEqual(refs.references.count, 2)
        XCTAssertEqual(refs.exactSeconds, 3.5)

        let deleted = try await client.managedDeletedPeople()
        XCTAssertEqual(deleted.deletedPeople.count, 1)

        let prev = try await client.managedChangePreview(personID: "P1", operation: "remove_reference", referenceID: "ref-exact-1")
        XCTAssertEqual(prev.operation, "remove_reference")
        XCTAssertEqual(prev.affectedReferences, 1)

        let apply = try await client.managedChangeApply(
            personID: "P1",
            operation: "remove_reference",
            previewDigest: prev.previewDigest,
            confirmed: true,
            referenceID: "ref-exact-1"
        )
        XCTAssertTrue(apply.applied)

        let recs = try await client.managedRecordings()
        XCTAssertEqual(recs.recordings.count, 3)

        let passages = try await client.managedPassages(recordingID: "rec-1")
        XCTAssertEqual(passages.passages.count, 2)

        let bound = try await client.managedBindPassage(
            recordingID: "rec-3",
            entryID: "pass-c",
            personID: "PersonB",
            expectedRevision: 1,
            confirmed: true
        )
        XCTAssertTrue(bound.bound)

        let enrollItem = ScarecrowEnrollmentItem(recordingID: "rec-1", entryID: "pass-a")
        let enrollPrev = try await client.managedEnrollmentPreview(
            personID: "P1",
            enrollment: enrollItem,
            holdouts: []
        )
        XCTAssertTrue(enrollPrev.canApply)

        let enrollApply = try await client.managedEnrollmentApply(
            personID: "P1",
            enrollment: enrollItem,
            holdouts: [],
            previewDigest: try XCTUnwrap(enrollPrev.previewDigest),
            confirmed: true
        )
        XCTAssertTrue(enrollApply.applied)
    }

    func testReferenceBoundClipOpenProof() async throws {
        let bridge = VoiceManagementTestBridge()
        let client = ScarecrowVoiceClient(transport: bridge)

        let clip = try await client.loadReferenceClip(personID: "P1", referenceID: "ref-exact-1")
        XCTAssertEqual(clip.sampleRate, 16000)
        XCTAssertEqual(clip.channels, 1)
        XCTAssertEqual(clip.frameCount, 160)
        XCTAssertEqual(clip.data.count, 160 * 4)

        // Verifies the call sent exactly person_id and reference_id
        let openCall = bridge.calls.first(where: { $0.name == ScarecrowVoiceWire.openCommand })
        XCTAssertNotNil(openCall)
        XCTAssertEqual(openCall?.payload["person_id"] as? String, "P1")
        XCTAssertEqual(openCall?.payload["reference_id"] as? String, "ref-exact-1")
        XCTAssertNil(openCall?.payload["recording_id"])
    }

    func testManagedReferencePermitBindsEchoAndManifestProof() async throws {
        let bridge = VoiceManagementTestBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let managed = try await client.loadManagedReferenceClip(
            personID: "P1",
            referenceID: "ref-exact-1"
        )
        XCTAssertTrue(managed.permit.authorizes(
            managed.clip,
            personID: "P1",
            referenceID: "ref-exact-1"
        ))
        XCTAssertFalse(managed.permit.authorizes(
            managed.clip,
            personID: "P2",
            referenceID: "ref-exact-1"
        ))

        let player = ScarecrowVoicePlayer()
        XCTAssertEqual(
            player.play(managed.clip),
            .unavailable(ScarecrowVoicePlayback.missingReceipt),
            "managed proof must not change the legacy playback gate"
        )
        XCTAssertEqual(
            player.playManaged(managed, personID: "P2", referenceID: "ref-exact-1"),
            .unavailable("managed-clip-proof-mismatch")
        )

        let next = try await client.loadManagedReferenceClip(
            personID: "P1",
            referenceID: "ref-exact-1"
        )
        XCTAssertTrue(next.permit.authorizes(
            next.clip,
            personID: "P1",
            referenceID: "ref-exact-1"
        ))
        XCTAssertEqual(
            bridge.calls.filter { $0.name == ScarecrowVoiceWire.openCommand }.count,
            2
        )
        XCTAssertEqual(
            bridge.calls.filter { $0.name == ScarecrowVoiceWire.cancelCommand }.count,
            2,
            "each completed clip must release the one-slot bridge transport"
        )
    }

    func testManagedReferencePermitRejectsMismatchedPersonEcho() async {
        let bridge = VoiceManagementTestBridge()
        bridge.mismatchedReferenceEcho = true
        let client = ScarecrowVoiceClient(transport: bridge)
        do {
            _ = try await client.loadManagedReferenceClip(personID: "P1", referenceID: "ref-exact-1")
            XCTFail("mismatched reference echo should be rejected")
        } catch let error as ScarecrowVoiceClipError {
            XCTAssertEqual(error, .pageRejected("reference response does not match request"))
        } catch {
            XCTFail("unexpected error: \(error)")
        }
    }

    func testChangingPersonCancelsPendingReferencePlayback() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.pageDelayNanoseconds = 150_000_000
        let model = ScarecrowVoiceManagementViewModel(client: ScarecrowVoiceClient(transport: bridge))
        await model.selectPerson(personID: "PersonA")

        let playback = Task {
            await model.playReference(personID: "PersonA", referenceID: "ref-exact-1")
        }
        try await Task.sleep(for: .milliseconds(20))
        await model.selectPerson(personID: "PersonB")
        await playback.value

        try await Task.sleep(for: .milliseconds(30))
        XCTAssertNil(model.playingReferenceID)
        XCTAssertFalse(model.isLoadingReference)
        XCTAssertTrue(bridge.calls.contains { $0.name == ScarecrowVoiceWire.cancelCommand })
    }

    func testRemovingReferenceClearsVerifiedManagedClipBeforeApply() async throws {
        let bridge = VoiceManagementTestBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowVoiceManagementViewModel(client: client)
        await model.selectPerson(personID: "PersonA")
        _ = try await client.loadManagedReferenceClip(
            personID: "PersonA",
            referenceID: "ref-exact-1"
        )
        XCTAssertNotNil(client.verifiedClip)

        await model.requestChangePreview(
            personID: "PersonA",
            operation: "remove_reference",
            referenceID: "ref-exact-1"
        )
        let removed = await model.confirmChange(personID: "PersonA")
        XCTAssertTrue(removed)
        XCTAssertNil(client.verifiedClip)
        XCTAssertFalse(client.confirmAvailable)
    }

    func testViewModelSelectionSafety() async throws {
        let bridge = VoiceManagementTestBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowVoiceManagementViewModel(client: client)

        await model.selectPerson(personID: "PersonA")
        XCTAssertEqual(model.selectedPersonID, "PersonA")
        XCTAssertEqual(model.references.count, 2)

        // Request change preview for PersonA
        await model.requestChangePreview(personID: "PersonA", operation: "remove_reference", referenceID: "ref-exact-1")
        XCTAssertNotNil(model.pendingPreview)
        XCTAssertEqual(model.pendingTargetPersonID, "PersonA")

        // Switch selection to PersonB: selection change MUST clear preview and prevent action for wrong person!
        await model.selectPerson(personID: "PersonB")
        XCTAssertNil(model.pendingPreview)
        XCTAssertNil(model.pendingTargetPersonID)

        // Attempting to confirm for PersonA while PersonB is selected is safely refused
        let confirmed = await model.confirmChange(personID: "PersonA")
        XCTAssertFalse(confirmed)
    }

    func testViewModelDestructiveFlowsAndUndo() async throws {
        let bridge = VoiceManagementTestBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowVoiceManagementViewModel(client: client)

        await model.selectPerson(personID: "PersonA")
        await model.refreshDeletedPeople()
        XCTAssertEqual(model.deletedPeople.count, 1)

        // Remove reference
        await model.requestChangePreview(personID: "PersonA", operation: "remove_reference", referenceID: "ref-exact-1")
        let removed = await model.confirmChange(personID: "PersonA")
        XCTAssertTrue(removed)
        XCTAssertEqual(model.references.count, 1)

        // Delete person
        await model.requestChangePreview(personID: "PersonA", operation: "delete_person")
        let deleted = await model.confirmChange(personID: "PersonA")
        XCTAssertTrue(deleted)
        XCTAssertNil(model.selectedPersonID)
        XCTAssertEqual(model.deletedPeople.count, 2)

        // Recover person from deleted profiles
        let restored = await model.undoDeletedPerson(personID: "PersonA")
        XCTAssertTrue(restored)
        XCTAssertEqual(model.deletedPeople.count, 1)

        // Permanently forget remaining deleted profile
        await model.requestDeletedForgetPreview(personID: "del-p1")
        XCTAssertEqual(model.deletedForgetPreview?.affectedReferences, 1)
        XCTAssertEqual(model.deletedPeople.count, 1, "preview alone must preserve the deleted profile")
        let forgotten = await model.confirmDeletedForget(personID: "del-p1")
        XCTAssertTrue(forgotten)
        XCTAssertEqual(model.deletedPeople.count, 0)
    }

    func testForgettingActivePersonClearsAndClosesDetailState() async {
        let bridge = VoiceManagementTestBridge()
        let model = ScarecrowVoiceManagementViewModel(client: ScarecrowVoiceClient(transport: bridge))
        await model.selectPerson(personID: "PersonA")
        let referenceReads = bridge.calls.filter {
            ($0.payload["action"] as? String) == "managed_references"
        }.count

        await model.requestChangePreview(personID: "PersonA", operation: "forget")
        let forgotten = await model.confirmChange(personID: "PersonA")

        XCTAssertTrue(forgotten)
        XCTAssertNil(model.selectedPersonID)
        XCTAssertTrue(model.references.isEmpty)
        XCTAssertEqual(model.exactSeconds, 0)
        XCTAssertNil(model.notice)
        XCTAssertEqual(
            bridge.calls.filter { ($0.payload["action"] as? String) == "managed_references" }.count,
            referenceReads,
            "forgetting an erased person must not reload its stale detail"
        )
    }

    func testViewModelEnrollmentAndPassageBindingJourney() async throws {
        let bridge = VoiceManagementTestBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowVoiceManagementViewModel(client: client)

        await model.selectPerson(personID: "PersonA")
        XCTAssertEqual(model.recordings.count, 3)
        XCTAssertEqual(model.selection(for: .enrollment)?.recordingID, "rec-1")
        XCTAssertEqual(model.selection(for: .positiveHoldout)?.recordingID, "rec-2")
        XCTAssertEqual(model.selection(for: .negativeHoldout)?.recordingID, "rec-3")
        let bound = await model.bindPassage(
            for: .negativeHoldout,
            personID: "PersonB",
            expectedRevision: 1,
            confirmed: true
        )
        XCTAssertTrue(bound)
        await model.requestEnrollmentPreview(personID: "PersonA")
        guard let prev = model.enrollmentPreview else {
            return XCTFail("expected enrollment preview")
        }
        XCTAssertTrue(prev.canApply)

        // Confirm enrollment
        let enrolled = await model.confirmEnrollment(personID: "PersonA")
        XCTAssertTrue(enrolled)
        XCTAssertNil(model.enrollmentPreview)
    }

    func testHeadlessRenderStandardAndNarrowWidths() async throws {
        let bridge = VoiceManagementTestBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let mgmtModel = ScarecrowVoiceManagementViewModel(client: client)
        let peopleModel = ScarecrowPeopleViewModel(client: client)
        await peopleModel.refresh()
        await mgmtModel.refreshDeletedPeople()

        let person = ScarecrowPerson(
            personID: "P1",
            preferredName: "Grace Hopper",
            aliases: ["Admiral"],
            memberIdentities: ["ID-1"],
            referenceCount: 2
        )

        for width in [640, 380] {
            // 1. ScarecrowPersonDetailView
            let detailView = ScarecrowPersonDetailView(model: mgmtModel, person: person)
                .frame(width: CGFloat(width), height: 800)
                .environment(\.colorScheme, .dark)

            let detailHost = NSHostingView(rootView: detailView)
            detailHost.frame = NSRect(x: 0, y: 0, width: width, height: 800)
            detailHost.appearance = NSAppearance(named: .darkAqua)
            detailHost.layoutSubtreeIfNeeded()
            XCTAssertGreaterThan(detailHost.fittingSize.height, 0)
            XCTAssertLessThanOrEqual(detailHost.fittingSize.width, CGFloat(width) + 1)

            // 2. ScarecrowPeopleSectionView with managementModel
            let sectionView = ScrollView {
                ScarecrowPeopleSectionView(model: peopleModel, managementModel: mgmtModel)
                    .padding(12)
            }
            .frame(width: CGFloat(width), height: 800)
            .environment(\.colorScheme, .dark)

            let sectionHost = NSHostingView(rootView: sectionView)
            sectionHost.frame = NSRect(x: 0, y: 0, width: width, height: 800)
            sectionHost.appearance = NSAppearance(named: .darkAqua)
            sectionHost.layoutSubtreeIfNeeded()
            XCTAssertGreaterThan(sectionHost.fittingSize.height, 0)
            XCTAssertLessThanOrEqual(sectionHost.fittingSize.width, CGFloat(width) + 1)
        }
    }
}
