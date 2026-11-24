@preconcurrency import AVFoundation
import CoreMedia
import CryptoKit
import Foundation
import Speech

public struct ScarecrowTranscriptCatchUpResult: Equatable, Sendable {
    public let generation: ScarecrowTranscriptReplayGeneration
    public var capturedSampleFrameCount: Int64 { generation.capturedSampleFrameCount }
}

public enum ScarecrowTranscriptCatchUpError: Error, Equatable {
    case audioUnavailable
    case invalidAudioFormat
    case emptyAudio
    case audioFrameCountMismatch(expected: Int64, actual: Int64)
    case analysisDidNotCoverAudio
    case invalidTranscriptRange
    case speechAssetsUnavailable
    case nonMonotonicTranscriptResults
    case transcriptOverlapBufferExceeded
    case transcriptRecordTooLarge
    case transcriptGenerationMismatch
}

struct ScarecrowTranscriptSpoolRecord: Codable, Equatable, Sendable {
    let text: String
    let startSampleFrame: Int64
    let endSampleFrame: Int64
}

@MainActor
protocol ScarecrowClosedAudioAnalyzing {
    func analyze(
        _ file: AVAudioFile,
        onFinalTranscript: @escaping @MainActor (ScarecrowSpeechTranscript) throws -> Void
    ) async throws -> Double
}

/// Completed JSONL transcript output staged beside its source WAV.
public struct ScarecrowTranscriptReplayGeneration: Equatable, Sendable {
    public let audioURL: URL
    public let transcriptURL: URL
    public let capturedSampleFrameCount: Int64
    public let transcriptCount: Int
    public let maximumBufferedTranscriptCount: Int
    public let sha256: String

    init(
        audioURL: URL,
        transcriptURL: URL,
        capturedSampleFrameCount: Int64,
        transcriptCount: Int,
        maximumBufferedTranscriptCount: Int,
        sha256: String
    ) {
        self.audioURL = audioURL
        self.transcriptURL = transcriptURL
        self.capturedSampleFrameCount = capturedSampleFrameCount
        self.transcriptCount = transcriptCount
        self.maximumBufferedTranscriptCount = maximumBufferedTranscriptCount
        self.sha256 = sha256
    }

    /// Reads transcript records one at a time for the final journal commit.
    @MainActor
    public func forEachTranscript(_ visit: (ScarecrowSpeechTranscript) throws -> Void) throws {
        let handle = try FileHandle(forReadingFrom: transcriptURL)
        defer { try? handle.close() }

        // Validate the entire staged generation before allowing the caller to act on it.
        var pending = Data()
        let lineEnding = Data([10])
        var hasher = SHA256()
        var validatedCount = 0
        while let chunk = try handle.read(upToCount: 32_768), !chunk.isEmpty {
            hasher.update(data: chunk)
            pending.append(chunk)
            while let newline = pending.range(of: lineEnding) {
                let line = pending.subdata(in: pending.startIndex..<newline.lowerBound)
                _ = try decode(line, sampleRate: 16_000)
                validatedCount += 1
                pending.removeSubrange(pending.startIndex..<newline.upperBound)
            }
            guard pending.count <= 32_768 else {
                throw ScarecrowTranscriptCatchUpError.transcriptRecordTooLarge
            }
        }
        guard pending.isEmpty else { throw ScarecrowTranscriptCatchUpError.transcriptGenerationMismatch }
        let digest = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        guard digest == sha256, validatedCount == transcriptCount else {
            throw ScarecrowTranscriptCatchUpError.transcriptGenerationMismatch
        }

        try handle.seek(toOffset: 0)
        pending.removeAll(keepingCapacity: false)
        var emittedCount = 0
        while let chunk = try handle.read(upToCount: 32_768), !chunk.isEmpty {
            pending.append(chunk)
            while let newline = pending.range(of: lineEnding) {
                let line = pending.subdata(in: pending.startIndex..<newline.lowerBound)
                try visit(decode(line, sampleRate: 16_000))
                emittedCount += 1
                pending.removeSubrange(pending.startIndex..<newline.upperBound)
            }
            guard pending.count <= 32_768 else {
                throw ScarecrowTranscriptCatchUpError.transcriptRecordTooLarge
            }
        }
        guard pending.isEmpty, emittedCount == transcriptCount else {
            throw ScarecrowTranscriptCatchUpError.transcriptGenerationMismatch
        }
    }

