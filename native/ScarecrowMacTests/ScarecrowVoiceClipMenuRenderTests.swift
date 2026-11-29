import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

/// Mounted headless profile sheet states for saved voice clips.
@MainActor
final class ScarecrowVoiceClipMenuRenderTests: XCTestCase {
    private final class CallbackState {
        var recordingsOpened = false
        var sourceRecordingOpened: String?
    }

    private struct Mounted {
        let host: NSView
        let window: NSWindow
        let model: ScarecrowVoiceManagementViewModel
        let bridge: VoiceManagementTestBridge
        let person: ScarecrowPerson
        let callbacks: CallbackState
    }

    override func setUp() async throws {
        _ = NSApplication.shared
        try await super.setUp()
        ScarecrowHostingAccessibility.enable(for: self)
    }

    private func mount(
        references: [ScarecrowManagedReferenceRow],
        candidates: [ScarecrowPersonEvidenceCandidate],
        width: CGFloat = 640,
        height: CGFloat = 760
    ) throws -> Mounted {
        let bridge = VoiceManagementTestBridge()
        bridge.references = references
        bridge.legacyOnlyReferences = false
        bridge.evidenceCandidates = candidates
        let defaultsSuite = "ScarecrowVoiceClipMenuRenderTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: defaultsSuite))
        let model = ScarecrowVoiceManagementViewModel(
            client: ScarecrowVoiceClient(transport: bridge))
        let person = bridge.people[0]
        let callbacks = CallbackState()
        let view = ScarecrowPersonDetailView(
            model: model,
            person: person,
            onOpenRecordings: { callbacks.recordingsOpened = true },
            onOpenSourceRecording: { callbacks.sourceRecordingOpened = $0 }
        )
        .frame(width: width, height: height)
        .environment(\.colorScheme, .dark)
        .defaultAppStorage(defaults)
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: width, height: height)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(
            contentRect: host.bounds,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            model.stopPlayback()
            window.contentView = nil
            window.close()
            defaults.removePersistentDomain(forName: defaultsSuite)
        }
        return Mounted(
            host: host, window: window, model: model, bridge: bridge,
            person: person, callbacks: callbacks)
    }

    private func waitForProfile(
        _ mounted: Mounted,
        expectedReferenceCount: Int,
        evidenceExpected: Bool = true
    ) async {
        let deadline = Date().addingTimeInterval(5)
        while Date() < deadline {
            if mounted.model.selectedPersonID == mounted.person.personID,
               mounted.model.references.count == expectedReferenceCount,
               !mounted.model.isLoadingEvidence,
               !mounted.model.isBusy,
               !evidenceExpected || mounted.model.evidence?.personID == mounted.person.personID {
                return
            }
            await ScarecrowHostingAccessibility.drain(mounted.host, duration: 0.05)
        }
        XCTFail("The synthetic profile did not finish loading")
    }

    private func renderedText(_ host: NSView) throws -> String {
        try ScarecrowRenderedText.read(host).lowercased()
    }

    private func saveRender(_ host: NSView, name: String) throws {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else {
            XCTFail("Could not render the profile sheet")
            return
        }
        host.effectiveAppearance.performAsCurrentDrawingAppearance {
            host.cacheDisplay(in: host.bounds, to: bitmap)
        }
        guard let directory = ProcessInfo.processInfo.environment[
            "TEST_RUNNER_SCARECROW_SETTINGS_RENDER_DIR"
        ] ?? ProcessInfo.processInfo.environment["SCARECROW_SETTINGS_RENDER_DIR"] else {
            return
        }
        try FileManager.default.createDirectory(
            at: URL(fileURLWithPath: directory), withIntermediateDirectories: true)
        let data = try XCTUnwrap(bitmap.representation(using: .png, properties: [:]))
        try data.write(to: URL(fileURLWithPath: directory)
            .appendingPathComponent("voice-reference.\(name).png"))
    }

    private func targetCandidates() -> [ScarecrowPersonEvidenceCandidate] {
        [
            ScarecrowPersonEvidenceCandidate(
                recordingID: "planning-call",
                entryID: "line-1",
                recordingTitle: "Planning call",
                startSeconds: 4,
                endSeconds: 16,
                durationSeconds: 12,
                source: "mic",
                excerpt: "A long enough clean turn.",
                personID: "PersonA",
                personName: "Target Person",
                revision: 1
            ),
            ScarecrowPersonEvidenceCandidate(
                recordingID: "project-review",
                entryID: "line-2",
                recordingTitle: "Project review",
                startSeconds: 8,
                endSeconds: 20,
                durationSeconds: 12,
                source: "sys",
                excerpt: "Another confirmed turn.",
                personID: "PersonA",
                personName: "Target Person",
                revision: 1
            ),
            ScarecrowPersonEvidenceCandidate(
                recordingID: "weekly-sync",
                entryID: "line-3",
                recordingTitle: "Weekly sync",
                startSeconds: 2,
                endSeconds: 14,
                durationSeconds: 12,
                source: "sys",
                excerpt: "A different person is linked here.",
                personID: "PersonB",
                personName: "Other Person",
                revision: 1
            ),
        ]
    }

    func testEmptyProfileExplainsMissingClipsAndOffersRecordings() async throws {
        let oldClip = ScarecrowManagedReferenceRow(
            referenceID: "older-1",
            sourceKind: "legacy",
            recordingTitle: "Older planning call",
            legacySeconds: 22,
            playable: false
        )
        let mounted = try mount(references: [oldClip], candidates: [])
        await waitForProfile(mounted, expectedReferenceCount: 1)
        try saveRender(mounted.host, name: "empty")

        let text = try renderedText(mounted.host)
        XCTAssertTrue(text.contains("older planning call"), "OCR: \(text)")
        XCTAssertFalse(
            text.contains("link below"),
            "Do not show an unusable speaker-link workflow: \(text)")
        XCTAssertFalse(text.contains("legacy"), "Use plain language: \(text)")
        let advanced = await ScarecrowHostingAccessibility.element(
            ScarecrowVoiceManagementID.evidenceAdvanced, in: mounted.host, timeout: 0.2
        )
        XCTAssertNil(advanced, "Do not offer an empty speaker-link section")
        let openRecordings = await ScarecrowHostingAccessibility.element(
            ScarecrowPersonEvidenceID.openRecordings, in: mounted.host, timeout: 1
        )
        let recordingsButton = try XCTUnwrap(openRecordings, "The empty state needs a route to recordings")
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(recordingsButton) ?? false)
        XCTAssertTrue(mounted.callbacks.recordingsOpened, "The recordings action must call its owner")
    }

    func testPopulatedProfileShowsEachClipAndItsAvailability() async throws {
        let references = [
            ScarecrowManagedReferenceRow(
                referenceID: "exact-1",
                sourceKind: "exact",
                recordingTitle: "Planning call",
                channel: "mic",
                startSeconds: 4,
                endSeconds: 16,
                durationSeconds: 12,
                playable: true
            ),
            ScarecrowManagedReferenceRow(
                referenceID: "older-1",
                sourceKind: "legacy",
                recordingTitle: "Older project review",
                sourceRecordingID: "older-review",
                legacySeconds: 14,
                playable: false
            ),
        ]
        let mounted = try mount(references: references, candidates: targetCandidates())
        await waitForProfile(mounted, expectedReferenceCount: 2)
        try saveRender(mounted.host, name: "populated")

        let text = try renderedText(mounted.host)
        XCTAssertTrue(text.contains("planning call"), "OCR: \(text)")
        XCTAssertTrue(text.contains("older project review"), "OCR: \(text)")
        XCTAssertTrue(text.contains("12.0"), "Clip duration must remain visible: \(text)")
        XCTAssertTrue(
            text.contains("original clip unavailable"),
            "Older clip needs a plain availability label: \(text)")
        XCTAssertFalse(text.contains("legacy"), "Use plain language: \(text)")
        let play = await ScarecrowHostingAccessibility.element(
            ScarecrowVoiceManagementID.playRefButton("exact-1"), in: mounted.host, timeout: 1
        )
        XCTAssertNotNil(play)
        let source = await ScarecrowHostingAccessibility.element(
            "scarecrow.voicemanagement.openSourceRecording.older-1", in: mounted.host, timeout: 1
        )
        let sourceButton = try XCTUnwrap(source)
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(sourceButton) ?? false)
        XCTAssertEqual(mounted.callbacks.sourceRecordingOpened, "older-review")
    }

    func testAtAndOverLimitKeepSavedClipsAndHideNewEnrollmentForm() async throws {
        for count in [10, 13] {
            let clipNames = [
                "Clip Amber", "Clip Birch", "Clip Cedar", "Clip Drift", "Clip Elm",
                "Clip Fern", "Clip Grove", "Clip Hazel", "Clip Indigo", "Clip Juniper",
                "Clip Kestrel", "Clip Linden", "Clip Maple",
            ]
            let references = (0..<count).map { index in
                ScarecrowManagedReferenceRow(
                    referenceID: "exact-\(index)",
                    sourceKind: "exact",
                    recordingTitle: clipNames[index],
                    channel: "mic",
                    startSeconds: 0,
                    endSeconds: 12,
                    durationSeconds: 12,
                    playable: true
                )
            }
            let mounted = try mount(references: references, candidates: targetCandidates())
            await waitForProfile(
                mounted, expectedReferenceCount: count, evidenceExpected: false)
            try saveRender(mounted.host, name: count == 10 ? "at-limit" : "over-limit")

            XCTAssertEqual(mounted.model.references.count, count)
            XCTAssertTrue(
                mounted.bridge.evidenceCalls.isEmpty,
                "Do not load comparison candidates for a full profile")
            let text = try renderedText(mounted.host)
            let normalizedText = String(text.filter { $0.isLetter || $0.isNumber })
            XCTAssertTrue(
                normalizedText.contains("\(count)savedclips"),
                "The visible summary must show all \(count) saved clips: \(text)")
            let atLimit = await ScarecrowHostingAccessibility.element(
                ScarecrowPersonEvidenceID.full, in: mounted.host, timeout: 1
            )
            XCTAssertNotNil(atLimit, "The profile should explain the 10 clip limit at \(count)")
            let enrollment = await ScarecrowHostingAccessibility.element(
                ScarecrowVoiceManagementID.evidenceRolePicker(.enrollment), in: mounted.host,
                timeout: 0.2
            )
            XCTAssertNil(enrollment, "No new sample form at \(count) saved clips")
            let preview = await ScarecrowHostingAccessibility.element(
                ScarecrowVoiceManagementID.enrollmentPreviewButton, in: mounted.host,
                timeout: 0.2
            )
            XCTAssertNil(preview, "Do not show an enrollment action at \(count) saved clips")
            for role in ScarecrowEnrollmentEvidenceRole.allCases {
                let picker = await ScarecrowHostingAccessibility.element(
                    ScarecrowVoiceManagementID.evidenceRolePicker(role), in: mounted.host,
                    timeout: 0.2
                )
                XCTAssertNil(picker, "No evidence picker should remain at \(count) saved clips")
            }
            let linking = await ScarecrowHostingAccessibility.element(
                ScarecrowVoiceManagementID.evidenceAdvanced, in: mounted.host, timeout: 0.2
            )
            XCTAssertNil(linking, "Do not leave the separate linking form at \(count) saved clips")
            let firstClip = await ScarecrowHostingAccessibility.element(
                ScarecrowVoiceManagementID.referenceRow("exact-0"), in: mounted.host, timeout: 1
            )
            XCTAssertNotNil(firstClip, "Saved clips remain visible at \(count) items")
            let play = await ScarecrowHostingAccessibility.element(
                ScarecrowVoiceManagementID.playRefButton("exact-0"), in: mounted.host,
                timeout: 1
            )
            XCTAssertNotNil(play, "Saved clip actions remain available at \(count) items")
        }
    }
}
