import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

/// Headless person-first acceptance: synthetic evidence only. No audio, live
/// recordings, runtime processes or installation are used here.
@MainActor
final class ScarecrowPersonEvidenceTests: XCTestCase {
    private func makeModel(_ bridge: VoiceManagementTestBridge) -> ScarecrowVoiceManagementViewModel {
        ScarecrowVoiceManagementViewModel(client: ScarecrowVoiceClient(transport: bridge))
    }

    private func compact(_ host: NSView) throws -> String {
        let rendered = try ScarecrowRenderedText.read(host).lowercased()
        return rendered.filter { $0.isLetter || $0.isNumber }
    }

    private func containsScrollView(_ view: NSView) -> Bool {
        if view is NSScrollView { return true }
        return view.subviews.contains(where: containsScrollView)
    }

    func testMisleadingTranscriptNamesNeverChooseTheEvidenceIdentity() async throws {
        let bridge = VoiceManagementTestBridge()
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")

        // Every excerpt is deliberately misleading; only the explicit binding counts.
        XCTAssertEqual(model.selectedCandidate(for: .enrollment)?.recordingID, "rec-1")
        XCTAssertEqual(model.selectedCandidate(for: .enrollment)?.personID, "PersonA")
        XCTAssertEqual(model.selectedCandidate(for: .positiveHoldout)?.recordingID, "rec-2")
        XCTAssertEqual(model.selectedCandidate(for: .positiveHoldout)?.personID, "PersonA")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.recordingID, "rec-3")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.personID, "PersonB")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.personName, "Other Person")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.excerpt, "Target Person")
        XCTAssertEqual(model.suggestedRoles, Set(ScarecrowEnrollmentEvidenceRole.allCases))
        XCTAssertNil(model.enrollmentBlockingReason)
        XCTAssertEqual(bridge.evidenceCalls, ["PersonA"], "one bounded evidence scan")
        XCTAssertFalse(bridge.calls.contains {
            ($0.payload["action"] as? String) == "managed_passages"
        }, "selecting a person must not fetch each recording's passages")
        XCTAssertFalse(model.selectEvidence(
            recordingID: "rec-2", entryID: "pass-b", for: .enrollment
        ), "a recording already used by another role cannot be reused")
        XCTAssertEqual(model.selection(for: .enrollment)?.recordingID, "rec-1")

        await model.requestEnrollmentPreview(personID: "PersonA")
        let request = try XCTUnwrap(bridge.enrollmentPreviewPayloads.last)
        XCTAssertEqual(request["person_id"] as? String, "PersonA")
        let enrollment = try XCTUnwrap(request["enrollment"] as? [String: Any])
        XCTAssertEqual(enrollment["recording_id"] as? String, "rec-1")
        XCTAssertEqual(enrollment["entry_id"] as? String, "pass-a")
        let holdouts = try XCTUnwrap(request["holdouts"] as? [[String: Any]])
        XCTAssertEqual(holdouts.map { $0["recording_id"] as? String }, ["rec-2", "rec-3"])
        XCTAssertEqual(holdouts.map { $0["entry_id"] as? String }, ["pass-b", "pass-c"])
    }

    func testNoEligibleEvidenceIsObservableAndSaysWhatToDo() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.evidenceCandidates = [
            ScarecrowPersonEvidenceCandidate(
                recordingID: "rec-4", entryID: "pass-d",
                recordingTitle: "Old notes", recordingDate: "2026-05-01",
                startSeconds: 14, endSeconds: 22, durationSeconds: 8, source: "sys",
                excerpt: "Unlinked corrected turn", revision: 1
            )
        ]
        bridge.missingByPerson["PersonA"] = [
            "no_linked_turns", "no_different_speaker_turns"
        ]
        bridge.legacyOnlyReferences = true
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")

        XCTAssertTrue(model.evidence?.sameSpeaker.isEmpty == true)
        XCTAssertEqual(model.evidence?.unlinked.count, 1, "the advanced flow still has a turn to link")
        XCTAssertNil(model.selection(for: .enrollment))
        XCTAssertNotNil(model.enrollmentBlockingReason)
        XCTAssertTrue(
            model.evidenceGuidance.contains {
                $0.contains("Correct a speaker name in a recording")
            },
            "guidance: \(model.evidenceGuidance)"
        )

        let detailBridge = VoiceManagementTestBridge()
        detailBridge.evidenceCandidates = bridge.evidenceCandidates
        detailBridge.missingByPerson["PersonA"] = bridge.missingByPerson["PersonA"]
        detailBridge.legacyOnlyReferences = true
        let detailModel = makeModel(detailBridge)
        let view = ScarecrowPersonDetailView(
            model: detailModel,
            person: ScarecrowPerson(
                personID: "PersonA", preferredName: "Target Person",
                aliases: [], memberIdentities: ["member-PersonA"], referenceCount: 0
            )
        )
        .frame(width: 420, height: 380)
        .environment(\.colorScheme, .dark)
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 420, height: 380)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        ScarecrowHostingAccessibility.enable(for: self)
        host.layoutSubtreeIfNeeded()

        let deadline = Date().addingTimeInterval(3)
        while Date() < deadline {
            if detailModel.evidence?.personID == "PersonA",
               !detailModel.isLoadingEvidence,
               !detailModel.isBusy {
                break
            }
            await ScarecrowHostingAccessibility.drain(host, duration: 0.05)
        }
        XCTAssertEqual(detailModel.evidence?.personID, "PersonA", "the profile load must complete before inspecting the empty state")
        XCTAssertEqual(detailModel.legacyCount, 1, "older references must remain in profile history")
        let olderReferenceGroup = await ScarecrowHostingAccessibility.element(
            "scarecrow.voicemanagement.references.older", in: host, timeout: 1
        )
        XCTAssertNotNil(olderReferenceGroup, "older references remain grouped")

        let scroll = try XCTUnwrap(ScarecrowHostingAccessibility.mountedScrollView(
            in: host, identifier: "scarecrow.person.detail"
        ), "person details need one usable scroll view")
        let document = try XCTUnwrap(scroll.documentView)
        let clip = scroll.contentView
        XCTAssertGreaterThan(document.bounds.height, clip.bounds.height, "profile content must extend beyond the viewport")
        let start = clip.bounds.origin
        let maximumY = max(document.bounds.minY, document.bounds.maxY - clip.bounds.height)
        let bottomY = document.isFlipped ? maximumY : document.bounds.minY
        clip.scroll(to: NSPoint(x: clip.bounds.origin.x, y: bottomY))
        scroll.reflectScrolledClipView(clip)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertGreaterThan(abs(clip.bounds.origin.y - start.y), 100, "the profile must scroll to its enrollment instructions")

        let text = try compact(host)
        XCTAssertTrue(text.contains("noturnsarelinked"), "OCR: \(text)")
        XCTAssertTrue(text.contains("linkaturntoasavedperson"), "OCR: \(text)")
        XCTAssertTrue(text.contains("correctaspeakername"), "OCR: \(text)")
        XCTAssertFalse(text.contains("calibrated"), "legacy jargon must be gone: \(text)")
    }

    func testAutoSuggestionsChooseAValidTripleWithoutOverridingExplicitChoices() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.evidenceCandidates = [
            ScarecrowPersonEvidenceCandidate(recordingID: "rec-a", entryID: "same-a", personID: "PersonA", personName: "Target Person", revision: 1),
            ScarecrowPersonEvidenceCandidate(recordingID: "rec-b", entryID: "same-b", personID: "PersonA", personName: "Target Person", revision: 1),
            ScarecrowPersonEvidenceCandidate(recordingID: "rec-c", entryID: "same-c", personID: "PersonA", personName: "Target Person", revision: 1),
            ScarecrowPersonEvidenceCandidate(recordingID: "rec-d", entryID: "same-d", personID: "PersonA", personName: "Target Person", revision: 1),
            ScarecrowPersonEvidenceCandidate(recordingID: "rec-b", entryID: "other-b", personID: "PersonB", personName: "Other Person", revision: 1),
        ]
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")

        XCTAssertEqual(model.selectedCandidate(for: .enrollment)?.entryID, "same-a")
        XCTAssertEqual(model.selectedCandidate(for: .positiveHoldout)?.entryID, "same-c")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.entryID, "other-b")
        XCTAssertEqual(model.suggestedRoles, Set(ScarecrowEnrollmentEvidenceRole.allCases))
        XCTAssertNil(model.enrollmentBlockingReason, "auto suggestions must use three different recordings")

        XCTAssertTrue(model.selectEvidence(recordingID: "rec-d", entryID: "same-d", for: .positiveHoldout))
        XCTAssertTrue(model.selectEvidence(recordingID: "rec-c", entryID: "same-c", for: .enrollment))
        await model.loadPersonEvidence(personID: "PersonA")
        XCTAssertEqual(model.selectedCandidate(for: .enrollment)?.entryID, "same-c")
        XCTAssertEqual(model.selectedCandidate(for: .positiveHoldout)?.entryID, "same-d")
        XCTAssertFalse(model.suggestedRoles.contains(.positiveHoldout), "a user's choice remains explicit after refresh")
        XCTAssertFalse(model.suggestedRoles.contains(.enrollment), "explicit enrollment choice survives refresh")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.entryID, "other-b")
    }

    func testOneLinkedRecordingExplainsTheMissingSecondRecording() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.evidenceCandidates = [
            ScarecrowPersonEvidenceCandidate(
                recordingID: "rec-1", entryID: "pass-a",
                recordingTitle: "Weekly sync", startSeconds: 2, endSeconds: 10,
                durationSeconds: 8, source: "sys", excerpt: "Target",
                personID: "PersonA", personName: "Target Person", revision: 1
            ),
            ScarecrowPersonEvidenceCandidate(
                recordingID: "rec-3", entryID: "pass-c",
                recordingTitle: "Separate interview", startSeconds: 0, endSeconds: 9,
                durationSeconds: 9, source: "sys", excerpt: "Other",
                personID: "PersonB", personName: "Other Person", revision: 1
            ),
        ]
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")

        let guidance = model.evidenceGuidance.joined(separator: " ")
        XCTAssertTrue(guidance.contains("choose another turn from this person in a different recording"), guidance)
        XCTAssertNil(model.selection(for: .positiveHoldout))
        XCTAssertNotNil(model.enrollmentBlockingReason)
    }

    func testEvidenceFailureShowsErrorAndRetryRecovers() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.evidenceFailuresRemaining["PersonA"] = 1
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")

        XCTAssertEqual(model.evidenceError, "Could not load turns linked to this person.")
        XCTAssertNil(model.evidence)
        XCTAssertFalse(model.isLoadingEvidence)

        await model.retryEvidence()
        XCTAssertNil(model.evidenceError)
        XCTAssertEqual(model.evidence?.personID, "PersonA")
        XCTAssertEqual(model.selection(for: .enrollment)?.recordingID, "rec-1")
        XCTAssertEqual(bridge.evidenceCalls.filter { $0 == "PersonA" }.count, 2)
    }

    func testStaleEvidenceReloadCannotAttachToANewPerson() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.evidenceDelayNanoseconds = 150_000_000
        let model = makeModel(bridge)

        let first = Task { await model.selectPerson(personID: "PersonA") }
        try await Task.sleep(for: .milliseconds(30))
        await model.selectPerson(personID: "PersonB")
        await first.value

        XCTAssertEqual(model.selectedPersonID, "PersonB")
        XCTAssertEqual(model.evidence?.personID, "PersonB")
        XCTAssertEqual(model.selection(for: .enrollment)?.recordingID, "rec-3")
        XCTAssertTrue(model.evidence?.sameSpeaker.allSatisfy { $0.personID == "PersonB" } == true)
        XCTAssertFalse(model.isLoadingEvidence)
    }

    func testRefreshPreservesAnExplicitEligibleChoice() async throws {
        let bridge = VoiceManagementTestBridge()
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")
        let autoEnrollment = try XCTUnwrap(model.selection(for: .enrollment))

        XCTAssertTrue(model.selectEvidence(
            recordingID: "rec-1", entryID: "pass-a-alt", for: .enrollment
        ))
        let explicit = try XCTUnwrap(model.selection(for: .enrollment))
        XCTAssertNotEqual(autoEnrollment, explicit)
        XCTAssertFalse(model.suggestedRoles.contains(.enrollment))

        await model.loadPersonEvidence(personID: "PersonA")
        XCTAssertEqual(model.selection(for: .enrollment), explicit)
    }

    func testLinkingNeverPicksAPersonImplicitlyAndCancelSendsNothing() async throws {
        let bridge = VoiceManagementTestBridge()
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")
        let unlinked = try XCTUnwrap(model.evidence?.unlinked.first)

        model.beginLink(unlinked)
        XCTAssertNil(model.linkTargetPersonID)
        XCTAssertFalse(model.reviewPassageLink())
        XCTAssertTrue(bridge.bindPayloads.isEmpty)

        model.setLinkTargetPersonID("PersonB")
        XCTAssertTrue(model.reviewPassageLink())
        XCTAssertNotNil(model.pendingPassageLink)
        XCTAssertTrue(bridge.bindPayloads.isEmpty, "review must not send the link")
        model.cancelLinkReview()
        XCTAssertNil(model.pendingPassageLink)
        XCTAssertTrue(bridge.bindPayloads.isEmpty)
    }

    func testReloadDiscardsAStaleLinkReview() async throws {
        let bridge = VoiceManagementTestBridge()
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")
        let unlinked = try XCTUnwrap(model.evidence?.unlinked.first)
        model.beginLink(unlinked)
        model.setLinkTargetPersonID("PersonB")
        XCTAssertTrue(model.reviewPassageLink())

        let index = try XCTUnwrap(bridge.evidenceCandidates.firstIndex { $0.id == unlinked.id })
        let old = bridge.evidenceCandidates[index]
        bridge.evidenceCandidates[index] = ScarecrowPersonEvidenceCandidate(
            recordingID: old.recordingID, entryID: old.entryID,
            recordingTitle: old.recordingTitle, recordingDate: old.recordingDate,
            startSeconds: old.startSeconds, endSeconds: old.endSeconds,
            durationSeconds: old.durationSeconds, source: old.source,
            excerpt: old.excerpt, revision: old.revision + 1
        )
        await model.loadPersonEvidence(personID: "PersonA")

        XCTAssertNil(model.pendingPassageLink, "an old revision must not stay confirmed")
        XCTAssertEqual(model.linkCandidate?.revision, old.revision + 1)
        XCTAssertTrue(bridge.bindPayloads.isEmpty)
    }

    func testCompactPersonDetailUsesAScrollViewAndKeepsContentReadable() async throws {
        let bridge = VoiceManagementTestBridge()
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")

        let view = ScarecrowPersonDetailView(
            model: model,
            person: ScarecrowPerson(
                personID: "PersonA", preferredName: "Target Person",
                aliases: [], memberIdentities: ["member-PersonA"], referenceCount: 2
            )
        )
        .frame(width: 320, height: 520)
        .environment(\.colorScheme, .dark)
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 320, height: 520)
        host.appearance = NSAppearance(named: .darkAqua)
        host.layoutSubtreeIfNeeded()

        XCTAssertTrue(containsScrollView(host), "a compact window must scroll")
        XCTAssertEqual(host.bounds.width, 320, accuracy: 1)
        let text = try compact(host)
        XCTAssertTrue(text.contains("savedvoicereferences"), "OCR: \(text)")
        XCTAssertTrue(text.contains("addavoicereference"), "OCR: \(text)")
        XCTAssertFalse(text.contains("uncalibrated"), "legacy jargon must be gone: \(text)")
    }
}