    /// Removes only the uniquely named stage file owned by this result.
    public func discard() throws {
        let audioDirectory = audioURL.deletingLastPathComponent().standardizedFileURL
        let transcriptDirectory = transcriptURL.deletingLastPathComponent().standardizedFileURL
        let prefix = ".\(audioURL.lastPathComponent).catch-up."
        guard audioDirectory == transcriptDirectory,
              transcriptURL.lastPathComponent.hasPrefix(prefix),
              transcriptURL.lastPathComponent.hasSuffix(".jsonl") else {
            throw ScarecrowRecordingLibraryError.storage("invalid transcript replay generation path")
        }
        try ScarecrowRecordingDurability().remove(transcriptURL)
    }

    private func decode(_ data: Data, sampleRate: Double) throws -> ScarecrowSpeechTranscript {
        let record = try JSONDecoder().decode(ScarecrowTranscriptSpoolRecord.self, from: data)
        guard !record.text.isEmpty,
              record.text.utf8.count <= 16_384,
              record.startSampleFrame >= 0,
              record.endSampleFrame > record.startSampleFrame,
              record.endSampleFrame <= capturedSampleFrameCount else {
            throw ScarecrowTranscriptCatchUpError.invalidTranscriptRange
        }
        return .init(
            text: record.text,
            startSeconds: Double(record.startSampleFrame) / sampleRate,
            endSeconds: Double(record.endSampleFrame) / sampleRate,
            isFinal: true
        )
    }
}

@MainActor
private final class ScarecrowTranscriptReplayWriter {
    private static let maximumPendingRecords = 64
    private static let maximumTextBytes = 16_384
    private let sampleFrameCount: Int64
    private let handle: FileHandle
    private let durability = ScarecrowRecordingDurability()
    private var pending: [ScarecrowTranscriptSpoolRecord] = []
    private var lastWrittenEndFrame: Int64?
    private var writtenCount = 0
    private var maximumBufferedCount = 0
    private var hasher = SHA256()
    private var finishedDigest: String?
    private var isFinished = false
    let transcriptURL: URL

    init(audioURL: URL, sampleFrameCount: Int64) throws {
        self.sampleFrameCount = sampleFrameCount
        let directory = audioURL.deletingLastPathComponent()
        transcriptURL = directory.appendingPathComponent(
            ".\(audioURL.lastPathComponent).catch-up.\(UUID().uuidString).jsonl"
        )
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        guard FileManager.default.createFile(
            atPath: transcriptURL.path,
            contents: nil,
            attributes: [.posixPermissions: 0o600]
        ) else {
            throw ScarecrowRecordingLibraryError.storage("could not create transcript stage")
        }
        do {
            handle = try FileHandle(forWritingTo: transcriptURL)
        } catch {
            try? FileManager.default.removeItem(at: transcriptURL)
            throw error
        }
    }

