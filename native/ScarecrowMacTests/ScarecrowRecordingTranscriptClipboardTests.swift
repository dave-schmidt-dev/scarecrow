import AppKit
import Foundation
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowRecordingTranscriptClipboardTests: XCTestCase {
    func testDetailSpeakerProjectionPreservesIdentitySplitLabelsSeekAndClipboard() async throws {
        let row = ScarecrowRecordingDetailTests.row()
        let digest = String(repeating: "a", count: 64)
        let audioDigest = String(repeating: "b", count: 64)
        let audioSeek: [String: Any] = [
            "status": "seekable", "entry_id": "line_1", "source_digest": digest,
            "source": "sys", "precision": "stt_chunk", "ranges": [[
                "audio_asset_id": "audio_sys", "file": "audio_sys.wav",
                "start_frame": 24_000, "end_frame": 32_000, "sample_rate": 16_000,
                "asset_frames": 320_000, "audio_sha256": audioDigest,
                "byte_count": 100, "modified_ns": 0,
            ]],
        ]
        let payload: [String: Any] = [
            "session_id": row.canonicalDirectoryName,
            "source_sha256": digest,
            "revision": 1,
            "document_version": 4,
            "has_conflict": false,
            "is_read_only": false,
            "has_more": false,
            "entries": [
                [
                    "entry_id": "line_1", "line_index": 0, "source_digest": digest,
                    "entry_type": "transcript", "source": "sys", "elapsed": 2.0,
                    "text": "Human attributed words", "original_text": "Human attributed words",
                    "speaker": "Raw source label", "effective_speaker_resolved": true,
                    "effective_speaker": "Human override", "audio_seek": audioSeek,
                ],
                [
                    "entry_id": "line_2", "line_index": 1, "source_digest": String(repeating: "c", count: 64),
                    "entry_type": "transcript", "source": "sys", "elapsed": 4.0,
                    "text": "Mira said this. Sam replied.", "original_text": "Mira said this. Sam replied.",
                    "effective_speaker_resolved": true,
                    "effective_speaker_parts": [
                        ["speaker": "Mira", "text": "Mira said this."],
                        ["speaker": "Sam", "text": " Sam replied."],
                    ],
                ],
                [
                    "entry_id": "line_3", "line_index": 2, "source_digest": String(repeating: "d", count: 64),
                    "entry_type": "transcript", "source": "sys", "elapsed": 6.0,
                    "text": "Legacy words", "original_text": "Legacy words", "speaker": "Legacy raw",
                ],
            ],
            "history": [], "receipts": [], "retained_corrections": [],
            "summary_chunks": [], "summary_available": false,
        ]
        let document = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload))
        XCTAssertEqual(document.entries.map(\.id), ["line_1", "line_2", "line_3"])
        XCTAssertEqual(document.entries[0].displaySpeaker, "Human override")
        XCTAssertEqual(document.entries[0].audioSeek?.entryID, "line_1")
        XCTAssertEqual(document.entries[0].audioSeek?.status, .seekable)
        XCTAssertEqual(document.entries[1].effectiveSpeakerParts.map(\.speaker), ["Mira", "Sam"])
        XCTAssertEqual(document.entries[2].displaySpeaker, "Legacy raw")

        let model = ScarecrowRecordingDetailTests.model(document)
        await model.select(row)
        XCTAssertEqual(model.entries.map(\.id), ["line_1", "line_2", "line_3"])

        var copied = ""
        XCTAssertTrue(model.copyTranscript(recordingID: row.canonicalDirectoryName) { text in
            copied = text
            return true
        })
        XCTAssertEqual(copied, """
        [00:02] Human override: Human attributed words
        [00:04] Mira: Mira said this.
        [00:04] Sam: Sam replied.
        [00:06] Legacy raw: Legacy words
        """)
    }

    func testCopyUsesAllEffectiveRowsAndReplacesTheIsolatedPasteboard() async throws {
        let row = ScarecrowRecordingDetailTests.row()
        let splitText = "Chris! Dana?"
        let splitDigest = String(repeating: "b", count: 64)
        let entries = [
            ScarecrowRecordingEntry(id: "corrected", lineIndex: 0, sourceDigest: "a", entryType: "transcript",
                source: "mic", elapsed: 2, timestamp: "", text: "Corrected words", originalText: "Original words",
                isModified: true, speaker: "Alice"),
            ScarecrowRecordingEntry(id: "excluded", lineIndex: 1, sourceDigest: "a", entryType: "transcript",
                source: "mic", elapsed: 4, timestamp: "", text: "Removed words", originalText: "Removed words",
                isDeleted: true, speaker: "Removed speaker"),
            ScarecrowRecordingEntry(id: "note", lineIndex: 2, sourceDigest: "a", entryType: "note",
                source: "mic", elapsed: 5, timestamp: "", text: "Private note", originalText: "Private note"),
            ScarecrowRecordingEntry(id: "split", lineIndex: 3, sourceDigest: splitDigest, entryType: "transcript",
                source: "sys", elapsed: 10, timestamp: "", text: splitText, originalText: splitText),
        ]
        let featureMetadata = try JSONSerialization.data(withJSONObject: [
            "__human_speaker_splits_v1__": ["metadata_version": 1, "value": ["version": 1, "splits": [
                "split": ["source_digest": splitDigest, "parts": [
                    ["start": 0, "end": 7, "speaker": "Chris"],
                    ["start": 7, "end": 12, "speaker": "Dana"],
                ]],
            ]]],
        ])
        let document = ScarecrowRecordingDocument(
            sessionID: row.canonicalDirectoryName, sourceSHA256: String(repeating: "a", count: 64), revision: 3,
            entries: entries, summaryText: "Private summary", documentVersion: 4,
            featureMetadataData: featureMetadata,
            recoveredIntervals: [.init(intervalID: "recovered", startSeconds: 8, durationSeconds: 1, text: "Recovered words")],
            recoveredIntervalsIdentity: .init(state: .present, sha256: String(repeating: "f", count: 64)))
        let model = ScarecrowRecordingDetailTests.model(document)
        await model.select(row)
        model.selectedTab = "Summary"

        let pasteboard = NSPasteboard(name: .init("scarecrow-transcript-copy-\(UUID().uuidString)"))
        addTeardownBlock { pasteboard.releaseGlobally() }
        pasteboard.clearContents()
        XCTAssertTrue(pasteboard.writeObjects(["Previous clipboard text" as NSString]))
        XCTAssertTrue(pasteboard.setData(Data([0, 1, 2]), forType: .png))

        XCTAssertTrue(model.copyTranscript(recordingID: row.canonicalDirectoryName) { text in
            ScarecrowClipboardTextWriter.write(text, to: pasteboard)
        })

        XCTAssertEqual(pasteboard.string(forType: .string), """
        [00:02] Alice: Corrected words
        [00:08] Recovered words
        [00:10] Chris: Chris!
        [00:10] Dana: Dana?
        """)
        XCTAssertNil(pasteboard.data(forType: .png), "The production text writer replaces other flavors.")
        XCTAssertNil(pasteboard.string(forType: .fileURL))
        XCTAssertEqual(model.copyStatusMessage, "Transcript copied.")
    }

    func testFailureAndStaleSelectionDoNotReportOrPerformAFalseCopy() async {
        let first = ScarecrowRecordingDetailTests.row("first")
        let second = ScarecrowRecordingDetailTests.row("second")
        let documents = [first, second].reduce(into: [String: ScarecrowRecordingDocument]()) { result, row in
            result[row.canonicalDirectoryName] = ScarecrowRecordingDetailTests.document(row)
        }
        let model = ScarecrowRecordingDetailViewModel(load: { address in
            guard let document = documents[address] else { throw ScarecrowBridgeClientError.invalidFrame }
            return document
        }, edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
           undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
        await model.select(first)
        XCTAssertFalse(model.copyTranscript(recordingID: first.canonicalDirectoryName) { _ in false })
        XCTAssertEqual(model.copyStatusMessage, "Transcript could not be copied. Try again.")

        await model.select(second)
        var attemptedWrite = false
        XCTAssertFalse(model.copyTranscript(recordingID: first.canonicalDirectoryName) { _ in
            attemptedWrite = true
            return true
        })
        XCTAssertFalse(attemptedWrite)
        XCTAssertNil(model.copyStatusMessage)
    }

    func testCopyTranscriptActionStaysVisibleAtNarrowAndWideWidths() async {
        ScarecrowHostingAccessibility.enable(for: self)
        let row = ScarecrowRecordingDetailTests.row()
        let detail = ScarecrowRecordingDetailTests.model(ScarecrowRecordingDetailTests.document(row))
        await detail.select(row)
        let host = NSHostingView(rootView: ScarecrowRecordingDetailView(detail: detail, back: {}, recover: { _ in }))
        host.frame = NSRect(x: 0, y: 0, width: 380, height: 900)
        let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }

        for width in [380, 1_000] {
            window.setContentSize(NSSize(width: width, height: 900))
            host.frame = NSRect(x: 0, y: 0, width: width, height: 900)
            await ScarecrowHostingAccessibility.drain(host)
            let control = await ScarecrowHostingAccessibility.element("scarecrow.recording.copyTranscript", in: host)
            XCTAssertNotNil(control, "Copy Transcript remains available at width \(width).")
            let summaryControl = await ScarecrowHostingAccessibility.element("scarecrow.recording.copySummary", in: host)
            XCTAssertNotNil(summaryControl, "Copy Summary remains available at width \(width).")
        }
    }

    func testCopySummaryCopiesSelectedMarkdownAndReportsFailure() async {
        let row = ScarecrowRecordingDetailTests.row()
        let markdown = "## Summary\nFollow-up agreed.\n\n## Action Items\n- [ ] (Alice) Call the office\n"
        let document = ScarecrowRecordingDocument(
            sessionID: row.canonicalDirectoryName, sourceSHA256: String(repeating: "a", count: 64), revision: 0,
            entries: [ScarecrowRecordingDetailTests.entry()], summaryText: markdown)
        let model = ScarecrowRecordingDetailTests.model(document)
        await model.select(row)
        XCTAssertTrue(model.canCopySummary)

        var copied = ""
        XCTAssertTrue(model.copySummary(recordingID: row.canonicalDirectoryName) { copied = $0; return true })
        XCTAssertEqual(copied, markdown)
        XCTAssertEqual(model.copyStatusMessage, "Summary copied.")

        XCTAssertFalse(model.copySummary(recordingID: row.canonicalDirectoryName) { _ in false })
        XCTAssertEqual(model.copyStatusMessage, "Summary could not be copied. Try again.")

        var attempted = false
        XCTAssertFalse(model.copySummary(recordingID: "other-recording") { _ in attempted = true; return true })
        XCTAssertFalse(attempted, "A stale recording id never copies another recording's summary.")
    }

    func testCopySummaryIsDisabledWithoutSummary() async {
        let row = ScarecrowRecordingDetailTests.row()
        let model = ScarecrowRecordingDetailTests.model(ScarecrowRecordingDetailTests.document(row))
        await model.select(row)
        XCTAssertFalse(model.canCopySummary)
        XCTAssertFalse(model.copySummary(recordingID: row.canonicalDirectoryName) { _ in true })
        XCTAssertNil(model.copyStatusMessage)
    }
}
