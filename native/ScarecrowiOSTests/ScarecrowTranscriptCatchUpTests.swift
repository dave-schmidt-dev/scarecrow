import AVFoundation
import Foundation
@testable import ScarecrowiOS
import XCTest

@MainActor
final class ScarecrowTranscriptCatchUpTests: XCTestCase {
    private enum StubError: Error { case analysisFailed }

    @MainActor
    private final class AnalysisGate {
        private let onWait: () -> Void
        private var continuation: CheckedContinuation<Void, Never>?

        init(onWait: @escaping () -> Void) {
            self.onWait = onWait
        }

        func pause() async {
            await withCheckedContinuation { continuation in
                self.continuation = continuation
                onWait()
            }
        }

        func release() {
            continuation?.resume()
            continuation = nil
        }
    }

    private final class StubAnalyzer: ScarecrowClosedAudioAnalyzing {
        let transcripts: [ScarecrowSpeechTranscript]
        let generatedTranscriptCount: Int
        let lastSampleTimeSeconds: Double
        let failure: Error?
        let beforeReturn: (@MainActor () async -> Void)?
        private(set) var sourceFrameCount: Int64?

        init(
            transcripts: [ScarecrowSpeechTranscript] = [],
            lastSampleTimeSeconds: Double,
            failure: Error? = nil,
            beforeReturn: (@MainActor () async -> Void)? = nil
        ) {
            self.transcripts = transcripts
            generatedTranscriptCount = 0
            self.lastSampleTimeSeconds = lastSampleTimeSeconds
            self.failure = failure
            self.beforeReturn = beforeReturn
        }

        init(generatedTranscriptCount: Int, lastSampleTimeSeconds: Double) {
            transcripts = []
            self.generatedTranscriptCount = generatedTranscriptCount
            self.lastSampleTimeSeconds = lastSampleTimeSeconds
            failure = nil
            beforeReturn = nil
        }

        func analyze(
            _ file: AVAudioFile,
            onFinalTranscript: @escaping @MainActor (ScarecrowSpeechTranscript) throws -> Void
        ) async throws -> Double {
            sourceFrameCount = file.length
            for transcript in transcripts {
                try onFinalTranscript(transcript)
            }
            for index in 0..<generatedTranscriptCount {
                let startFrame = index * 64
                try onFinalTranscript(.init(
                    text: "utterance \(index)",
                    startSeconds: Double(startFrame) / 16_000,
                    endSeconds: Double(startFrame + 32) / 16_000,
                    isFinal: true
                ))
            }
            await beforeReturn?()
            if let failure { throw failure }
            return lastSampleTimeSeconds
        }
    }

    func testUsesWholeClosedWAVAndRoundTripsSampleFrameTiming() async throws {
        let url = try makeWAV(sampleFrames: 32_768)
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let crossing = ScarecrowSpeechTranscript(
            text: "Phrase across the boundary",
            startSeconds: 0.48,
            endSeconds: 0.63,
            isFinal: true
        )
        let analyzer = StubAnalyzer(
            transcripts: [crossing],
            lastSampleTimeSeconds: Double(32_768 - 1) / 16_000
        )

        let result = try await ScarecrowTranscriptCatchUp(analyzer: analyzer)
            .transcribeClosedCapture(audioURL: url, expectedSampleFrameCount: 32_768)

        XCTAssertEqual(analyzer.sourceFrameCount, 32_768)
        XCTAssertEqual(result.capturedSampleFrameCount, 32_768)
        let streamed = try readTranscripts(from: result.generation)
        XCTAssertEqual(streamed.count, 1)
        XCTAssertEqual(streamed[0].text, crossing.text)
        XCTAssertEqual(
            ScarecrowTranscriptCatchUp.sampleFrameRange(for: streamed[0]),
            ScarecrowTranscriptCatchUp.sampleFrameRange(for: crossing)
        )
        XCTAssertEqual(ScarecrowTranscriptCatchUp.sampleFrameRange(for: crossing), 7_680..<10_080)
    }

    func testRejectsAnalysisThatDidNotReachTheFinalWAVSample() async throws {
        let url = try makeWAV(sampleFrames: 16_000)
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let analyzer = StubAnalyzer(transcripts: [], lastSampleTimeSeconds: 0.5)

        do {
            _ = try await ScarecrowTranscriptCatchUp(analyzer: analyzer).transcribeClosedCapture(audioURL: url)
            XCTFail("Partial speech coverage must stay retryable")
        } catch let error as ScarecrowTranscriptCatchUpError {
            XCTAssertEqual(error, .analysisDidNotCoverAudio)
        }
    }

