import AppKit
import Foundation
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowRecordingTranscriptClipboardTests: XCTestCase {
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
        XCTAssertEqual(model.transcriptCopyStatusMessage, "Transcript copied.")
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
        XCTAssertEqual(model.transcriptCopyStatusMessage, "Transcript could not be copied. Try again.")

        await model.select(second)
        var attemptedWrite = false
        XCTAssertFalse(model.copyTranscript(recordingID: first.canonicalDirectoryName) { _ in
            attemptedWrite = true
            return true
        })
        XCTAssertFalse(attemptedWrite)
        XCTAssertNil(model.transcriptCopyStatusMessage)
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
        }
    }
}
