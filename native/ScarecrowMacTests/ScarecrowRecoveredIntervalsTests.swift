import AppKit
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class ScarecrowRecoveredIntervalsTests: XCTestCase {
    func testPageDecoderKeepsRecoveredRowsOutsideEditableEntries() throws {
        let digest = String(repeating: "a", count: 64)
        let payload: [String: Any] = [
            "recovered_intervals_identity": ["state": "present", "sha256": digest],
            "recovered_intervals": [[
                "interval_id": "gap-1", "start_s": 8.0,
                "duration_s": 2.5, "text": "Recovered words",
            ]],
        ]
        let page = try XCTUnwrap(ScarecrowRecoveredIntervalsPage.decode(payload))
        XCTAssertEqual(page.identity, .init(state: .present, sha256: digest))
        XCTAssertEqual(page.intervals, [
            .init(intervalID: "gap-1", startSeconds: 8.0,
                  durationSeconds: 2.5, text: "Recovered words"),
        ])
        XCTAssertNil(payload["entries"])
        XCTAssertNil(payload["entry_id"])
    }

    func testRecoveredSpeechIsMergedIntoReadableTranscriptInTimeOrder() {
        let entries = [
            ScarecrowRecordingDetailTests.entry("Before gap", id: "before"),
            ScarecrowRecordingDetailTests.entry("After gap", id: "after"),
        ].enumerated().map { index, entry in
            ScarecrowRecordingEntry(
                id: entry.id, lineIndex: index, sourceDigest: entry.sourceDigest,
                entryType: entry.entryType, source: entry.source,
                elapsed: index == 0 ? 100 : 190, timestamp: entry.timestamp,
                text: entry.text, originalText: entry.originalText)
        }
        let phrase = "Distinct phrase near the end of recovered audio"
        let items = ScarecrowTranscriptTimelineItem.merge(
            entries: entries,
            recovered: [.init(intervalID: "three-minute-gap", startSeconds: 170,
                              durationSeconds: 180, text: phrase)])

        XCTAssertEqual(items.map(\.id), ["entry:before", "recovered:three-minute-gap", "entry:after"])
        XCTAssertEqual(items.compactMap { item -> String? in
            if case .recovered(let interval) = item { return interval.text }
            return nil
        }.filter { $0 == phrase }.count, 1)
    }

    func testOldPeerWithoutOverlayFieldsDecodesAsEmpty() throws {
        let page = try XCTUnwrap(ScarecrowRecoveredIntervalsPage.decode([:]))
        XCTAssertEqual(page.identity, .legacyUnavailable)
        XCTAssertTrue(page.intervals.isEmpty)
        XCTAssertNil(ScarecrowRecoveredIntervalsPage.decode([
            "recovered_intervals": [],
        ]))
        XCTAssertNil(ScarecrowRecoveredIntervalsPage.decode([
            "recovered_intervals_identity": ["state": "absent", "sha256": "x"],
            "recovered_intervals": [],
        ]))
    }

    func testMountedRecordingDetailShowsRecoveredProvenance() async throws {
        let row = ScarecrowRecordingDetailTests.row()
        let document = ScarecrowRecordingDocument(
            sessionID: row.canonicalDirectoryName,
            sourceSHA256: String(repeating: "a", count: 64),
            revision: 0,
            entries: [ScarecrowRecordingDetailTests.entry("Original transcript words")],
            recoveredIntervals: [
                .init(intervalID: "gap-render", startSeconds: 8.0,
                      durationSeconds: 2.5, text: "Synthetic recovered words"),
            ],
            recoveredIntervalsIdentity: .init(
                state: .present, sha256: String(repeating: "b", count: 64)))
        let detail = ScarecrowRecordingDetailTests.model(document)
        await detail.select(row)
        let view = ScarecrowRecordingDetailView(detail: detail, back: {}, recover: { _ in })
        let host = NSHostingView(rootView: view.padding(20)
            .foregroundStyle(Color.scarecrowTextPrimary)
            .background(Color.scarecrowBackground)
            .environment(\.colorScheme, .dark))
        host.frame = NSRect(x: 0, y: 0, width: 380, height: 900)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless],
                              backing: .buffered, defer: false)
        // ARC owns the window while deferred hosting callbacks still reference it.
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        host.layoutSubtreeIfNeeded()
        window.contentView?.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: bitmap)
        XCTAssertGreaterThan(bitmap.pixelsWide, 0)

        let text = mountedText(host)
        XCTAssertTrue(text.contains("Recovered after Stop"), text)
        XCTAssertTrue(text.contains("Recovered"), text)
        XCTAssertTrue(text.contains("00:08"), text)
        XCTAssertTrue(text.contains("+2.5s"), text)
        XCTAssertTrue(text.contains("Synthetic recovered words"), text)
        XCTAssertTrue(text.contains("Original transcript words"), text)
    }

    @MainActor
    func testMultiPageAggregation() async throws {
        let bridge = MockDocumentBridge()
        let gapSHA = String(repeating: "a", count: 64)
        let page1 = ScarecrowRecordingDocumentResponse(
            requestID: "p1",
            command: "recording_document",
            ok: true,
            state: "idle",
            payload: [
                "session_id": "sess_multi",
                "revision": 1,
                "source_sha256": "sha_multi",
                "entries": [
                    ["entry_id": "e0", "line_index": 0, "source_digest": "d0", "text": "Sentence 0."],
                ],
                "has_more": true,
                "next_cursor": 1,
                "recovered_intervals_identity": ["state": "present", "sha256": gapSHA],
                "recovered_intervals": [["interval_id": "gap-1", "start_s": 8.0,
                                          "duration_s": 2.0, "text": "Recovered one"]],
            ]
        )
        let page2 = ScarecrowRecordingDocumentResponse(
            requestID: "p2",
            command: "recording_document",
            ok: true,
            state: "idle",
            payload: [
                "session_id": "sess_multi",
                "revision": 1,
                "source_sha256": "sha_multi",
                "entries": [
                    ["entry_id": "e1", "line_index": 1, "source_digest": "d1", "text": "Sentence 1."],
                ],
                "has_more": false,
                "next_cursor": NSNull(),
                "recovered_intervals_identity": ["state": "present", "sha256": gapSHA],
                "recovered_intervals": [["interval_id": "gap-2", "start_s": 20.0,
                                          "duration_s": 3.0, "text": "Recovered two"]],
            ]
        )
        bridge.multiResponses["recording_document"] = [page1, page2]

        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/tmp"))
        let doc = try await client.loadDocument(sessionID: "sess_multi")

        XCTAssertEqual(doc.sessionID, "sess_multi")
        XCTAssertEqual(doc.entries.count, 2)
        XCTAssertEqual(doc.entries[0].text, "Sentence 0.")
        XCTAssertEqual(doc.entries[1].text, "Sentence 1.")
        XCTAssertEqual(doc.recoveredIntervals.map(\.intervalID), ["gap-1", "gap-2"])
        XCTAssertEqual(doc.recoveredIntervals.map(\.text), ["Recovered one", "Recovered two"])
        XCTAssertEqual(doc.recoveredIntervalsIdentity,
                       .init(state: .present, sha256: gapSHA))
        XCTAssertEqual(bridge.sentCommands.count, 2)
    }

    @MainActor
    func testRecoveredIntervalIdentityDriftRejectsPagination() async {
        let bridge = MockDocumentBridge()
        func page(_ requestID: String, digest: String, hasMore: Bool,
                  cursor: Any, rowID: String) -> ScarecrowRecordingDocumentResponse {
            ScarecrowRecordingDocumentResponse(
                requestID: requestID, command: "recording_document", ok: true,
                state: "idle", payload: [
                    "session_id": "sess_gap_drift", "revision": 1,
                    "source_sha256": "sha_gap_drift", "entries": [],
                    "has_more": hasMore, "next_cursor": cursor,
                    "recovered_intervals_identity": ["state": "present", "sha256": digest],
                    "recovered_intervals": [["interval_id": rowID, "start_s": 1.0,
                                              "duration_s": 1.0, "text": "Recovered"]],
                ])
        }
        bridge.multiResponses["recording_document"] = [
            page("p1", digest: String(repeating: "a", count: 64), hasMore: true,
                 cursor: 1, rowID: "gap-1"),
            page("p2", digest: String(repeating: "b", count: 64), hasMore: false,
                 cursor: NSNull(), rowID: "gap-2"),
        ]
        let client = ScarecrowRecordingDocumentClient(
            bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/tmp"))
        do {
            _ = try await client.loadDocument(sessionID: "sess_gap_drift")
            XCTFail("Changed recovered sidecar identity must reject pagination")
        } catch {
            XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame)
        }
    }

    private func mountedText(_ root: NSView) -> String {
        var seen = Set<ObjectIdentifier>()
        var values: [String] = []
        func value(_ object: NSObject, _ key: String) -> AnyObject? {
            let selector = NSSelectorFromString(key)
            guard object.responds(to: selector) else { return nil }
            return object.perform(selector)?.takeUnretainedValue()
        }
        func walk(_ object: NSObject, depth: Int) {
            guard depth < 32, seen.count < 2_000,
                  seen.insert(ObjectIdentifier(object)).inserted else { return }
            for key in ["accessibilityLabel", "accessibilityValue"] {
                if let text = value(object, key) as? String { values.append(text) }
            }
            if let view = object as? NSView {
                for child in view.subviews { walk(child, depth: depth + 1) }
                for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                    walk(child, depth: depth + 1)
                }
            }
            for key in ["accessibilityChildren", "accessibilityVisibleChildren",
                        "accessibilityChildrenInNavigationOrder"] {
                for child in value(object, key) as? [NSObject] ?? [] {
                    walk(child, depth: depth + 1)
                }
            }
        }
        walk(root, depth: 0)
        return values.joined(separator: "\n")
    }
}
