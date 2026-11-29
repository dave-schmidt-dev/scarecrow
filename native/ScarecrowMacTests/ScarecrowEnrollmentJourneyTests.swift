import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowEnrollmentJourneyTests: XCTestCase {
    func testAFromRecordingAAndPositiveBNegativeCApplyExactPersonAndEvidenceIDs() async throws {
        let bridge = VoiceManagementTestBridge()
        let model = ScarecrowVoiceManagementViewModel(client: ScarecrowVoiceClient(transport: bridge))

        await model.selectPerson(personID: "PersonA")
        XCTAssertEqual(model.selection(for: .enrollment), .init(recordingID: "rec-1", entryID: "pass-a-alt"))
        XCTAssertEqual(model.selection(for: .positiveHoldout), .init(recordingID: "rec-2", entryID: "pass-b"))
        XCTAssertEqual(model.selection(for: .negativeHoldout), .init(recordingID: "rec-3", entryID: "pass-c"))

        let unlinked = try XCTUnwrap(model.evidence?.unlinked.first(where: { $0.entryID == "pass-d" }))
        model.beginLink(unlinked)
        model.setLinkTargetPersonID("PersonB")
        XCTAssertTrue(model.reviewPassageLink())
        let linked = await model.confirmPassageLink()
        XCTAssertTrue(linked)
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.personID, "PersonB")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.recordingID, "rec-3")

        await model.requestEnrollmentPreview(personID: "PersonA")
        let preview = try XCTUnwrap(model.enrollmentPreview)
        XCTAssertTrue(preview.canApply)
        let previewRequest = try XCTUnwrap(bridge.enrollmentPreviewPayloads.last)
        XCTAssertEqual(previewRequest["person_id"] as? String, "PersonA")
        let enrollment = try XCTUnwrap(previewRequest["enrollment"] as? [String: Any])
        XCTAssertEqual(enrollment["recording_id"] as? String, "rec-1")
        XCTAssertEqual(enrollment["entry_id"] as? String, "pass-a-alt")
        let holdouts = try XCTUnwrap(previewRequest["holdouts"] as? [[String: Any]])
        XCTAssertEqual(holdouts.count, 2)
        XCTAssertEqual(holdouts[0]["recording_id"] as? String, "rec-2")
        XCTAssertEqual(holdouts[0]["entry_id"] as? String, "pass-b")
        XCTAssertEqual(holdouts[1]["recording_id"] as? String, "rec-3")
        XCTAssertEqual(holdouts[1]["entry_id"] as? String, "pass-c")

        let applied = await model.confirmEnrollment(personID: "PersonA")
        XCTAssertTrue(applied)
        let applyRequest = try XCTUnwrap(bridge.enrollmentApplyPayloads.last)
        XCTAssertEqual(applyRequest["person_id"] as? String, "PersonA")
        XCTAssertEqual(applyRequest["enrollment"] as? NSDictionary, previewRequest["enrollment"] as? NSDictionary)
        XCTAssertEqual(applyRequest["holdouts"] as? NSArray, previewRequest["holdouts"] as? NSArray)
        XCTAssertEqual(applyRequest["preview_digest"] as? String, preview.previewDigest)
    }

    func testChangingAnySelectionInvalidatesPreviewAndCannotApplyIt() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.evidenceCandidates.append(ScarecrowPersonEvidenceCandidate(
            recordingID: "rec-6", entryID: "pass-f",
            recordingTitle: "Short follow-up", startSeconds: 0, endSeconds: 8,
            durationSeconds: 8, source: "sys", excerpt: "Short comparison",
            personID: "PersonA", personName: "Target Person", revision: 1
        ))
        let model = ScarecrowVoiceManagementViewModel(client: ScarecrowVoiceClient(transport: bridge))
        await model.selectPerson(personID: "PersonA")
        await model.requestEnrollmentPreview(personID: "PersonA")
        XCTAssertNotNil(model.enrollmentPreview)

        XCTAssertTrue(model.selectEvidence(recordingID: "rec-6", entryID: "pass-f", for: .positiveHoldout))
        XCTAssertNil(model.enrollmentPreview)
        let applied = await model.confirmEnrollment(personID: "PersonA")
        XCTAssertFalse(applied)
        XCTAssertTrue(bridge.enrollmentApplyPayloads.isEmpty)

        await model.requestEnrollmentPreview(personID: "PersonA")
        XCTAssertNotNil(model.enrollmentPreview)
        await model.selectPerson(personID: "PersonB")
        let staleTargetApply = await model.confirmEnrollment(personID: "PersonA")
        XCTAssertFalse(staleTargetApply)
        XCTAssertTrue(bridge.enrollmentApplyPayloads.isEmpty)
    }

    func testLatePreviewAfterPersonSwitchCannotAttachToNewProfile() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.enrollmentPreviewDelayNanoseconds = 120_000_000
        let model = ScarecrowVoiceManagementViewModel(client: ScarecrowVoiceClient(transport: bridge))
        await model.selectPerson(personID: "PersonA")

        let previewTask = Task { await model.requestEnrollmentPreview(personID: "PersonA") }
        try await Task.sleep(for: .milliseconds(20))
        await model.selectPerson(personID: "PersonB")
        await previewTask.value

        XCTAssertEqual(model.selectedPersonID, "PersonB")
        XCTAssertNil(model.enrollmentPreview)
        XCTAssertNil(model.enrollmentTargetPersonID)
        XCTAssertTrue(bridge.enrollmentApplyPayloads.isEmpty)
    }

    func testRefusalWithNullDigestIsHumanReadableAndCannotApply() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.refuseEnrollmentPreview = true
        let model = ScarecrowVoiceManagementViewModel(client: ScarecrowVoiceClient(transport: bridge))
        await model.selectPerson(personID: "PersonA")

        await model.requestEnrollmentPreview(personID: "PersonA")
        let refusal = try XCTUnwrap(model.enrollmentPreview)
        XCTAssertNil(refusal.previewDigest)
        XCTAssertFalse(refusal.canApply)
        XCTAssertFalse(refusal.hasScore)
        XCTAssertEqual(
            ScarecrowEnrollmentCopy.conflict("need_same_and_different_person_holdouts"),
            "Choose one comparison turn linked to this person and one linked to someone else."
        )
        let applied = await model.confirmEnrollment(personID: "PersonA")
        XCTAssertFalse(applied)
        XCTAssertTrue(bridge.enrollmentApplyPayloads.isEmpty)
    }

    func testManagedRecordingsAndPassagesFollowBackendPaginationAndRevisionShape() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.paginateRecordings = true
        bridge.paginatePassagesForRecording = "rec-1"
        let client = ScarecrowVoiceClient(transport: bridge)

        let recordings = try await client.managedRecordings()
        XCTAssertEqual(recordings.recordings.map(\.recordingID), ["rec-1", "rec-2", "rec-3"])
        XCTAssertTrue(bridge.calls.contains { $0.payload["cursor"] as? String == "recordings-page-2" })

        let passages = try await client.managedPassages(recordingID: "rec-1")
        XCTAssertEqual(passages.recordingID, "rec-1")
        XCTAssertEqual(passages.revision, 1)
        XCTAssertEqual(passages.passages.map(\.entryID), ["pass-a", "pass-a-alt"])
        XCTAssertTrue(passages.passages.allSatisfy { $0.expectedRevision == 1 })
        XCTAssertTrue(bridge.calls.contains { $0.payload["cursor"] as? String == "passages-page-2" })
    }

    func testEnrollmentPreviewUsesLongBoundedDeadlineAndNormalRequestsKeepConfiguredDeadline() async throws {
        let bridge = VoiceManagementTestBridge()
        let client = ScarecrowVoiceClient(transport: bridge, requestDeadline: 20)

        _ = try await client.managedRecordings()
        XCTAssertEqual(bridge.requestTimeouts.last?.timeout, 20)

        _ = try await client.managedPersonEvidence(personID: "PersonA")
        XCTAssertEqual(bridge.requestTimeouts.last?.timeout, 60)

        _ = try await client.managedEnrollmentPreview(
            personID: "PersonA",
            enrollment: ScarecrowEnrollmentItem(recordingID: "rec-1", entryID: "pass-a"),
            holdouts: (0..<16).map { index in
                ScarecrowEnrollmentItem(recordingID: "holdout-\(index)", entryID: "entry-\(index)")
            }
        )
        XCTAssertEqual(bridge.requestTimeouts.last?.timeout, 600)
        XCTAssertEqual(ScarecrowBridgeClient.boundedDocumentResponseTimeout(700), 600)
        XCTAssertEqual(ScarecrowBridgeClient.boundedDocumentResponseTimeout(-2), 0.01)
    }

    func testEnrollmentLabelsAndScoredPreviewRenderAtStandardAndNarrowWidths() async throws {
        let bridge = VoiceManagementTestBridge()
        let model = ScarecrowVoiceManagementViewModel(client: ScarecrowVoiceClient(transport: bridge))
        await model.selectPerson(personID: "PersonA")
        await model.requestEnrollmentPreview(personID: "PersonA")
        XCTAssertNotNil(model.enrollmentPreview)

        for width in [640, 380] {
            let view = ScrollView {
                ScarecrowVoiceEnrollmentSection(model: model, person: ScarecrowPerson(
                    personID: "PersonA",
                    preferredName: "Target Person",
                    aliases: [],
                    memberIdentities: ["member-PersonA"],
                    referenceCount: 2
                ))
                .padding(12)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .frame(width: CGFloat(width), height: 900)
            .environment(\.colorScheme, .dark)
            let host = NSHostingView(rootView: view)
            host.frame = NSRect(x: 0, y: 0, width: width, height: 900)
            host.appearance = NSAppearance(named: .darkAqua)
            host.layoutSubtreeIfNeeded()

            let rendered = try ScarecrowRenderedText.read(
                host,
                customWords: ["Clip", "Comparison", "Recording", "Suggested"],
                usesLanguageCorrection: true
            ).lowercased()
            let compact = rendered.filter { $0.isLetter || $0.isNumber }
            XCTAssertTrue(compact.contains("addavoiceclip"),
                          "person-first heading at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("voicecliptoadd"), "enrollment role label at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("samepersonanotherrecording"), "same-person label at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("differentsavedperson"), "different-person label at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("suggested"), "automatic choices are labeled at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("weeklysyn"), "enrollment recording at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("planningcall"), "same-person recording at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("separateinterview"), "different-person recording at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("readytoaddthisclip"), "preview result at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("correct34"), "correct counts at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("wrongperson10"), "wrong-person counts at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("noconfidentmatch00"), "unmatched counts at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("someolderclipscouldnotbechecked"),
                          "older-clip limitation at width \(width): \(rendered)")
            XCTAssertTrue(compact.contains("onlytheselectedturns"), "scope of comparison at width \(width): \(rendered)")
        }
    }
}