    func testRejectsChangedAudioLengthAndPropagatesAnalysisFailure() async throws {
        let url = try makeWAV(sampleFrames: 16_000)
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let analyzer = StubAnalyzer(transcripts: [], lastSampleTimeSeconds: 0.9999375)

        do {
            _ = try await ScarecrowTranscriptCatchUp(analyzer: analyzer)
                .transcribeClosedCapture(audioURL: url, expectedSampleFrameCount: 15_999)
            XCTFail("A changed WAV must not be treated as the closed capture")
        } catch let error as ScarecrowTranscriptCatchUpError {
            XCTAssertEqual(error, .audioFrameCountMismatch(expected: 15_999, actual: 16_000))
        }

        let failing = StubAnalyzer(
            transcripts: [ScarecrowSpeechTranscript(
                text: "staged before failure", startSeconds: 0.1, endSeconds: 0.2, isFinal: true
            )],
            lastSampleTimeSeconds: 0.9999375,
            failure: StubError.analysisFailed
        )
        do {
            _ = try await ScarecrowTranscriptCatchUp(analyzer: failing).transcribeClosedCapture(audioURL: url)
            XCTFail("An analyzer error must not publish a completed result")
        } catch StubError.analysisFailed {
            // Expected. The caller keeps the finalized WAV available for retry.
        }
        XCTAssertTrue(catchUpStageURLs(for: url).isEmpty)
    }

    func testCancellationDiscardsPartialStageAndPreservesTheClosedWAV() async throws {
        let url = try makeWAV(sampleFrames: 16_000)
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let originalAudio = try Data(contentsOf: url)
        let analyzer = StubAnalyzer(
            transcripts: [ScarecrowSpeechTranscript(
                text: "partial output", startSeconds: 0.1, endSeconds: 0.2, isFinal: true
            )],
            lastSampleTimeSeconds: 0.9999375,
            failure: CancellationError()
        )

        do {
            _ = try await ScarecrowTranscriptCatchUp(analyzer: analyzer).transcribeClosedCapture(audioURL: url)
            XCTFail("Cancelled analysis must not publish a generation")
        } catch is CancellationError {
            // The source WAV remains available for a later retry.
        }

        XCTAssertTrue(catchUpStageURLs(for: url).isEmpty)
        XCTAssertEqual(try Data(contentsOf: url), originalAudio)
    }

    func testCancelledCallerCannotPublishACompletedGeneration() async throws {
        let url = try makeWAV(sampleFrames: 16_000)
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let originalAudio = try Data(contentsOf: url)
        let analyzerReachedGate = expectation(description: "analysis reached the final callback")
        let gate = AnalysisGate { analyzerReachedGate.fulfill() }
        let analyzer = StubAnalyzer(
            transcripts: [ScarecrowSpeechTranscript(
                text: "staged output", startSeconds: 0.1, endSeconds: 0.2, isFinal: true
            )],
            lastSampleTimeSeconds: 0.9999375,
            beforeReturn: { await gate.pause() }
        )
        let task = Task { @MainActor in
            try await ScarecrowTranscriptCatchUp(analyzer: analyzer).transcribeClosedCapture(audioURL: url)
        }
        await fulfillment(of: [analyzerReachedGate], timeout: 2)
        task.cancel()
        gate.release()

        do {
            _ = try await task.value
            XCTFail("A cancelled caller must keep the transcript stage pending")
        } catch is CancellationError {
            // Expected. The original audio stays available for retry.
        }
        XCTAssertTrue(catchUpStageURLs(for: url).isEmpty)
        XCTAssertEqual(try Data(contentsOf: url), originalAudio)
    }

