import AVFAudio
import Foundation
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
    private func settle(_ model: ScarecrowRecordingExportViewModel) async {
        let deadline = Date().addingTimeInterval(2)
        while model.isPending && Date() < deadline { await Task.yield() }
        XCTAssertFalse(model.isPending)
    }
}

private actor HeldAudioExporter {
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
