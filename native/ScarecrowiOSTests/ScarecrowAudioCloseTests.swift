import AVFoundation
import Foundation
import ScarecrowShared
import Speech
@testable import ScarecrowiOS
import XCTest

final class ScarecrowAudioCloseTests: XCTestCase {
    private func directory() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("audio-close-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    private func worker(_ handoff: ScarecrowPCMBufferHandoff,
                        close: @escaping @Sendable (ScarecrowWAVWriter) throws -> Void = { try $0.closeDurably() }) -> ScarecrowAudioWorker {
        .init(handoff: handoff, counters: ScarecrowTapCounters(), onPeak: { _ in }, onFailure: { _ in }, closeWriter: close)
    }

    private func enqueueAudio(_ handoff: ScarecrowPCMBufferHandoff) throws {
        let format = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 1024))
        buffer.frameLength = 1024
        for index in 0..<1024 { buffer.floatChannelData![0][index] = 0.25 }
        XCTAssertNil(handoff.copyFromTap(buffer))
    }

    func testRealWorkerReportsZeroSamplesAndRetainsMarker() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("audio.wav")
        let marker = url.appendingPathExtension("incomplete")
        try Data("open".utf8).write(to: marker)
        let writer = ScarecrowWAVWriter(url: url)
        try writer.open()
        let subject = worker(.init())
        subject.start(writer: writer)
        XCTAssertEqual(subject.finish(clearingMarkerAt: marker), .zeroSamples)
        XCTAssertEqual(subject.finish(clearingMarkerAt: marker), .zeroSamples)
        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path))
    }

    func testAnalysisOverflowStopsTheStreamAndMarksCoverageIncomplete() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("audio.wav")
        let marker = url.appendingPathExtension("incomplete")
        try Data("open".utf8).write(to: marker)
        let handoff = ScarecrowPCMBufferHandoff(capacity: 16, maximumFrames: 1_024, maximumChannels: 1)
        let format = try XCTUnwrap(AVAudioFormat(
            commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 1_024))
        buffer.frameLength = 1_024
        for index in 0..<1_024 { buffer.floatChannelData![0][index] = 0.25 }
        for _ in 0..<8 { XCTAssertNil(handoff.copyFromTap(buffer)) }

        let terminated = DispatchSemaphore(value: 0)
        let subject = ScarecrowAudioWorker(
            handoff: handoff,
            counters: ScarecrowTapCounters(),
            onPeak: { _ in },
            onFailure: { _ in },
            onAnalysisInputDropped: { terminated.signal() })
        var continuation: AsyncStream<AnalyzerInput>.Continuation!
        let input = AsyncStream<AnalyzerInput>(bufferingPolicy: .bufferingNewest(1)) {
            continuation = $0
        }
        subject.setAnalysisInput(continuation)
        let writer = ScarecrowWAVWriter(url: url)
        try writer.open()
        subject.start(writer: writer)

        XCTAssertEqual(terminated.wait(timeout: .now() + 2), .success)
        XCTAssertEqual(subject.finish(clearingMarkerAt: marker), .durablyClosed)
        XCTAssertFalse(subject.hasCompleteAnalysisInput())

        var remainingInputs = 0
        for await _ in input { remainingInputs += 1 }
        XCTAssertLessThanOrEqual(remainingInputs, 1)
    }

    func testMissingWorkerWriterCannotProveClose() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let subject = worker(.init())
        XCTAssertEqual(subject.finish(clearingMarkerAt: root.appendingPathComponent("missing")), .unavailable)
        XCTAssertFalse(ScarecrowSpeechCloseOutcome.unavailable.isAudioProvenClosed)
    }

    func testActualWriterSyncFailurePropagatesThroughSerialWorker() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("audio.wav")
        let marker = url.appendingPathExtension("incomplete")
        try Data("open".utf8).write(to: marker)
        let writer = ScarecrowWAVWriter(url: url, synchronizeFile: { _ in throw CocoaError(.fileWriteUnknown) })
        try writer.open()
        let handoff = ScarecrowPCMBufferHandoff()
        let subject = worker(handoff)
        subject.start(writer: writer)
        try enqueueAudio(handoff)
        guard case .failed = subject.finish(clearingMarkerAt: marker) else { return XCTFail("fsync failure was lost") }
        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path))
    }

    func testCloseFailureAndDuplicateFinishReturnSameFailure() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let writer = ScarecrowWAVWriter(url: root.appendingPathComponent("audio.wav"))
        try writer.open()
        let handoff = ScarecrowPCMBufferHandoff()
        let subject = worker(handoff, close: { writer in
            try writer.closeDurably()
            throw CocoaError(.fileWriteUnknown)
        })
        subject.start(writer: writer)
        try enqueueAudio(handoff)
        let first = subject.finish(clearingMarkerAt: root.appendingPathComponent("marker"))
        guard case .failed = first else { return XCTFail("close failure was lost") }
        XCTAssertEqual(first, subject.finish(clearingMarkerAt: root.appendingPathComponent("marker")))
    }

    private final class FinishLogSink: ScarecrowLogSink, @unchecked Sendable {
        private let lock = NSLock()
        private var entries: [ScarecrowLogRecord] = []
        private var flushes = 0
        func write(_ record: ScarecrowLogRecord) { lock.withLock { entries.append(record) } }
        func flush() { lock.withLock { flushes += 1 } }
        var records: [ScarecrowLogRecord] { lock.withLock { entries } }
        var flushCount: Int { lock.withLock { flushes } }
    }

    func testFinishLogsAndFlushesFailureExactlyOnceWithoutContent() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sink = FinishLogSink()
        let logger = ScarecrowLog(sinks: [sink])
        let writer = ScarecrowWAVWriter(url: root.appendingPathComponent("private-title.wav"))
        try writer.open()
        let subject = ScarecrowAudioWorker(handoff: .init(), counters: ScarecrowTapCounters(),
            onPeak: { _ in }, onFailure: { _ in }, logger: logger)
        subject.start(writer: writer)
        let first = subject.finish(clearingMarkerAt: root.appendingPathComponent("marker"))
        let duplicate = subject.finish(clearingMarkerAt: root.appendingPathComponent("marker"))
        XCTAssertEqual(first, .zeroSamples)
        XCTAssertEqual(first, duplicate)
        XCTAssertEqual(sink.records.count, 1)
        XCTAssertEqual(sink.records.first?.level, .error)
        XCTAssertEqual(sink.flushCount, 1)
        XCTAssertTrue(sink.records.first?.message.contains("outcome=zero_samples") == true)
        XCTAssertFalse(sink.records.contains { $0.message.contains("private-title") })
    }

    private final class FailureMessages: @unchecked Sendable {
        private let lock = NSLock()
        private var entries: [String] = []
        func append(_ message: String) { lock.withLock { entries.append(message) } }
        var values: [String] { lock.withLock { entries } }
    }

    func testReportedConversionFailureIsNotBlamedOnCloseOrReportedAgain() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sink = FinishLogSink()
        let messages = FailureMessages()
        let reported = expectation(description: "serial drain reports failed audio append")
        reported.assertForOverFulfill = true
        let writer = ScarecrowWAVWriter(url: root.appendingPathComponent("audio.wav"))
        try writer.open()
        try writer.closeDurably() // The actual append path must now fail.
        let handoff = ScarecrowPCMBufferHandoff()
        let subject = ScarecrowAudioWorker(handoff: handoff, counters: ScarecrowTapCounters(),
            onPeak: { _ in }, onFailure: { message in
                messages.append(message)
                reported.fulfill()
            }, logger: ScarecrowLog(sinks: [sink]))
        subject.start(writer: writer)
        try enqueueAudio(handoff)
        await fulfillment(of: [reported], timeout: 5)
        let outcome = subject.finish(clearingMarkerAt: root.appendingPathComponent("marker"))
        guard case .failed(let reason) = outcome else { return XCTFail("Lost conversion failure") }
        XCTAssertTrue(reason.hasPrefix("Audio conversion failed:"))
        XCTAssertEqual(messages.values.count, 1)
        XCTAssertFalse(messages.values.contains { $0.contains("durably closed") })
        XCTAssertTrue(sink.records.last?.message.contains("outcome=conversion_failed") == true)
        XCTAssertEqual(sink.flushCount, 1)
        XCTAssertEqual(subject.finish(clearingMarkerAt: root.appendingPathComponent("marker")), outcome)
        XCTAssertEqual(messages.values.count, 1)
    }

    func testWriterSyncFailureLogsContentFreeCloseFailureAndFlushes() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sink = FinishLogSink()
        let writer = ScarecrowWAVWriter(url: root.appendingPathComponent("audio.wav"),
            synchronizeFile: { _ in throw CocoaError(.fileWriteUnknown) })
        try writer.open()
        let subject = ScarecrowAudioWorker(handoff: .init(), counters: ScarecrowTapCounters(),
            onPeak: { _ in }, onFailure: { _ in }, logger: ScarecrowLog(sinks: [sink]))
        subject.start(writer: writer)
        guard case .failed = subject.finish(clearingMarkerAt: root.appendingPathComponent("marker")) else {
            return XCTFail("Writer sync failure was not returned")
        }
        XCTAssertEqual(sink.records.first?.level, .error)
        XCTAssertTrue(sink.records.first?.message.contains("outcome=close_failed") == true)
        XCTAssertEqual(sink.flushCount, 1)
    }

    func testNewWorkerStartResetsCloseCacheWhileDuplicateFinishStaysIdempotent() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sink = FinishLogSink()
        let handoff = ScarecrowPCMBufferHandoff()
        let subject = ScarecrowAudioWorker(handoff: handoff, counters: ScarecrowTapCounters(),
            onPeak: { _ in }, onFailure: { _ in }, logger: ScarecrowLog(sinks: [sink]))
        let firstWriter = ScarecrowWAVWriter(url: root.appendingPathComponent("first.wav"))
        try firstWriter.open()
        subject.start(writer: firstWriter)
        XCTAssertEqual(subject.finish(clearingMarkerAt: root.appendingPathComponent("first.marker")), .zeroSamples)
        let nextWriter = ScarecrowWAVWriter(url: root.appendingPathComponent("second.wav"))
        try nextWriter.open()
        subject.start(writer: nextWriter)
        try enqueueAudio(handoff)
        XCTAssertEqual(subject.finish(clearingMarkerAt: root.appendingPathComponent("second.marker")), .durablyClosed)
        XCTAssertEqual(subject.finish(clearingMarkerAt: root.appendingPathComponent("second.marker")), .durablyClosed)
        XCTAssertEqual(sink.records.count, 2)
        XCTAssertEqual(sink.flushCount, 2)
        XCTAssertTrue(sink.records.last?.message.contains("outcome=durably_closed") == true)
    }

    func testSuccessfulCloseKeepsRecoveryEvidenceUntilEnrollment() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let url = root.appendingPathComponent("audio.wav")
        let marker = url.appendingPathExtension("incomplete")
        try Data("open".utf8).write(to: marker)
        let writer = ScarecrowWAVWriter(url: url)
        try writer.open()
        let handoff = ScarecrowPCMBufferHandoff()
        let subject = worker(handoff)
        subject.start(writer: writer)
        try enqueueAudio(handoff)
        XCTAssertEqual(subject.finish(clearingMarkerAt: marker), .durablyClosed)
        XCTAssertEqual(subject.finish(clearingMarkerAt: marker), .durablyClosed)
        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path))
        XCTAssertGreaterThan(try Data(contentsOf: url).count, 44)
    }
}