    func append(_ transcript: ScarecrowSpeechTranscript) throws {
        guard transcript.isFinal else { return }
        guard let range = ScarecrowTranscriptCatchUp.sampleFrameRange(for: transcript),
              range.lowerBound < sampleFrameCount,
              range.upperBound <= sampleFrameCount ||
                (sampleFrameCount < Int64.max && range.upperBound == sampleFrameCount + 1) else {
            throw ScarecrowTranscriptCatchUpError.invalidTranscriptRange
        }
        let text = transcript.text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { throw ScarecrowTranscriptCatchUpError.invalidTranscriptRange }
        guard text.utf8.count <= Self.maximumTextBytes else {
            throw ScarecrowTranscriptCatchUpError.transcriptRecordTooLarge
        }

        let record = ScarecrowTranscriptSpoolRecord(
            text: text,
            startSampleFrame: range.lowerBound,
            endSampleFrame: min(range.upperBound, sampleFrameCount)
        )
        if let lastWrittenEndFrame, record.startSampleFrame < lastWrittenEndFrame {
            throw ScarecrowTranscriptCatchUpError.nonMonotonicTranscriptResults
        }
        try flushSafePendingRecords(before: record.startSampleFrame)

        var merged = record
        var didMerge = true
        while didMerge {
            didMerge = false
            for index in pending.indices {
                guard Self.sameOverlappingUtterance(pending[index], merged) else { continue }
                let previous = pending.remove(at: index)
                merged = .init(
                    text: previous.text,
                    startSampleFrame: min(previous.startSampleFrame, merged.startSampleFrame),
                    endSampleFrame: max(previous.endSampleFrame, merged.endSampleFrame)
                )
                didMerge = true
                break
            }
        }

        pending.append(merged)
        pending.sort {
            if $0.startSampleFrame != $1.startSampleFrame {
                return $0.startSampleFrame < $1.startSampleFrame
            }
            if $0.endSampleFrame != $1.endSampleFrame {
                return $0.endSampleFrame < $1.endSampleFrame
            }
            return $0.text < $1.text
        }
        maximumBufferedCount = max(maximumBufferedCount, pending.count)
        guard pending.count <= Self.maximumPendingRecords else {
            throw ScarecrowTranscriptCatchUpError.transcriptOverlapBufferExceeded
        }
    }

    func finish() throws -> (transcriptCount: Int, maximumBufferedTranscriptCount: Int, sha256: String) {
        guard !isFinished else {
            return (writtenCount, maximumBufferedCount, finishedDigest ?? "")
        }
        for record in pending.sorted(by: Self.recordOrder) {
            try write(record)
        }
        pending.removeAll(keepingCapacity: false)
        try handle.synchronize()
        try handle.close()
        isFinished = true
        let digest = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        finishedDigest = digest
        return (writtenCount, maximumBufferedCount, digest)
    }

    func discard() {
        if !isFinished {
            try? handle.close()
            isFinished = true
        }
        try? durability.remove(transcriptURL)
    }

    private func write(_ record: ScarecrowTranscriptSpoolRecord) throws {
        var line = try JSONEncoder().encode(record)
        line.append(10)
        guard line.count <= 32_768 else {
            throw ScarecrowTranscriptCatchUpError.transcriptRecordTooLarge
        }
        try handle.write(contentsOf: line)
        hasher.update(data: line)
        lastWrittenEndFrame = max(lastWrittenEndFrame ?? 0, record.endSampleFrame)
        writtenCount += 1
    }

    private func flushSafePendingRecords(before sampleFrame: Int64) throws {
        while let first = pending.first, first.endSampleFrame <= sampleFrame {
            try write(pending.removeFirst())
        }
    }

    private static func recordOrder(
        _ lhs: ScarecrowTranscriptSpoolRecord,
        _ rhs: ScarecrowTranscriptSpoolRecord
    ) -> Bool {
        if lhs.startSampleFrame != rhs.startSampleFrame {
            return lhs.startSampleFrame < rhs.startSampleFrame
        }
        if lhs.endSampleFrame != rhs.endSampleFrame {
            return lhs.endSampleFrame < rhs.endSampleFrame
        }
        return lhs.text < rhs.text
    }

    private static func sameOverlappingUtterance(
        _ lhs: ScarecrowTranscriptSpoolRecord,
        _ rhs: ScarecrowTranscriptSpoolRecord
    ) -> Bool {
        guard normalizedText(lhs.text) == normalizedText(rhs.text) else { return false }
        let overlap = max(0, min(lhs.endSampleFrame, rhs.endSampleFrame)
            - max(lhs.startSampleFrame, rhs.startSampleFrame))
        let shorter = min(lhs.endSampleFrame - lhs.startSampleFrame,
                          rhs.endSampleFrame - rhs.startSampleFrame)
        return shorter > 0 && Double(overlap) / Double(shorter) >= 0.5
    }

