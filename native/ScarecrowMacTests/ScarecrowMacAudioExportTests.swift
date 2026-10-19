import AppKit
import AVFAudio
import Foundation
import SwiftUI
import XCTest
@testable import ScarecrowMac

final class ScarecrowMacAudioExportTests: XCTestCase {
    private struct Fixture: Sendable {
        let root: URL
        let exports: URL
        let session: URL
        let row: ScarecrowMacRecordingRow
        var exporter: ScarecrowMacShareExporter { .init(recordingsDirectory: root, exportDirectory: exports) }
    }

    private func fixture(segments: Int = 2) throws -> Fixture {
        let root = FileManager.default.temporaryDirectory.resolvingSymlinksInPath().appendingPathComponent("audio-export-\(UUID())")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("session")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: false)
        try Data().write(to: session.appendingPathComponent("transcript.jsonl"))
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1))
        for index in 1...segments {
            let name = index == 1 ? "audio.wav" : "audio_seg\(index).wav"
            let url = session.appendingPathComponent(name)
            do {
                let file = try AVAudioFile(forWriting: url, settings: format.settings)
                let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 160))
                buffer.frameLength = 160
                buffer.floatChannelData?[0].initialize(repeating: Float(index) / 10, count: 160)
                try file.write(from: buffer)
            }
        }
        let inventory = ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root)
        let row = ScarecrowMacRecordingRow(id: "session", canonicalDirectoryName: "session", displayTitle: "../Meeting / One",
            recordedAt: Date(), source: .local, byteCount: nil, location: .mac, transferBadge: nil,
            enabledActions: [.shareAudio], audioURL: session.appendingPathComponent("audio.wav"), audioInventory: inventory)
        return .init(root: root, exports: root.appendingPathComponent("share-output"), session: session, row: row)
    }

    func testCopiesEverySelectedChannelSegmentInOrder() throws {
        let fixture = try fixture(segments: 3)
        let result = try fixture.exporter.exportAudio(fixture.row, channelName: "mic")
        XCTAssertEqual(result.urls.count, 3)
        for (index, url) in result.urls.enumerated() {
            XCTAssertTrue(url.lastPathComponent.hasSuffix(String(format: "-%04d.wav", index + 1)))
            XCTAssertEqual(try Data(contentsOf: url), try Data(contentsOf: fixture.row.audioInventory.channels[0].segments[index].url))
            XCTAssertFalse(url.lastPathComponent.contains(".."))
        }
        XCTAssertThrowsError(try fixture.exporter.export(fixture.row), "Single-item API must reject truncation")
        XCTAssertThrowsError(try fixture.exporter.exportAudio(fixture.row, channelName: "mixed"))
    }

    func testFailedAndCancelledCopiesRemoveOnlyOwnedPartialsAndPreserveSuccessfulExport() throws {
        let fixture = try fixture()
        let good = try fixture.exporter.exportAudio(fixture.row, channelName: "mic")
        let original = try good.urls.map { try Data(contentsOf: $0) }
        for cancelled in [false, true] {
            let id = UUID()
            XCTAssertThrowsError(try fixture.exporter.exportAudio(fixture.row, channelName: "mic", requestID: id) {
                if cancelled { throw CancellationError() }
                throw CocoaError(.fileWriteOutOfSpace)
            })
            XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.exports.appendingPathComponent(id.uuidString).path))
            XCTAssertEqual(try good.urls.map { try Data(contentsOf: $0) }, original)
        }
        XCTAssertThrowsError(try fixture.exporter.exportAudio(fixture.row, channelName: "mic", requestID: good.id))
        XCTAssertEqual(try good.urls.map { try Data(contentsOf: $0) }, original)
    }

    func testGuardedChangedAndSymlinkAudioRefuseExport() throws {
        let fixture = try fixture()
        let marker = fixture.session.appendingPathComponent(".active")
        try Data().write(to: marker)
        XCTAssertThrowsError(try fixture.exporter.exportAudio(fixture.row, channelName: "mic"))
        try FileManager.default.removeItem(at: marker)
        let id = UUID()
        XCTAssertThrowsError(try fixture.exporter.exportAudio(fixture.row, channelName: "mic", requestID: id) {
            try Data().write(to: marker)
        })
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.exports.appendingPathComponent(id.uuidString).path))
        try FileManager.default.removeItem(at: marker)
        let source = fixture.row.audioInventory.channels[0].segments[0].url
        try FileManager.default.removeItem(at: source)
        try FileManager.default.createSymbolicLink(at: source, withDestinationURL: fixture.row.audioInventory.channels[0].segments[1].url)
        XCTAssertThrowsError(try fixture.exporter.exportAudio(fixture.row, channelName: "mic"))
    }

    @MainActor
    func testHeldExporterSingleFlightPendingAndExactlyOneCorrelatedPayload() async throws {
        let fixture = try fixture()
        let gate = HeldAudioExporter(exporter: fixture.exporter)
        let model = ScarecrowRecordingExportViewModel(export: { row, channel, id in
            try await gate.export(row, channel: channel, id: id)
        }, discard: { fixture.exporter.discardUnpresented($0) })
        model.share(fixture.row, channelName: "mic")
        model.share(fixture.row, channelName: "mic")
        XCTAssertTrue(model.isPending)
        XCTAssertEqual(model.pendingRecordingID, fixture.row.id)
        await gate.waitUntilEntered()
        let calls = await gate.calls
        XCTAssertEqual(calls, 1)
        await gate.release()
        await settle(model)
        XCTAssertFalse(model.isPending)
        XCTAssertEqual(model.payload?.urls.count, 2)
        let id = try XCTUnwrap(model.payload?.id)
        model.share(fixture.row, channelName: "mic")
        XCTAssertEqual(model.payload?.id, id)
        let finalCalls = await gate.calls
        XCTAssertEqual(finalCalls, 1)
    }

    @MainActor
    func testNavigationAndCancellationIgnoreLateSuccessAndAllowRetry() async throws {
        for navigation in [false, true] {
            let fixture = try fixture()
            let gate = HeldAudioExporter(exporter: fixture.exporter)
            let cleaned = expectation(description: "Late output discarded")
            let model = ScarecrowRecordingExportViewModel(export: { row, channel, id in
                try await gate.export(row, channel: channel, id: id)
            }, discard: { result in fixture.exporter.discardUnpresented(result); cleaned.fulfill() })
            model.share(fixture.row, channelName: "mic")
            await gate.waitUntilEntered()
            if navigation { model.navigationChanged() } else { model.cancel() }
            XCTAssertTrue(model.isPending, "Cancellation must drain before retry admission")
            XCTAssertNil(model.payload)
            if !navigation { XCTAssertNotNil(model.errorMessage) }
            await gate.release()
            await fulfillment(of: [cleaned], timeout: 2)
            await settle(model)
            XCTAssertNil(model.payload)
            XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: fixture.exports.path), [])
            model.share(fixture.row, channelName: "mic")
            await settle(model)
            XCTAssertNotNil(model.payload)
        }
    }

    @MainActor
    func testFailedExporterExposesRetry() async throws {
        let fixture = try fixture()
        let model = ScarecrowRecordingExportViewModel(export: { _, _, _ in throw CocoaError(.fileWriteOutOfSpace) }, discard: { _ in })
        model.share(fixture.row, channelName: "mic")
        await settle(model)
        XCTAssertNotNil(model.errorMessage)
        XCTAssertNil(model.payload)
        model.share(fixture.row, channelName: "mic")
        XCTAssertTrue(model.isPending)
        await settle(model)
        XCTAssertNotNil(model.errorMessage)
    }

    @MainActor
    func testPendingAndErrorAreKeyedToTheSharedRecording() async throws {
        let fixture = try fixture()
        let gate = HeldAudioExporter(exporter: fixture.exporter)
        let model = ScarecrowRecordingExportViewModel(export: { row, channel, id in
            try await gate.export(row, channel: channel, id: id)
        }, discard: { fixture.exporter.discardUnpresented($0) })
        model.share(fixture.row, channelName: "mic")
        XCTAssertEqual(model.pendingRecordingID, fixture.row.id)
        XCTAssertNil(model.errorRecordingID)
        model.cancel()
        XCTAssertEqual(model.errorRecordingID, fixture.row.id)
        XCTAssertNotNil(model.errorMessage)
        await gate.release()
        await settle(model)
        model.navigationChanged()
        XCTAssertNil(model.errorRecordingID)
    }

    @MainActor
    func testMountedLibraryAudioExportPendingScopedToRowAndDisablesSearch() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let fixture1 = try fixture()
        let row1 = fixture1.row
        let row2 = ScarecrowMacRecordingRow(
            id: "session_2", canonicalDirectoryName: "session_2", displayTitle: "Second Session",
            recordedAt: Date(), source: .local, byteCount: nil, location: .mac, transferBadge: nil,
            enabledActions: [.shareAudio], audioURL: fixture1.session.appendingPathComponent("audio.wav"),
            audioInventory: row1.audioInventory
        )
        let gate = HeldAudioExporter(exporter: fixture1.exporter)
        let model = ScarecrowRecordingExportViewModel(export: { row, channel, id in
            try await gate.export(row, channel: channel, id: id)
        }, discard: { fixture1.exporter.discardUnpresented($0) })
        // The export lease is process-wide; a failed assertion must not leave it held for later tests.
        addTeardownBlock { @MainActor in await gate.release(); await self.settle(model); model.navigationChanged() }

        let library = ScarecrowMacRecordingsViewModel(
            recordingsDirectory: fixture1.root,
            initialRows: [row1, row2]
        )
        let bridge = CaptureFakeBridge()
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: fixture1.root)

        let view = ScarecrowRecordingLibraryView(
            library: library,
            client: client,
            autoRefresh: false,
            audioExport: model
        )
        let host = NSHostingView(rootView: AnyView(view))
        host.frame = NSRect(x: 0, y: 0, width: 1280, height: 800)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
        }

        await ScarecrowHostingAccessibility.drain(host)

        model.share(row1, channelName: "mic")
        model.share(row1, channelName: "mic")
        await ScarecrowHostingAccessibility.drain(host)

        let calls = await gate.calls
        XCTAssertEqual(calls, 1)

        let pendingElement = await ScarecrowHostingAccessibility.element("scarecrow.recordings.share.pending", in: host)
        let pending = try XCTUnwrap(pendingElement)
        let ancestors = ancestorIdentifiers(of: pending)
        XCTAssertTrue(ancestors.contains("scarecrow.recording.\(row1.id)"))
        XCTAssertFalse(ancestors.contains("scarecrow.recording.\(row2.id)"))

        let search = try XCTUnwrap(ScarecrowHostingAccessibility.elements(in: host).first {
            ScarecrowHostingAccessibility.value($0, "accessibilityRole") as? String == NSAccessibility.Role.textField.rawValue
        }, "The library search field is reachable through AX")
        XCTAssertEqual(ScarecrowHostingAccessibility.isEnabled(search), false)

        let cancelElement = await ScarecrowHostingAccessibility.element("scarecrow.recordings.share.cancel", in: host)
        let cancel = try XCTUnwrap(cancelElement)
        XCTAssertEqual(ScarecrowHostingAccessibility.isEnabled(cancel), true)

        await gate.release()
        await settle(model)
        await ScarecrowHostingAccessibility.drain(host)

        XCTAssertNotNil(model.payload)
        let pendingAfter = await ScarecrowHostingAccessibility.element("scarecrow.recordings.share.pending", in: host, timeout: 0.1)
        XCTAssertNil(pendingAfter)
    }

    @MainActor
    private func ancestorIdentifiers(of element: NSObject) -> [String] {
        var identifiers: [String] = []
        var current: NSObject? = element
        var seen = Set<ObjectIdentifier>()
        while let obj = current, identifiers.count < 60, seen.insert(ObjectIdentifier(obj)).inserted {
            if let id = ScarecrowHostingAccessibility.value(obj, "accessibilityIdentifier") as? String, !id.isEmpty {
                identifiers.append(id)
            }
            if let parent = ScarecrowHostingAccessibility.value(obj, "accessibilityParent") as? NSObject {
                current = parent
            } else if let view = obj as? NSView {
                current = view.superview
            } else {
                break
            }
        }
        return identifiers
    }

    @MainActor
    private func settle(_ model: ScarecrowRecordingExportViewModel) async {
        let deadline = Date().addingTimeInterval(2)
        while model.isPending && Date() < deadline { await Task.yield() }
        XCTAssertFalse(model.isPending)
    }
}

actor HeldAudioExporter {
    let exporter: ScarecrowMacShareExporter
    private(set) var calls = 0
    private var released = false
    private var waiters: [CheckedContinuation<Void, Never>] = []
    private var entered: [CheckedContinuation<Void, Never>] = []
    init(exporter: ScarecrowMacShareExporter) { self.exporter = exporter }
    func waitUntilEntered() async {
        if calls > 0 { return }
        await withCheckedContinuation { entered.append($0) }
    }
    func release() { released = true; waiters.forEach { $0.resume() }; waiters = [] }
    func export(_ row: ScarecrowMacRecordingRow, channel: String, id: UUID) async throws -> ScarecrowMacShareExporter.AudioExport {
        calls += 1; entered.forEach { $0.resume() }; entered = []
        if !released { await withCheckedContinuation { waiters.append($0) } }
        // Deliberately ignore caller cancellation to exercise stale-success disposal.
        return try await Task.detached { try self.exporter.exportAudio(row, channelName: channel, requestID: id) }.value
    }
}