    func testDeduplicatesShiftedOverlappingSpeechButKeepsSeparateRepeatedUtterance() async throws {
        let url = try makeWAV(sampleFrames: 96_000)
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let transcripts = [
            ScarecrowSpeechTranscript(text: "hello, world.", startSeconds: 1, endSeconds: 2, isFinal: true),
            ScarecrowSpeechTranscript(text: "Hello world", startSeconds: 0.99, endSeconds: 2.1, isFinal: true),
            ScarecrowSpeechTranscript(text: "hello world", startSeconds: 3, endSeconds: 4, isFinal: true),
            ScarecrowSpeechTranscript(text: "interim", startSeconds: 4, endSeconds: 5, isFinal: false)
        ]
        let analyzer = StubAnalyzer(transcripts: transcripts, lastSampleTimeSeconds: 5.9999375)

        let result = try await ScarecrowTranscriptCatchUp(analyzer: analyzer).transcribeClosedCapture(audioURL: url)

        let deduplicated = try readTranscripts(from: result.generation)
        XCTAssertEqual(deduplicated.count, 2)
        XCTAssertEqual(deduplicated[0].startSeconds, 0.99, accuracy: 1 / 16_000)
        XCTAssertEqual(deduplicated[0].endSeconds, 2.1, accuracy: 1 / 16_000)
        XCTAssertEqual(deduplicated[1].startSeconds, 3)
        XCTAssertEqual(deduplicated[1].endSeconds, 4)
    }

    func testFullyAnalyzedSilenceIsDistinctFromPartialCoverage() async throws {
        let url = try makeWAV(sampleFrames: 16_000)
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let analyzer = StubAnalyzer(transcripts: [], lastSampleTimeSeconds: 15_999 / 16_000.0)

        let result = try await ScarecrowTranscriptCatchUp(analyzer: analyzer).transcribeClosedCapture(audioURL: url)

        XCTAssertEqual(result.generation.transcriptCount, 0)
        XCTAssertEqual(try readTranscripts(from: result.generation), [])
        XCTAssertEqual(result.capturedSampleFrameCount, 16_000)
    }

    func testManyUtterancesStreamThroughBoundedReplayBuffer() async throws {
        let transcriptCount = 2_000
        let url = try makeWAV(sampleFrames: transcriptCount * 64)
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let originalAudio = try Data(contentsOf: url)
        let analyzer = StubAnalyzer(
            generatedTranscriptCount: transcriptCount,
            lastSampleTimeSeconds: Double(transcriptCount * 64 - 1) / 16_000
        )

        let result = try await ScarecrowTranscriptCatchUp(analyzer: analyzer)
            .transcribeClosedCapture(audioURL: url)
        var visited = 0
        try result.generation.forEachTranscript { transcript in
            XCTAssertTrue(transcript.isFinal)
            XCTAssertEqual(transcript.text, "utterance \(visited)")
            visited += 1
        }

        XCTAssertEqual(visited, transcriptCount)
        XCTAssertEqual(result.generation.transcriptCount, transcriptCount)
        XCTAssertLessThanOrEqual(result.generation.maximumBufferedTranscriptCount, 64)
        XCTAssertEqual(result.generation.maximumBufferedTranscriptCount, 1)
        XCTAssertEqual(result.generation.sha256.count, 64)
        XCTAssertEqual(try Data(contentsOf: url), originalAudio)
    }

    func testCorruptReplayGenerationFailsBeforeYieldingAnyTranscript() async throws {
        let url = try makeWAV(sampleFrames: 16_000)
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let analyzer = StubAnalyzer(
            transcripts: [ScarecrowSpeechTranscript(
                text: "verified only after staging", startSeconds: 0.1, endSeconds: 0.2, isFinal: true
            )],
            lastSampleTimeSeconds: 0.9999375
        )
        let result = try await ScarecrowTranscriptCatchUp(analyzer: analyzer).transcribeClosedCapture(audioURL: url)
        defer { try? result.generation.discard() }
        var contents = try Data(contentsOf: result.generation.transcriptURL)
        contents.append(0x20)
        try contents.write(to: result.generation.transcriptURL)
        var visitedCount = 0

        do {
            try result.generation.forEachTranscript { _ in visitedCount += 1 }
            XCTFail("A changed stage must fail its integrity check")
        } catch let error as ScarecrowTranscriptCatchUpError {
            XCTAssertEqual(error, .transcriptGenerationMismatch)
        }
        XCTAssertEqual(visitedCount, 0)
    }

