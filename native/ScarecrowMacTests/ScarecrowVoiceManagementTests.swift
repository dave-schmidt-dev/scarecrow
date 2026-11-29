import AppKit
import ScarecrowShared
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowVoiceManagementTests: XCTestCase {
    func testCapabilityNegotiation() {
        XCTAssertTrue(ScarecrowVoiceReferenceManagementCapability.isAvailable(in: ["voice_reference_management_v1"]))
        XCTAssertFalse(ScarecrowVoiceReferenceManagementCapability.isAvailable(in: ["saved_speaker_people_v1"]))
        XCTAssertFalse(ScarecrowVoiceReferenceManagementCapability.isAvailable(in: []))
    }

    func testEnrollmentUsesExactFrameEligibilityAtRoundedBoundary() throws {
        let candidate = ScarecrowPersonEvidenceCandidate(
            recordingID: "rec-1", entryID: "line_1", durationSeconds: 10, canEnroll: false)
        let data = try JSONEncoder().encode(candidate)
        let wire = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(wire["can_enroll"] as? Bool, false)
        let decoded = try JSONDecoder().decode(ScarecrowPersonEvidenceCandidate.self, from: data)
        XCTAssertFalse(decoded.isEligibleForEnrollment)
        XCTAssertEqual(decoded.selection.entryID, "line_1")
    }

    func testCodableRoundTrip() throws {
        let original = ScarecrowManagedReferencesResponse(
            schema: "managed_references_v1",
            references: [
                ScarecrowManagedReferenceRow(
                    referenceID: "r1",
                    sourceKind: "exact",
                    recordingTitle: "Meeting",
                    channel: "sys",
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

        let evidence = try await client.managedPersonEvidence(personID: "PersonA")
        XCTAssertEqual(evidence.schema, ScarecrowPersonEvidenceResponse.schemaName)
        XCTAssertEqual(evidence.sameSpeaker.map(\.recordingID), ["rec-1", "rec-1", "rec-2"])
        XCTAssertEqual(evidence.differentSpeaker.map(\.personID), ["PersonB"])
        XCTAssertEqual(evidence.unlinked.map(\.entryID), ["pass-d"])
        XCTAssertEqual(evidence.unusable.map(\.reason), ["audio_unavailable"])
        XCTAssertEqual(evidence.unlinked[0].recordingLabel, "Old notes")
        XCTAssertEqual(evidence.unlinked[0].timestampLabel, "00:14–00:22")
        XCTAssertTrue(bridge.requestTimeouts.contains { $0.timeout == 60 })

        let bound = try await client.managedBindPassage(
            recordingID: "rec-4",
            entryID: "pass-d",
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

    func testSpeakerGroupsMustMatchTheRequestedIdentity() async {
        let bridge = VoiceManagementTestBridge()
        bridge.misgroupEvidence = true
        let client = ScarecrowVoiceClient(transport: bridge)
        do {
            _ = try await client.managedPersonEvidence(personID: "PersonA")
            XCTFail("Evidence grouped under the wrong person must be rejected")
        } catch ScarecrowVoiceClipError.pageRejected { }
        catch { XCTFail("Unexpected error: \(error)") }
    }

    func testInvalidReferenceTimestampsAreReadable() {
        let row = ScarecrowPersonEvidenceCandidate(
            recordingID: "rec-1", entryID: "line_3", startSeconds: Double.greatestFiniteMagnitude,
            endSeconds: Double.greatestFiniteMagnitude)
        XCTAssertEqual(row.timestampLabel, "Time unavailable")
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

    func testRemovingTenthClipLoadsCandidatesWithoutReopeningProfile() async {
        let bridge = VoiceManagementTestBridge()
        bridge.references = (1...10).map {
            ScarecrowManagedReferenceRow(referenceID: "clip-\($0)", sourceKind: "legacy", playable: false)
        }
        let model = ScarecrowVoiceManagementViewModel(client: ScarecrowVoiceClient(transport: bridge))
        await model.selectPerson(personID: "PersonA")
        XCTAssertTrue(model.isProfileFull)
        XCTAssertTrue(bridge.evidenceCalls.isEmpty)

        await model.requestChangePreview(personID: "PersonA", operation: "remove_reference", referenceID: "clip-10")
        let removed = await model.confirmChange(personID: "PersonA")
        XCTAssertTrue(removed)
        XCTAssertEqual(model.references.count, 9)
        XCTAssertEqual(model.evidence?.personID, "PersonA")
        XCTAssertEqual(bridge.evidenceCalls, ["PersonA"])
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
        XCTAssertEqual(model.selection(for: .enrollment)?.recordingID, "rec-1")
        XCTAssertEqual(model.selection(for: .positiveHoldout)?.recordingID, "rec-2")
        XCTAssertEqual(model.selection(for: .negativeHoldout)?.recordingID, "rec-3")
        XCTAssertNil(model.enrollmentBlockingReason)

        // Link the unlinked corrected turn to another saved person explicitly.
        let unlinked = try XCTUnwrap(model.evidence?.unlinked.first)
        model.beginLink(unlinked)
        XCTAssertNil(model.linkTargetPersonID)
        XCTAssertFalse(model.reviewPassageLink(), "linking must not pick a person implicitly")
        model.setLinkTargetPersonID("PersonB")
        XCTAssertTrue(model.reviewPassageLink())
        let linked = await model.confirmPassageLink()
        XCTAssertTrue(linked)
        XCTAssertEqual(bridge.bindPayloads.last?["person_id"] as? String, "PersonB")
        XCTAssertEqual(bridge.bindPayloads.last?["confirmed"] as? Bool, true)
        XCTAssertTrue(model.evidence?.differentSpeaker.contains {
            $0.recordingID == "rec-4" && $0.personID == "PersonB"
        } == true)

        await model.requestEnrollmentPreview(personID: "PersonA")
        guard let prev = model.enrollmentPreview else {
            return XCTFail("expected enrollment preview")
        }
        XCTAssertTrue(prev.canApply)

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
        await mgmtModel.selectPerson(personID: "PersonA")

        let person = try XCTUnwrap(peopleModel.people.first { $0.personID == "PersonA" })

        for width in [640, 380] {
            // 1. ScarecrowPersonDetailView
            let detailView = ScarecrowPersonDetailView(model: mgmtModel, person: person)
                .frame(width: CGFloat(width), height: 800)
                .environment(\.colorScheme, .dark)

            let detailHost = NSHostingView(rootView: detailView)
            detailHost.frame = NSRect(x: 0, y: 0, width: width, height: 800)
            detailHost.appearance = NSAppearance(named: .darkAqua)
            detailHost.layoutSubtreeIfNeeded()
            XCTAssertEqual(detailHost.bounds.width, CGFloat(width), accuracy: 1)
            XCTAssertGreaterThan(detailHost.bounds.height, 0)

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