    private static func normalizedText(_ text: String) -> String {
        text.lowercased()
            .split(whereSeparator: \.isWhitespace)
            .map { $0.trimmingCharacters(in: .punctuationCharacters) }
            .filter { !$0.isEmpty }
            .joined(separator: " ")
    }
}

/// Reads a complete, closed WAV through Apple's bounded file-analysis path.
@MainActor
public final class ScarecrowTranscriptCatchUp {
    private let analyzer: any ScarecrowClosedAudioAnalyzing

    public init() {
        analyzer = ScarecrowProductionClosedAudioAnalyzer()
    }

    init(analyzer: any ScarecrowClosedAudioAnalyzing) {
        self.analyzer = analyzer
    }

    /// Returns only after speech results cover every sample in the saved WAV.
    public func transcribeClosedCapture(
        audioURL: URL,
        expectedSampleFrameCount: Int64? = nil
    ) async throws -> ScarecrowTranscriptCatchUpResult {
        guard FileManager.default.fileExists(atPath: audioURL.path) else {
            throw ScarecrowTranscriptCatchUpError.audioUnavailable
        }

        let file: AVAudioFile
        do {
            file = try AVAudioFile(forReading: audioURL)
        } catch {
            throw ScarecrowTranscriptCatchUpError.invalidAudioFormat
        }

        let fileFormat = file.fileFormat
        guard fileFormat.sampleRate == 16_000,
              fileFormat.channelCount == 1,
              fileFormat.commonFormat == .pcmFormatInt16 else {
            throw ScarecrowTranscriptCatchUpError.invalidAudioFormat
        }

        let actualSampleFrameCount = file.length
        guard actualSampleFrameCount > 0 else {
            throw ScarecrowTranscriptCatchUpError.emptyAudio
        }
        if let expectedSampleFrameCount, expectedSampleFrameCount != actualSampleFrameCount {
            throw ScarecrowTranscriptCatchUpError.audioFrameCountMismatch(
                expected: expectedSampleFrameCount,
                actual: actualSampleFrameCount
            )
        }

        let writer = try ScarecrowTranscriptReplayWriter(audioURL: audioURL, sampleFrameCount: actualSampleFrameCount)
        do {
            let lastSampleTimeSeconds = try await analyzer.analyze(file) { transcript in
                try writer.append(transcript)
            }
            try Task.checkCancellation()
            let duration = Double(actualSampleFrameCount) / fileFormat.sampleRate
            guard lastSampleTimeSeconds.isFinite,
                  lastSampleTimeSeconds >= 0,
                  lastSampleTimeSeconds <= duration,
                  lastSampleTimeSeconds + 1 / fileFormat.sampleRate >= duration else {
                throw ScarecrowTranscriptCatchUpError.analysisDidNotCoverAudio
            }
            let counts = try writer.finish()
            try Task.checkCancellation()
            let generation = ScarecrowTranscriptReplayGeneration(
                audioURL: audioURL,
                transcriptURL: writer.transcriptURL,
                capturedSampleFrameCount: actualSampleFrameCount,
                transcriptCount: counts.transcriptCount,
                maximumBufferedTranscriptCount: counts.maximumBufferedTranscriptCount,
                sha256: counts.sha256
            )
            return .init(generation: generation)
        } catch {
            writer.discard()
            throw error
        }
    }