    func testSampleFrameConversionRejectsNonfiniteAndOverflowingTimes() {
        XCTAssertFalse(ScarecrowTranscriptCatchUp.canRepresentTranscriptIdentityRange(
            startSeconds: .nan, endSeconds: 1))
        XCTAssertFalse(ScarecrowTranscriptCatchUp.canRepresentTranscriptIdentityRange(
            startSeconds: 0, endSeconds: .infinity))
        XCTAssertFalse(ScarecrowTranscriptCatchUp.canRepresentTranscriptIdentityRange(
            startSeconds: 0, endSeconds: Double.greatestFiniteMagnitude))
        XCTAssertNil(ScarecrowTranscriptCatchUp.sampleFrameRange(for: .init(
            text: "overflow", startSeconds: 0, endSeconds: 1e15, isFinal: true)))
        XCTAssertNil(ScarecrowTranscriptCatchUp.sampleFrameRange(for: .init(
            text: "negative", startSeconds: -1, endSeconds: 0.5, isFinal: true)))
        XCTAssertNil(ScarecrowTranscriptCatchUp.sampleFrameRange(for: .init(
            text: "volatile", startSeconds: 0, endSeconds: 0.5, isFinal: false)))
    }

    func testInvalidAnalyzerRangesDoNotProduceACompletedResult() async throws {
        let url = try makeWAV(sampleFrames: 16_000)
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let malformed = ScarecrowSpeechTranscript(
            text: "overflow",
            startSeconds: 0,
            endSeconds: 1e15,
            isFinal: true
        )
        let analyzer = StubAnalyzer(
            transcripts: [malformed],
            lastSampleTimeSeconds: 15_999 / 16_000.0
        )

        do {
            _ = try await ScarecrowTranscriptCatchUp(analyzer: analyzer).transcribeClosedCapture(audioURL: url)
            XCTFail("Malformed transcript timing must stay retryable")
        } catch let error as ScarecrowTranscriptCatchUpError {
            XCTAssertEqual(error, .invalidTranscriptRange)
        }
    }

    func testRejectsMissingEmptyAndInvalidAudioInputs() async throws {
        let missing = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".wav")
        do {
            _ = try await ScarecrowTranscriptCatchUp(analyzer: StubAnalyzer(transcripts: [], lastSampleTimeSeconds: 0))
                .transcribeClosedCapture(audioURL: missing)
            XCTFail("Missing audio must remain retryable")
        } catch let error as ScarecrowTranscriptCatchUpError {
            XCTAssertEqual(error, .audioUnavailable)
        }

        let invalidRoot = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: invalidRoot, withIntermediateDirectories: true)
        let invalidURL = invalidRoot.appendingPathComponent("bad.wav")
        try Data(repeating: 0, count: 48).write(to: invalidURL)
        defer { try? FileManager.default.removeItem(at: invalidRoot) }
        do {
            _ = try await ScarecrowTranscriptCatchUp(analyzer: StubAnalyzer(transcripts: [], lastSampleTimeSeconds: 0))
                .transcribeClosedCapture(audioURL: invalidURL)
            XCTFail("Malformed WAV must not be marked finalized")
        } catch let error as ScarecrowTranscriptCatchUpError {
            XCTAssertEqual(error, .invalidAudioFormat)
        }
    }

    private func makeWAV(sampleFrames: Int) throws -> URL {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let url = directory.appendingPathComponent("scarecrow-00000000-0000-4000-8000-000000000001.wav")
        let writer = ScarecrowWAVWriter(url: url)
        try writer.open()
        var remaining = sampleFrames
        let silence = [Int16](repeating: 0, count: 2_048)
        while remaining > 0 {
            let count = min(remaining, silence.count)
            try silence.withUnsafeBufferPointer { buffer in
                try writer.append(UnsafeBufferPointer(start: buffer.baseAddress, count: count))
            }
            remaining -= count
        }
        try writer.closeDurably()
        return url
    }

    private func readTranscripts(
        from generation: ScarecrowTranscriptReplayGeneration
    ) throws -> [ScarecrowSpeechTranscript] {
        var transcripts: [ScarecrowSpeechTranscript] = []
        try generation.forEachTranscript { transcripts.append($0) }
        return transcripts
    }

    private func catchUpStageURLs(for audioURL: URL) -> [URL] {
        let prefix = ".\(audioURL.lastPathComponent).catch-up."
        return (try? FileManager.default.contentsOfDirectory(
            at: audioURL.deletingLastPathComponent(), includingPropertiesForKeys: nil
        ))?.filter { $0.lastPathComponent.hasPrefix(prefix) } ?? []
    }
}
