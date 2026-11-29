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
        XCTAssertEqual(model.selectedCandidate(for: .enrollment)?.entryID, "pass-a-alt")
        XCTAssertEqual(model.selectedCandidate(for: .enrollment)?.personID, "PersonA")
        XCTAssertEqual(model.selectedCandidate(for: .positiveHoldout)?.recordingID, "rec-2")
        XCTAssertEqual(model.selectedCandidate(for: .positiveHoldout)?.personID, "PersonA")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.recordingID, "rec-3")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.personID, "PersonB")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.personName, "Other Person")
        XCTAssertEqual(model.selectedCandidate(for: .negativeHoldout)?.excerpt, "Target Person")
        XCTAssertEqual(model.candidates(for: .enrollment).map(\.entryID), ["pass-a-alt", "pass-b"])
        XCTAssertTrue(model.candidates(for: .positiveHoldout).contains { $0.entryID == "pass-a" },
                      "the short same-person turn stays available for comparison")
        XCTAssertFalse(model.selectEvidence(
            recordingID: "rec-1", entryID: "pass-a", for: .enrollment
        ), "an eight-second turn cannot become the saved clip")
        XCTAssertFalse(model.selectEvidence(
            recordingID: "rec-2", entryID: "pass-b", for: .enrollment
        ), "a recording already used by another role cannot be reused")
        XCTAssertEqual(model.suggestedRoles, Set(ScarecrowEnrollmentEvidenceRole.allCases))
        XCTAssertNil(model.enrollmentBlockingReason)
        XCTAssertEqual(bridge.evidenceCalls, ["PersonA"], "one bounded evidence scan")
        XCTAssertFalse(bridge.calls.contains {
            ($0.payload["action"] as? String) == "managed_passages"
        }, "selecting a person must not fetch each recording's passages")
        XCTAssertEqual(model.selection(for: .enrollment)?.recordingID, "rec-1")

        await model.requestEnrollmentPreview(personID: "PersonA")
        let request = try XCTUnwrap(bridge.enrollmentPreviewPayloads.last)
        XCTAssertEqual(request["person_id"] as? String, "PersonA")
        let enrollment = try XCTUnwrap(request["enrollment"] as? [String: Any])
        XCTAssertEqual(enrollment["recording_id"] as? String, "rec-1")
        XCTAssertEqual(enrollment["entry_id"] as? String, "pass-a-alt")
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
        .frame(width: 420, height: 340)
        .environment(\.colorScheme, .dark)
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 420, height: 340)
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
        XCTAssertEqual(detailModel.legacyCount, 1, "older clips must remain in profile history")
        let olderReferenceRow = await ScarecrowHostingAccessibility.element(
            ScarecrowVoiceManagementID.referenceRow("ref-legacy-2"), in: host, timeout: 1
        )
        XCTAssertNotNil(olderReferenceRow, "older clips stay in the single saved-clip list")
        let topText = try compact(host)
        let accessibilityText = ScarecrowHostingAccessibility.text(in: host)
        XCTAssertTrue(
            accessibilityText.contains("Interview") || topText.contains("interview"),
            "the older reference keeps its recording title: \(accessibilityText) / \(topText)"
        )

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
        XCTAssertTrue(text.contains("novoiceclipisready"), "OCR: \(text)")
        XCTAssertTrue(text.contains("setthespeakerforapassage"), "OCR: \(text)")
        XCTAssertFalse(text.contains("calibrated"), "legacy jargon must be gone: \(text)")
    }

    func testAutoSuggestionsChooseAValidTripleWithoutOverridingExplicitChoices() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.evidenceCandidates = [
            ScarecrowPersonEvidenceCandidate(recordingID: "rec-a", entryID: "same-a", durationSeconds: 12, personID: "PersonA", personName: "Target Person", revision: 1),
            ScarecrowPersonEvidenceCandidate(recordingID: "rec-b", entryID: "same-b", durationSeconds: 11, personID: "PersonA", personName: "Target Person", revision: 1),
            ScarecrowPersonEvidenceCandidate(recordingID: "rec-c", entryID: "same-c", durationSeconds: 13, personID: "PersonA", personName: "Target Person", revision: 1),
            ScarecrowPersonEvidenceCandidate(recordingID: "rec-d", entryID: "same-d", durationSeconds: 14, personID: "PersonA", personName: "Target Person", revision: 1),
            ScarecrowPersonEvidenceCandidate(recordingID: "rec-b", entryID: "other-b", durationSeconds: 9, personID: "PersonB", personName: "Other Person", revision: 1),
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
        XCTAssertNil(model.selection(for: .enrollment),
                     "the only PersonB turn is shorter than ten seconds")
        XCTAssertTrue(model.evidence?.sameSpeaker.allSatisfy { $0.personID == "PersonB" } == true)
        XCTAssertFalse(model.isLoadingEvidence)
    }

    func testRefreshPreservesAnExplicitEligibleChoice() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.evidenceCandidates.append(ScarecrowPersonEvidenceCandidate(
            recordingID: "rec-6", entryID: "pass-f",
            recordingTitle: "Long follow-up", startSeconds: 0, endSeconds: 12,
            durationSeconds: 12, source: "sys", excerpt: "Long comparison",
            personID: "PersonA", personName: "Target Person", revision: 1
        ))
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")
        let autoEnrollment = try XCTUnwrap(model.selection(for: .enrollment))

        XCTAssertTrue(model.selectEvidence(
            recordingID: "rec-6", entryID: "pass-f", for: .enrollment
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
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        ScarecrowHostingAccessibility.enable(for: self)
        host.layoutSubtreeIfNeeded()
        let deadline = Date().addingTimeInterval(3)
        while Date() < deadline {
            if model.evidence?.personID == "PersonA", !model.isLoadingEvidence, !model.isBusy {
                break
            }
            await ScarecrowHostingAccessibility.drain(host, duration: 0.05)
        }

        XCTAssertTrue(containsScrollView(host), "a compact window must scroll")
        XCTAssertEqual(host.bounds.width, 320, accuracy: 1)
        XCTAssertEqual(model.evidence?.personID, "PersonA", "wait for the profile and saved clips to finish loading")
        let heading = await ScarecrowHostingAccessibility.element(
            "scarecrow.voicemanagement.savedClipsHeading", in: host, timeout: 1)
        let text = try compact(host)
        let normalized = text.replacingOccurrences(of: "volce", with: "voice")
        XCTAssertTrue(heading != nil || normalized.contains("savedvoiceclips"), "saved clip heading: \(text)")
        XCTAssertTrue(text.contains("addavoiceclip"), "OCR: \(text)")
        XCTAssertTrue(text.contains("10seconds"), "clip limit explanation: \(text)")
        XCTAssertFalse(text.contains("uncalibrated"), "legacy jargon must be gone: \(text)")
    }

    func testEnrollmentRequiresTenSecondsButShortComparisonTurnsStayAvailable() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.evidenceCandidates = [
            ScarecrowPersonEvidenceCandidate(
                recordingID: "rec-long", entryID: "pass-long",
                recordingTitle: "Long turn", startSeconds: 0, endSeconds: 10,
                durationSeconds: 10, source: "sys", excerpt: "Long",
                personID: "PersonA", personName: "Target Person", revision: 1
            ),
            ScarecrowPersonEvidenceCandidate(
                recordingID: "rec-short", entryID: "pass-short",
                recordingTitle: "Short turn", startSeconds: 0, endSeconds: 6,
                durationSeconds: 6, source: "sys", excerpt: "Short",
                personID: "PersonA", personName: "Target Person", revision: 1
            ),
            ScarecrowPersonEvidenceCandidate(
                recordingID: "rec-other", entryID: "pass-other",
                recordingTitle: "Other person", startSeconds: 0, endSeconds: 9,
                durationSeconds: 9, source: "sys", excerpt: "Other",
                personID: "PersonB", personName: "Other Person", revision: 1
            ),
        ]
        let model = makeModel(bridge)
        await model.selectPerson(personID: "PersonA")

        XCTAssertEqual(model.selectedCandidate(for: .enrollment)?.entryID, "pass-long")
        XCTAssertEqual(model.selectedCandidate(for: .positiveHoldout)?.entryID, "pass-short")
        XCTAssertFalse(model.candidates(for: .enrollment).contains { $0.entryID == "pass-short" })
        XCTAssertTrue(model.candidates(for: .positiveHoldout).contains { $0.entryID == "pass-short" })
        XCTAssertFalse(model.selectEvidence(
            recordingID: "rec-short", entryID: "pass-short", for: .enrollment
        ), "a six-second turn is too short to save")
        XCTAssertTrue(model.selectEvidence(
            recordingID: "rec-short", entryID: "pass-short", for: .positiveHoldout
        ), "a short turn still works as a comparison")
        XCTAssertNil(model.enrollmentBlockingReason)
    }

    func testFullProfileShowsOneClipListAndHidesTheSamplePicker() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.references = (0..<13).map { index in
            ScarecrowManagedReferenceRow(
                referenceID: "ref-full-\(index)",
                sourceKind: "exact",
                recordingTitle: "Call \(index)",
                durationSeconds: 12,
                playable: true
            )
        }
        let model = makeModel(bridge)

        let view = ScarecrowPersonDetailView(
            model: model,
            person: ScarecrowPerson(
                personID: "PersonA", preferredName: "Target Person",
                aliases: [], memberIdentities: ["member-PersonA"], referenceCount: 13
            )
        )
        .frame(width: 420, height: 520)
        .environment(\.colorScheme, .dark)
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 420, height: 520)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        host.layoutSubtreeIfNeeded()
        ScarecrowHostingAccessibility.enable(for: self)
        let deadline = Date().addingTimeInterval(3)
        while Date() < deadline {
            if model.isProfileFull, !model.isBusy { break }
            await ScarecrowHostingAccessibility.drain(host, duration: 0.05)
        }
        XCTAssertTrue(model.isProfileFull, "wait for saved clips before checking the full state")

        let fullState = await ScarecrowHostingAccessibility.element(
            ScarecrowPersonEvidenceID.full, in: host, timeout: 1
        )
        XCTAssertNotNil(fullState, "the full state must be visible")
        let firstReference = await ScarecrowHostingAccessibility.element(
            ScarecrowVoiceManagementID.referenceRow("ref-full-0"), in: host, timeout: 1
        )
        XCTAssertNotNil(firstReference, "all saved clips stay in one list")
        let enrollmentPicker = await ScarecrowHostingAccessibility.element(
            ScarecrowVoiceManagementID.evidenceRolePicker(.enrollment), in: host, timeout: 0.2
        )
        XCTAssertNil(enrollmentPicker, "the sample picker is hidden when the profile is full")
        let recordingsButton = await ScarecrowHostingAccessibility.element(
            ScarecrowPersonEvidenceID.openRecordings, in: host, timeout: 0.2
        )
        XCTAssertNil(recordingsButton, "recording and linking actions are hidden when the profile is full")
        XCTAssertTrue(bridge.evidenceCalls.isEmpty, "a full profile shows its limit without scanning evidence")

        let labels = ScarecrowHostingAccessibility.text(in: host)
        let text = try compact(host)
        XCTAssertTrue(
            labels.contains("13 saved clips") || text.contains("13savedclips"),
            "full-state copy: \(labels) / \(text)"
        )
        XCTAssertTrue(labels.contains("Remove 4 to add another"), "full-state next step must use the actual count: \(labels)")
        XCTAssertTrue(text.contains("remove4toaddanother"), "the full-state notice is visible before scrolling: \(text)")
        XCTAssertFalse(labels.contains("Add a Voice Clip"), "full profiles hide the add controls")
        XCTAssertFalse(labels.contains("Link a turn"), "full profiles hide the linking controls")
    }

    func testEmptyEvidenceOffersOpenRecordingsAsThePrimaryAction() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.evidenceCandidates = []
        bridge.missingByPerson["PersonA"] = ["no_linked_turns", "no_different_speaker_turns"]
        let model = makeModel(bridge)
        var events: [String] = []
        let view = ScarecrowPersonDetailView(
            model: model,
            person: ScarecrowPerson(
                personID: "PersonA", preferredName: "Target Person",
                aliases: [], memberIdentities: ["member-PersonA"], referenceCount: 0
            ),
            onOpenRecordings: { events.append("recordings") },
            onDismiss: { events.append("dismiss") }
        )
        .frame(width: 420, height: 420)
        .environment(\.colorScheme, .dark)
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 420, height: 420)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        ScarecrowHostingAccessibility.enable(for: self)
        let deadline = Date().addingTimeInterval(3)
        while Date() < deadline {
            if model.evidence?.personID == "PersonA", !model.isLoadingEvidence, !model.isBusy { break }
            await ScarecrowHostingAccessibility.drain(host, duration: 0.05)
        }
        XCTAssertTrue(model.evidence?.unlinked.isEmpty == true)
        XCTAssertTrue(model.candidates(for: .enrollment).isEmpty)

        let openButton = await ScarecrowHostingAccessibility.element(
            ScarecrowPersonEvidenceID.openRecordings, in: host, timeout: 1
        )
        let button = try XCTUnwrap(openButton, "the empty state needs an Open Recordings action")
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(button) == true)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(events, ["dismiss", "recordings"], "the sheet closes before Recordings opens")
        let linkingDisclosure = await ScarecrowHostingAccessibility.element(
            ScarecrowVoiceManagementID.evidenceAdvanced, in: host, timeout: 0.2
        )
        XCTAssertNil(linkingDisclosure, "the linking disclosure is hidden when nothing can be linked")

        let labels = ScarecrowHostingAccessibility.text(in: host)
        XCTAssertTrue(labels.contains("Open Recordings"), "empty-state action: \(labels)")
        XCTAssertTrue(labels.localizedCaseInsensitiveContains("select a passage"), "empty-state instructions: \(labels)")
        XCTAssertTrue(labels.localizedCaseInsensitiveContains("confirm Target Person as the speaker"), "empty-state instructions: \(labels)")
        XCTAssertEqual(labels.components(separatedBy: "10 seconds").count - 1, 1, "the minimum is stated once: \(labels)")
        XCTAssertFalse(labels.contains("Link a turn to a saved person"), "no empty link section: \(labels)")

        let noRouteHost = NSHostingView(rootView: ScarecrowVoiceEnrollmentSection(
            model: model,
            person: ScarecrowPerson(
                personID: "PersonA", preferredName: "Target Person",
                aliases: [], memberIdentities: ["member-PersonA"], referenceCount: 0
            )
        ).frame(width: 420, height: 420))
        noRouteHost.frame = NSRect(x: 0, y: 0, width: 420, height: 420)
        await ScarecrowHostingAccessibility.drain(noRouteHost)
        let unavailableRoute = await ScarecrowHostingAccessibility.element(
            ScarecrowPersonEvidenceID.openRecordings, in: noRouteHost, timeout: 0.2
        )
        XCTAssertNil(unavailableRoute, "there is no inert Open Recordings button without a callback")
        XCTAssertTrue(
            ScarecrowHostingAccessibility.text(in: noRouteHost).localizedCaseInsensitiveContains("select a passage"),
            "without a route, the empty state still explains what to do"
        )
    }

    func testReferenceRowsUseRecordingTitlesAndExactDurationAndOpenSourceAfterDismiss() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.references = [
            ScarecrowManagedReferenceRow(
                referenceID: "ref-source", sourceKind: "exact",
                recordingTitle: "Planning call", sourceRecordingID: "recording-source",
                startSeconds: 4, endSeconds: 16, durationSeconds: 12,
                playable: false
            ),
            ScarecrowManagedReferenceRow(
                referenceID: "ref-older", sourceKind: "legacy",
                legacySeconds: 93, playable: false
            ),
        ]
        let model = makeModel(bridge)

        var events: [String] = []
        let view = ScarecrowPersonDetailView(
            model: model,
            person: ScarecrowPerson(
                personID: "PersonA", preferredName: "Target Person",
                aliases: [], memberIdentities: ["member-PersonA"], referenceCount: 2
            ),
            onOpenRecordings: nil,
            onOpenSourceRecording: { events.append("recording:\($0)") },
            onDismiss: { events.append("dismiss") }
        )
        .frame(width: 620, height: 720)
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 620, height: 720)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        ScarecrowHostingAccessibility.enable(for: self)
        let deadline = Date().addingTimeInterval(3)
        while Date() < deadline {
            if model.references.contains(where: { $0.referenceID == "ref-source" }), !model.isBusy { break }
            await ScarecrowHostingAccessibility.drain(host, duration: 0.05)
        }
        XCTAssertTrue(model.references.contains(where: { $0.referenceID == "ref-source" }), "wait for saved clips before checking their actions")

        let sourceButton = await ScarecrowHostingAccessibility.element(
            "scarecrow.voicemanagement.openSourceRecording.ref-source", in: host, timeout: 1
        )
        let button = try XCTUnwrap(sourceButton, "source action appears only for a known recording and callback")
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(button) == true)
        XCTAssertEqual(events, ["dismiss", "recording:recording-source"])

        let labels = ScarecrowHostingAccessibility.text(in: host)
        XCTAssertTrue(labels.contains("Planning call"), "recording title: \(labels)")
        XCTAssertTrue(labels.contains("Clip 2"), "untitled clip number: \(labels)")
        XCTAssertTrue(labels.contains("Original clip unavailable"), "unplayable source copy: \(labels)")
        XCTAssertFalse(labels.contains("93.0 s"), "legacy aggregate duration is not exact clip duration: \(labels)")
        XCTAssertFalse(labels.contains("s of verified audio"), "the profile does not show aggregate duration: \(labels)")
    }

    func testSourceRecordingButtonIsHiddenWithoutCallback() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.references = [ScarecrowManagedReferenceRow(
            referenceID: "ref-no-callback", sourceKind: "exact",
            recordingTitle: "Planning call", sourceRecordingID: "recording-source",
            durationSeconds: 12, playable: true
        )]
        let model = makeModel(bridge)
        let host = NSHostingView(rootView: ScarecrowPersonDetailView(
            model: model,
            person: ScarecrowPerson(
                personID: "PersonA", preferredName: "Target Person",
                aliases: [], memberIdentities: ["member-PersonA"], referenceCount: 1
            )
        ).frame(width: 520, height: 520))
        host.frame = NSRect(x: 0, y: 0, width: 520, height: 520)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        ScarecrowHostingAccessibility.enable(for: self)
        let deadline = Date().addingTimeInterval(3)
        while Date() < deadline {
            if model.references.contains(where: { $0.referenceID == "ref-no-callback" }), !model.isBusy { break }
            await ScarecrowHostingAccessibility.drain(host, duration: 0.05)
        }
        XCTAssertTrue(model.references.contains(where: { $0.referenceID == "ref-no-callback" }))

        let sourceButton = await ScarecrowHostingAccessibility.element(
            "scarecrow.voicemanagement.openSourceRecording.ref-no-callback", in: host, timeout: 0.2
        )
        XCTAssertNil(sourceButton, "a source action without a callback would do nothing")
    }

    func testUndoRemainsReachableWhenNoSavedClipsRemain() async throws {
        let bridge = VoiceManagementTestBridge()
        bridge.references = []
        let model = makeModel(bridge)
        let host = NSHostingView(rootView: ScarecrowPersonDetailView(
            model: model,
            person: ScarecrowPerson(
                personID: "PersonA", preferredName: "Target Person",
                aliases: [], memberIdentities: ["member-PersonA"], referenceCount: 0
            )
        ).frame(width: 420, height: 520))
        host.frame = NSRect(x: 0, y: 0, width: 420, height: 520)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        ScarecrowHostingAccessibility.enable(for: self)
        let deadline = Date().addingTimeInterval(3)
        while Date() < deadline {
            if model.undoAvailable, !model.isBusy { break }
            await ScarecrowHostingAccessibility.drain(host, duration: 0.05)
        }
        XCTAssertTrue(model.references.isEmpty)
        XCTAssertTrue(model.undoAvailable)

        let undoButton = await ScarecrowHostingAccessibility.element(
            ScarecrowVoiceManagementID.undoButton, in: host, timeout: 1
        )
        XCTAssertNotNil(undoButton, "Undo remains available when the last clip has been removed")
    }
}