    /// Converts transcript timing to the mono WAV's integer sample-frame timeline.
    public static func sampleFrameRange(
        for transcript: ScarecrowSpeechTranscript,
        sampleRate: Double = 16_000
    ) -> Range<Int64>? {
        guard transcript.isFinal,
              transcript.startSeconds.isFinite,
              transcript.endSeconds.isFinite,
              transcript.startSeconds >= 0,
              transcript.endSeconds > transcript.startSeconds,
              sampleRate.isFinite,
              sampleRate > 0 else { return nil }
        let startPosition = (transcript.startSeconds * sampleRate).rounded()
        let endPosition = (transcript.endSeconds * sampleRate).rounded()
        guard startPosition.isFinite,
              endPosition.isFinite,
              startPosition < Double(Int64.max),
              endPosition < Double(Int64.max) else { return nil }
        let start = Int64(startPosition)
        let end = Int64(endPosition)
        guard end > start else { return nil }
        return start..<end
    }

    static func canRepresentTranscriptIdentityRange(startSeconds: Double, endSeconds: Double) -> Bool {
        guard startSeconds.isFinite, endSeconds.isFinite,
              startSeconds >= 0, endSeconds > startSeconds else { return false }
        let startMilliseconds = (startSeconds * 1_000).rounded()
        let endMilliseconds = (endSeconds * 1_000).rounded()
        return startMilliseconds.isFinite && endMilliseconds.isFinite &&
            startMilliseconds < Double(Int64.max) && endMilliseconds < Double(Int64.max)
    }

}

@MainActor
private final class ScarecrowProductionClosedAudioAnalyzer: ScarecrowClosedAudioAnalyzing {
    func analyze(
        _ file: AVAudioFile,
        onFinalTranscript: @escaping @MainActor (ScarecrowSpeechTranscript) throws -> Void
    ) async throws -> Double {
        let transcriber = SpeechTranscriber(locale: .current, preset: .timeIndexedProgressiveTranscription)
        let modules: [any SpeechModule] = [transcriber]
        switch await AssetInventory.status(forModules: modules) {
        case .installed:
            break
        case .supported, .downloading:
            guard let request = try await AssetInventory.assetInstallationRequest(supporting: modules) else {
                throw ScarecrowTranscriptCatchUpError.speechAssetsUnavailable
            }
            try await request.downloadAndInstall()
            guard await AssetInventory.status(forModules: modules) == .installed else {
                throw ScarecrowTranscriptCatchUpError.speechAssetsUnavailable
            }
        case .unsupported:
            throw ScarecrowTranscriptCatchUpError.speechAssetsUnavailable
        @unknown default:
            throw ScarecrowTranscriptCatchUpError.speechAssetsUnavailable
        }

        let analyzer = SpeechAnalyzer(modules: modules)
        let resultsTask = Task { @MainActor in
            do {
                for try await result in transcriber.results where result.isFinal {
                    let startSeconds = CMTimeGetSeconds(result.range.start)
                    let endSeconds = CMTimeGetSeconds(result.range.end)
                    guard ScarecrowTranscriptCatchUp.canRepresentTranscriptIdentityRange(
                        startSeconds: startSeconds,
                        endSeconds: endSeconds
                    ) else {
                        throw ScarecrowTranscriptCatchUpError.invalidTranscriptRange
                    }
                    let transcript = ScarecrowSpeechTranscript(
                        text: String(result.text.characters),
                        startSeconds: startSeconds,
                        endSeconds: endSeconds,
                        isFinal: true
                    )
                    try onFinalTranscript(transcript)
                }
            } catch {
                await analyzer.cancelAndFinishNow()
                throw error
            }
        }

        do {
            try Task.checkCancellation()
            let lastSample = try await analyzer.analyzeSequence(from: file)
            guard let lastSample else { throw ScarecrowTranscriptCatchUpError.emptyAudio }
            let endSeconds = CMTimeGetSeconds(lastSample)
            guard endSeconds.isFinite else {
                throw ScarecrowTranscriptCatchUpError.analysisDidNotCoverAudio
            }
            try await analyzer.finalizeAndFinish(through: lastSample)
            try Task.checkCancellation()
            try await resultsTask.value
            return endSeconds
        } catch {
            await analyzer.cancelAndFinishNow()
            resultsTask.cancel()
            _ = try? await resultsTask.value
            throw error
        }
    }
}
