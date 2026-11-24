import AppKit
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class RenderDocumentBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
}

@MainActor
final class ScarecrowRecordingRenderTests: XCTestCase {
    func testNormalAndNarrowSyntheticLibraryAndDetailPNGs() async throws {
        let supplied = ProcessInfo.processInfo.environment["SCARECROW_RECORDINGS_RENDER_DIR"]
        let directory = supplied.map { URL(fileURLWithPath: $0, isDirectory: true) }
            ?? FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-render-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { if supplied == nil { try? FileManager.default.removeItem(at: directory) } }
        let row = ScarecrowRecordingDetailTests.row()
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: URL(fileURLWithPath: "/synthetic"),
            initialRows: [row, ScarecrowRecordingDetailTests.row("interrupted", state: .interrupted),
                          ScarecrowRecordingDetailTests.row("active", state: .active)])
        let client = ScarecrowRecordingDocumentClient(bridge: RenderDocumentBridge(), recordingsDirectory: library.recordingsDirectory)
        let libraryView = ScarecrowRecordingLibraryView(library: library, client: client, autoRefresh: false,
            rename: { _ in }, editDetails: { _ in }, share: { _ in }, recover: { _ in })
        let mic = ScarecrowRecordingDetailTests.entry("We should confirm the delivery window before Friday.")
        let system = ScarecrowRecordingEntry(id: "line_2", lineIndex: 2, sourceDigest: "system-digest",
            entryType: "transcript", source: "sys", elapsed: 26, timestamp: "2026-10-01T09:00:26-04:00",
            text: "The revised schedule is Thursday afternoon.", originalText: "The revised schedule is Thursday afternoon.",
            speaker: "Speaker 2")
        let note = ScarecrowRecordingDetailTests.entry("Confirm the delivery window", id: "archived-note", type: "note", tag: "TASK")
        let populated = ScarecrowRecordingDetailTests.document(entries: [mic, system, note])
        let detail = ScarecrowRecordingDetailTests.model(populated)
        await detail.select(row)
        let detailView = ScarecrowRecordingDetailView(detail: detail, back: {}, recover: { _ in })
        for width in [900, 380] {
            try render(libraryView, width: width, to: directory.appendingPathComponent("library-\(width).png"))
            try render(detailView, width: width, to: directory.appendingPathComponent("detail-\(width).png"))
        }
        let editing = ScarecrowRecordingDetailTests.model(populated)
        await editing.select(row)
        editing.setText("Confirm the delivery window before Thursday.", entry: mic)
        editing.setNote("Send the agreed schedule to the team."); editing.setTag("TASK")
        for width in [900, 380] {
            try render(ScarecrowRecordingDetailView(detail: editing, back: {}, recover: { _ in }, editing: true),
                       width: width, to: directory.appendingPathComponent("edit-draft-\(width).png"))
        }
        let summaryDoc = ScarecrowRecordingDocument(sessionID: row.canonicalDirectoryName,
            sourceSHA256: String(repeating: "a", count: 64), revision: 1,
            entries: [ScarecrowRecordingDetailTests.entry(), ScarecrowRecordingDetailTests.entry("Synthetic task", id: "task", type: "note", tag: "TASK")],
            summaryText: "# Synthetic summary\n\n- An original-source snapshot.")
        let summary = ScarecrowRecordingDetailTests.model(summaryDoc)
        await summary.select(row)
        summary.selectedTab = "Summary"
        try render(ScarecrowRecordingDetailView(detail: summary, back: {}, recover: { _ in }), width: 380,
                   to: directory.appendingPathComponent("summary-380.png"))
        summary.selectedTab = "Transcript"
        try render(ScarecrowRecordingDetailView(detail: summary, back: {}, recover: { _ in }), width: 380,
                   to: directory.appendingPathComponent("task-380.png"))
        let conflict = ScarecrowRecordingDetailTests.model(ScarecrowRecordingDetailTests.document(conflict: true))
        await conflict.select(row)
        try render(ScarecrowRecordingDetailView(detail: conflict, back: {}, recover: { _ in }), width: 380,
                   to: directory.appendingPathComponent("conflict-380.png"))
        detail.setText("Retained synthetic correction", entry: ScarecrowRecordingDetailTests.entry())
        await detail.save()
        try render(detailView, width: 380, to: directory.appendingPathComponent("save-failure-380.png"))
        try render(ScarecrowRecordingDetailView(detail: detail, back: {}, recover: { _ in }, editing: true),
                   width: 380, to: directory.appendingPathComponent("retained-draft-editing-380.png"))
    }

    func testDetailAudioTransportAndApproximateTranscriptSeekAreMounted() async throws {
        let digest = String(repeating: "a", count: 64)
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-audio-detail-ui-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        ScarecrowHostingAccessibility.enable(for: self)

        var row = ScarecrowRecordingDetailTests.row()
        let session = root.appendingPathComponent(row.canonicalDirectoryName)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data([0]).write(to: session.appendingPathComponent("transcript.jsonl"))
        let audioURL = session.appendingPathComponent("audio_sys.wav")
        try Data(repeating: 0, count: 100).write(to: audioURL)
        let attributes = try FileManager.default.attributesOfItem(atPath: audioURL.path)
        let channel = ScarecrowRecordingAudioChannel(name: "imported", segments: [
            .init(number: 1, url: audioURL, duration: 20,
                  byteCount: 100, modifiedAt: attributes[.modificationDate] as? Date),
        ])
        row.audioInventory = .init(channels: [channel])
        let entry = try XCTUnwrap(ScarecrowRecordingEntry.fromDictionary([
            "entry_id": "line_1", "line_index": 0, "source_digest": digest,
            "entry_type": "transcript", "source": "sys", "elapsed": 9.0,
            "timestamp": "2026-10-01T09:00:09Z", "text": "Imported words",
            "original_text": "Imported words",
            "audio_seek": [
                "status": "seekable", "entry_id": "line_1", "source_digest": digest,
                "source": "sys", "precision": "stt_chunk",
                "ranges": [[
                    "audio_asset_id": "audio_sys", "file": "audio_sys.wav",
                    "start_frame": 24_000, "end_frame": 32_000, "sample_rate": 16_000,
                    "asset_frames": 320_000, "audio_sha256": String(repeating: "b", count: 64),
                    "byte_count": 100, "modified_ns": 0,
                ]],
            ],
        ]))
        let legacy = ScarecrowRecordingDetailTests.entry("Legacy transcript line", id: "legacy")
        let detail = ScarecrowRecordingDetailTests.model(
            ScarecrowRecordingDetailTests.document(row, entries: [entry, legacy]))
        await detail.select(row)
        let playback = ScarecrowRecordingPlayback(segmentPlayer: { _, _, _ in {} })
        let host = NSHostingView(rootView: ScarecrowRecordingDetailView(
            detail: detail, back: {}, recover: { _ in }, audioPlayback: playback, audioLibraryRoot: root))
        host.frame = NSRect(x: 0, y: 0, width: 680, height: 900)
        let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        await ScarecrowHostingAccessibility.drain(host)

        for identifier in ["scarecrow.recording.audio.source", "scarecrow.recording.audio.playPause",
                           "scarecrow.recording.audio.back15", "scarecrow.recording.audio.forward15",
                           "scarecrow.recording.seek.line_1"] {
            let element = await ScarecrowHostingAccessibility.element(identifier, in: host)
            XCTAssertNotNil(element, identifier)
        }
        let visibleText = ScarecrowHostingAccessibility.text(in: host)
        XCTAssertTrue(visibleText.contains("≈00:01"))
        XCTAssertTrue(visibleText.contains("Imported"), "Imported audio must not be mislabeled as System")
        let legacySeek = await ScarecrowHostingAccessibility.element("scarecrow.recording.seek.legacy", in: host)
        XCTAssertNil(legacySeek, "Legacy elapsed timestamps without verified ranges must remain noninteractive")

        playback.playVerifiedExcerpts(channel, bounds: [(0.25, 0.5)],
                                      recordingID: row.canonicalDirectoryName, libraryRoot: root)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: host)
            .contains("Verified quote playback · seeking is disabled."))
        let quoteScrubber = await ScarecrowHostingAccessibility.element("scarecrow.recording.audio.seek", in: host)
        XCTAssertNil(quoteScrubber, "Bounded quote playback must not offer a scrubber")
    }

    func testSelectedGeneratedAndHumanSummaryIdentityIncludesFreshness() async throws {
        let supplied = ProcessInfo.processInfo.environment["SCARECROW_RECORDINGS_RENDER_DIR"]
        let directory = supplied.map { URL(fileURLWithPath: $0, isDirectory: true) }
            ?? FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-origin-render-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { if supplied == nil { try? FileManager.default.removeItem(at: directory) } }
        let row = ScarecrowRecordingDetailTests.row()
        let input = String(repeating: "b", count: 64)
        for (origin, title) in [("model", "Selected generated summary"), ("human", "Selected human summary")] {
            for stale in [false, true] {
                let body = "Synthetic \(origin) body \(stale ? "stale" : "current")"
                let selectedInput = stale ? String(repeating: "c", count: 64) : input
                let document = ScarecrowRecordingDocument(sessionID: row.canonicalDirectoryName,
                    sourceSHA256: String(repeating: "a", count: 64), revision: 1, entries: [],
                    summaryText: body, inputDigest: input, selectedSummaryVersionID: "selected",
                    selectedSummaryInputDigest: selectedInput, selectedSummaryStale: stale)
                let detail = ScarecrowRecordingDetailViewModel(load: { _ in document },
                    edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
                    undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
                    summaryList: { address, revision, digest in
                        .init(recordingID: address, revision: revision, inputDigest: digest,
                            selectedVersionID: "selected", listDigest: String(repeating: "d", count: 64),
                            versions: [.init(versionID: "selected", manifestDigest: String(repeating: "e", count: 64),
                                summaryDigest: String(repeating: "f", count: 64), inputDigest: selectedInput,
                                origin: origin, parent: nil, selected: true, stale: stale, derivatives: [],
                                qualification: .init(synthetic: true, loaded: true))], legacyProvenanceUnknown: false)
                    })
                await detail.select(row)
                await detail.reloadSummaryVersions()
                detail.selectedTab = "Summary"
                let freshness = stale ? "out of date after transcript changes" : "current input"
                let otherFreshness = stale ? "current input" : "out of date after transcript changes"
                for width in [380, 900] {
                    try render(ScarecrowRecordingDetailView(detail: detail, back: {}, recover: { _ in }),
                        width: width, to: directory.appendingPathComponent("summary-\(origin)-\(stale)-\(width).png"),
                        expectedText: ["\(title) · \(freshness)", body],
                        absentText: ["\(title) · \(otherFreshness)"])
                }
            }
        }
    }

    func testTwoPeopleDecisionBoundsCandidateScrollAndKeepsControlsReachable() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let candidates = (0..<32).map { index in
            let text = "BEGIN_CANDIDATE_\(index) "
                + String(repeating: "source words remain available for careful speaker assignment. ", count: 12)
                + "END_CANDIDATE_\(index)"
            let words = ScarecrowSpeakerSplitCandidate.words(in: text)
            return ScarecrowSpeakerSplitCandidate(entryID: "candidate-\(index)",
                sourceDigest: String(repeating: "a", count: 64), text: text, words: words)
        }
        let evidence = ScarecrowSpeakerDecisionEvidence(talkSeconds: nil, source: nil, samples: [],
            expectedRevision: 1, expectedSourceSHA256: String(repeating: "b", count: 64),
            splitCandidates: candidates)
        let request = ScarecrowBridgeDecisionRequest(id: "two-people-layout", kind: "speaker",
            prompt: "Assign the two speakers.", options: [], notice: ScarecrowBridgeDecisionRequest.correctionFailedNotice,
            speakerEvidence: evidence)
        let retryEvidence = ScarecrowSpeakerDecisionEvidence(talkSeconds: nil, source: nil, samples: [],
            expectedRevision: 2, expectedSourceSHA256: evidence.expectedSourceSHA256,
            splitCandidates: candidates)
        let retryRequest = ScarecrowBridgeDecisionRequest(id: "two-people-layout-retry", kind: "speaker",
            prompt: "Assign the two speakers again.", options: [],
            notice: ScarecrowBridgeDecisionRequest.correctionFailedNotice, speakerEvidence: retryEvidence)
        XCTAssertEqual(ScarecrowTwoPeopleDecisionSection.bindingKey(for: request),
                       ScarecrowTwoPeopleDecisionSection.bindingKey(for: retryRequest),
                       "Revision-only retries must preserve the owner's current assignments")
        let changedSourceEvidence = ScarecrowSpeakerDecisionEvidence(talkSeconds: nil, source: nil, samples: [],
            expectedRevision: 2, expectedSourceSHA256: String(repeating: "c", count: 64),
            splitCandidates: candidates)
        let changedSourceRequest = ScarecrowBridgeDecisionRequest(id: "two-people-layout-changed", kind: "speaker",
            prompt: "Assign the two speakers.", options: [], speakerEvidence: changedSourceEvidence)
        XCTAssertNotEqual(ScarecrowTwoPeopleDecisionSection.bindingKey(for: request),
                          ScarecrowTwoPeopleDecisionSection.bindingKey(for: changedSourceRequest),
                          "A changed source must reset choices bound to the previous source")
        let model = ScarecrowLocalRecorderViewModel(bridge: RenderDocumentBridge(),
            microphonePermission: CaptureFakePermission())
        let host = NSHostingView(rootView: ScarecrowTwoPeopleDecisionSection(model: model, request: request))
        host.frame = NSRect(x: 0, y: 0, width: 640, height: 760)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }

        host.layoutSubtreeIfNeeded()
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: host)
            .contains(ScarecrowLocalRecorderViewModel.speakerSplitCorrectionFailedCopy),
            "A failed correction notice remains visible while the editor is collapsed")
        let disclosureElement = await ScarecrowHostingAccessibility.element("scarecrow.speaker.two-people", in: host)
        let disclosure = try XCTUnwrap(disclosureElement)
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(disclosure), true)
        await ScarecrowHostingAccessibility.drain(host)

        let scroll = try XCTUnwrap(ScarecrowHostingAccessibility.mountedScrollView(in: host,
            identifier: "scarecrow.speaker.two-people.candidates"))
        let scrollFrame = try XCTUnwrap(ScarecrowHostingAccessibility.frame(of: scroll, in: host))
        XCTAssertGreaterThan(scrollFrame.height, 0)
        XCTAssertLessThanOrEqual(scrollFrame.height, 241, "Candidate growth must stay inside the bounded scroll area")
        let document = try XCTUnwrap(scroll.documentView)
        XCTAssertGreaterThan(document.bounds.height, scrollFrame.height,
                             "All candidates must extend inside the bounded scroll document")

        for identifier in ["scarecrow.speaker.first-person", "scarecrow.speaker.second-person",
                           "scarecrow.speaker.two-people.apply"] {
            let controlElement = await ScarecrowHostingAccessibility.element(identifier, in: host)
            let control = try XCTUnwrap(controlElement)
            let frame = try XCTUnwrap(ScarecrowHostingAccessibility.frame(of: control, in: host))
            XCTAssertFalse(scrollFrame.intersects(frame), "\(identifier) must remain outside candidate scrolling")
        }

        let clip = scroll.contentView
        let maximumY = max(document.bounds.minY, document.bounds.maxY - clip.bounds.height)
        let bottomY = document.isFlipped ? maximumY : document.bounds.minY
        clip.scroll(to: NSPoint(x: clip.bounds.origin.x, y: bottomY))
        scroll.reflectScrolledClipView(clip)
        await ScarecrowHostingAccessibility.drain(host)
        let accessibleText = ScarecrowHostingAccessibility.text(in: host)
        XCTAssertTrue(accessibleText.contains("BEGIN_CANDIDATE_31"))
        XCTAssertTrue(accessibleText.contains("END_CANDIDATE_31"), "The complete candidate text must remain inspectable")
    }

    func testSummaryProvenanceAndBodyIdentityAtNormalAndNarrowWidths() async throws {
        let supplied = ProcessInfo.processInfo.environment["SCARECROW_RECORDINGS_RENDER_DIR"]
        let directory = supplied.map { URL(fileURLWithPath: $0, isDirectory: true) }
            ?? FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-summary-render-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { if supplied == nil { try? FileManager.default.removeItem(at: directory) } }
        let row = ScarecrowRecordingDetailTests.row()
        let current = "Selected verified summary · current input"
        let stale = "Selected verified summary · out of date after transcript changes"
        let legacy = "Legacy original-source snapshot · unknown provenance"
        let markers = ["Current fixture body", "Stale fixture body", "Legacy fixture body"]
        let fixtures: [(name: String, body: String?, version: String?, stale: Bool, disclosure: String)] = [
            ("selected-current", markers[0], "synthetic-current-version", false, current),
            ("selected-stale", markers[1], "synthetic-stale-version", true, stale),
            ("legacy", markers[2], nil, false, legacy),
            ("missing", nil, nil, false, "No summary is available. The transcript remains available.")
        ]
        for fixture in fixtures {
            let markdown = fixture.body.map { "# Synthetic summary\n\n\($0)" }
            let document = ScarecrowRecordingDocument(sessionID: row.canonicalDirectoryName,
                sourceSHA256: String(repeating: "a", count: 64), revision: 1,
                entries: [ScarecrowRecordingDetailTests.entry("Synthetic transcript remains available")],
                summaryText: markdown, inputDigest: String(repeating: "b", count: 64),
                selectedSummaryVersionID: fixture.version,
                selectedSummaryInputDigest: fixture.version.map { _ in String(repeating: fixture.stale ? "c" : "b", count: 64) },
                selectedSummaryStale: fixture.stale)
            // The injected factory never creates the production bridge or reads a recording directory.
            let detail = ScarecrowRecordingDetailTests.model(document)
            await detail.select(row)
            detail.selectedTab = "Summary"
            XCTAssertFalse(detail.isLoading)
            XCTAssertNil(detail.errorMessage)
            XCTAssertEqual(detail.document?.summaryText, markdown)
            XCTAssertEqual(detail.document?.selectedSummaryVersionID, fixture.version)
            XCTAssertEqual(detail.document?.selectedSummaryStale, fixture.stale)
            XCTAssertEqual(detail.document?.entries.first?.text, "Synthetic transcript remains available")
            XCTAssertTrue(detail.canEdit)
            XCTAssertTrue(detail.canExport)
            XCTAssertNil(detail.sourceSummary)
            let expected = [fixture.disclosure] + (fixture.body.map { [$0] } ?? [])
            let absent = markers.filter { $0 != fixture.body } +
                (fixture.version == nil ? [current, stale] : [legacy, fixture.stale ? current : stale]) +
                (fixture.body == nil ? [legacy] : [])
            for width in [380, 900] {
                try render(ScarecrowRecordingDetailView(detail: detail, back: {}, recover: { _ in }),
                    width: width, to: directory.appendingPathComponent("summary-\(fixture.name)-\(width).png"),
                    expectedText: expected, absentText: absent)
            }
        }
        let failure = "Synthetic corrupt summary metadata"
        let errorDetail = ScarecrowRecordingDetailViewModel(
            load: { _ in throw ScarecrowBridgeClientError.commandFailed(failure, code: "document_validation") },
            edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.unavailable("Synthetic edit must remain guarded") },
            undo: { _, _, _ in throw ScarecrowBridgeClientError.unavailable("Synthetic undo must remain guarded") })
        await errorDetail.select(row)
        errorDetail.selectedTab = "Summary"
        XCTAssertFalse(errorDetail.isLoading)
        XCTAssertEqual(errorDetail.errorMessage, failure)
        XCTAssertNil(errorDetail.document)
        XCTAssertNil(errorDetail.sourceSummary)
        XCTAssertFalse(errorDetail.canEdit)
        XCTAssertFalse(errorDetail.canExport)
        XCTAssertFalse(errorDetail.canUndo)
        for width in [380, 900] {
            try render(ScarecrowRecordingDetailView(detail: errorDetail, back: {}, recover: { _ in }),
                width: width, to: directory.appendingPathComponent("summary-error-\(width).png"),
                expectedText: [failure, "Verified recording text is unavailable.", "No summary is available."],
                absentText: markers + [current, stale, legacy, "Original-source snapshot · correction state unavailable"])
        }
    }

    private struct ObserverTextLeaf: NSViewRepresentable {
        func makeNSView(context: Context) -> NSTextField {
            NSTextField(labelWithString: "Synthetic mounted AX sentinel")
        }
        func updateNSView(_ field: NSTextField, context: Context) {}
    }

    func testInterruptedFilterLibraryWithRowTrashControlRendersAtNormalAndNarrowWidths() throws {
        let supplied = ProcessInfo.processInfo.environment["SCARECROW_RECORDINGS_RENDER_DIR"]
        let directory = supplied.map { URL(fileURLWithPath: $0, isDirectory: true) }
            ?? FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-library-controls-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { if supplied == nil { try? FileManager.default.removeItem(at: directory) } }
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-library-root-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root,
            initialRows: [ScarecrowRecordingDetailTests.row(), ScarecrowRecordingDetailTests.row("interrupted", state: .interrupted),
                          ScarecrowRecordingDetailTests.row("interrupted-2", state: .interruptedRecording)])
        let client = ScarecrowRecordingDocumentClient(bridge: RenderDocumentBridge(), recordingsDirectory: root)
        library.filter = .interrupted
        XCTAssertEqual(library.matchingCountLabel, "Interrupted: 2")
        let view = ScarecrowRecordingLibraryView(library: library, client: client, autoRefresh: false)
        for width in [900, 380] {
            try render(view, width: width, to: directory.appendingPathComponent("library-interrupted-\(width).png"))
        }
    }

    func testMountedAccessibilityObserverReadsActualText() throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-ax-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        try render(ObserverTextLeaf(), width: 380,
            to: directory.appendingPathComponent("observer.png"),
            expectedText: ["Synthetic mounted AX sentinel"], absentText: ["Unrelated absent AX sentinel"])
    }

    /// Reads only mounted AppKit/SwiftUI accessibility objects; no document or expected-text input.
    private func displayedText(in root: NSView) -> (text: String, elements: Int) {
        var seen = Set<ObjectIdentifier>()
        var text: [String] = []
        func value(_ object: NSObject, _ name: String) -> AnyObject? {
            let selector = NSSelectorFromString(name)
            guard object.responds(to: selector) else { return nil }
            return object.perform(selector)?.takeUnretainedValue()
        }
        func walk(_ object: NSObject, depth: Int) {
            guard depth < 32, seen.count < 2_000, seen.insert(ObjectIdentifier(object)).inserted else { return }
            for key in ["accessibilityLabel", "accessibilityValue"] {
                let actual = value(object, key)
                if let string = actual as? String { text.append(string) }
                else if let string = actual as? NSAttributedString { text.append(string.string) }
            }
            // Ignored containers can have no AX children while their mounted views own AX nodes.
            // Traverse both trees, deduplicating objects, without reading model/source text.
            if let view = object as? NSView {
                for child in view.subviews { walk(child, depth: depth + 1) }
                for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                    walk(child, depth: depth + 1)
                }
            }
            for key in ["accessibilityChildren", "accessibilityVisibleChildren", "accessibilityChildrenInNavigationOrder"] {
                for child in value(object, key) as? [NSObject] ?? [] { walk(child, depth: depth + 1) }
            }
        }
        walk(root, depth: 0)
        return (text.joined(separator: "\n"), seen.count)
    }

    private func render<V: View>(_ view: V, width: Int, to url: URL,
                                 expectedText: [String] = [], absentText: [String] = []) throws {
        let host = NSHostingView(rootView: ScrollView { view.padding(20) }
            .foregroundStyle(Color.scarecrowTextPrimary)
            .background(Color.scarecrowBackground).environment(\.colorScheme, .dark))
        host.frame = NSRect(x: 0, y: 0, width: CGFloat(width), height: 900)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        host.layoutSubtreeIfNeeded()
        window.contentView?.layoutSubtreeIfNeeded()
        XCTAssertTrue(host.window === window)
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: bitmap)
        XCTAssertGreaterThanOrEqual(bitmap.pixelsWide, width)
        XCTAssertGreaterThanOrEqual(bitmap.pixelsHigh, 900)
        let data = try XCTUnwrap(bitmap.representation(using: .png, properties: [:]))
        XCTAssertGreaterThan(data.count, 1000)
        // Require foreground pixels, not just a successful empty image allocation.
        var colors = Set<String>()
        for x in stride(from: 0, to: bitmap.pixelsWide, by: 8) {
            for y in stride(from: 0, to: bitmap.pixelsHigh, by: 8) {
                if let color = bitmap.colorAt(x: x, y: y) { colors.insert(color.description) }
            }
        }
        XCTAssertGreaterThan(colors.count, 4)
        try data.write(to: url, options: .atomic)
        if !expectedText.isEmpty || !absentText.isEmpty {
            let observed = displayedText(in: host)
            let text = observed.text
            XCTAssertGreaterThan(observed.elements, 1, "Mounted AX observer must traverse actual objects")
            XCTAssertFalse(text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty, "Mounted AX text must not be empty")
            let evidence: [String: Any] = ["evidence_kind": "actual-mounted-accessibility",
                "elements": observed.elements, "text": text, "width": width, "image": url.lastPathComponent]
            try JSONSerialization.data(withJSONObject: evidence, options: [.prettyPrinted, .sortedKeys]).write(
                to: url.deletingPathExtension().appendingPathExtension("ax.json"), options: .atomic)
            for expected in expectedText { XCTAssertTrue(text.contains(expected), "Missing displayed text in \(url.lastPathComponent): \(expected)") }
            for absent in absentText { XCTAssertFalse(text.contains(absent), "Unexpected displayed text in \(url.lastPathComponent): \(absent)") }
        }
    }
}
