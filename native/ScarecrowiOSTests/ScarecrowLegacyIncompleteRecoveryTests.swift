import AVFoundation
import Foundation
import ScarecrowShared
@testable import ScarecrowiOS
import XCTest

@MainActor
final class ScarecrowLegacyIncompleteRecoveryTests: XCTestCase {
    private final class StubAnalyzer: ScarecrowClosedAudioAnalyzing {
        let transcripts: [ScarecrowSpeechTranscript]
        let sampleFrameCount: Int64

        init(transcripts: [ScarecrowSpeechTranscript], sampleFrameCount: Int64) {
            self.transcripts = transcripts
            self.sampleFrameCount = sampleFrameCount
        }

        func analyze(
            _ file: AVAudioFile,
            onFinalTranscript: @escaping @MainActor (ScarecrowSpeechTranscript) throws -> Void
        ) async throws -> Double {
            XCTAssertEqual(file.length, sampleFrameCount)
            for transcript in transcripts { try onFinalTranscript(transcript) }
            return Double(sampleFrameCount - 1) / 16_000
        }
    }

    func testPromotesLegacyRowWithNewTranscriptAndPreservesOriginalIdentityAndEvents() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "00000000-0000-4000-8000-000000000201"
        let libraryDirectory = root.appendingPathComponent("RecordingLibrary", isDirectory: true)
        let outboxDirectory = root.appendingPathComponent("Outbox", isDirectory: true)
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: libraryDirectory,
            migratingOutboxDirectory: outboxDirectory)
        try await library.start()
        let sourceWAV = try makeWAV(in: root, sampleFrames: 16_000, id: sessionID)
        let sourceEvents = ScarecrowEventsAsset(events: [
            .note(text: "Keep this note", timestamp: Date(timeIntervalSince1970: 9), id: "legacy-note"),
            .transcriptSegment(
                text: "already captured",
                rangeStartMilliseconds: 0,
                rangeEndMilliseconds: 400,
                captureOffsetMilliseconds: 0,
                commitSequence: 1,
                timestamp: Date(timeIntervalSince1970: 2),
                id: "legacy-transcript"),
        ])
        let record = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 1),
            audioSourceURL: sourceWAV,
            isIncomplete: true,
            eventsAsset: sourceEvents)
        let assetDirectory = libraryDirectory.appendingPathComponent("Assets", isDirectory: true)
            .appendingPathComponent(sessionID, isDirectory: true)
        let originalWAV = try Data(contentsOf: assetDirectory.appendingPathComponent("audio.wav"))
        let originalSidecar = try Data(contentsOf: assetDirectory.appendingPathComponent("iphone_events.jsonl"))

        let analyzer = StubAnalyzer(transcripts: [
            .init(text: "already captured", startSeconds: 0.02, endSeconds: 0.34, isFinal: true),
            .init(text: "newly recovered", startSeconds: 0.5, endSeconds: 0.75, isFinal: true),
        ], sampleFrameCount: 16_000)
        let recovered = try await library.recoverLegacyIncompleteLocalRecord(
            sessionID: sessionID,
            catchUp: ScarecrowTranscriptCatchUp(analyzer: analyzer))

        XCTAssertEqual(recovered.sessionID, record.sessionID)
        XCTAssertFalse(recovered.isIncomplete)
        XCTAssertEqual(recovered.transferState, .waiting)
        XCTAssertEqual(recovered.audioByteCount, record.audioByteCount)
        XCTAssertEqual(recovered.audioSHA256, record.audioSHA256)
        XCTAssertEqual(recovered.derivedEventsFileName, "RecoveryRevisions/recovered-\(record.audioSHA256).jsonl")
        XCTAssertEqual(recovered.originalEventsFileName, "iphone_events.jsonl")
        XCTAssertEqual(recovered.originalEventsByteCount, record.eventsByteCount)
        XCTAssertEqual(recovered.originalEventsSHA256, record.eventsSHA256)
        XCTAssertEqual(try Data(contentsOf: assetDirectory.appendingPathComponent("audio.wav")), originalWAV)
        XCTAssertEqual(try Data(contentsOf: assetDirectory.appendingPathComponent("iphone_events.jsonl")), originalSidecar)

        let sidecarURL = try await library.validatedEventSidecarURL(for: sessionID)
        let recoveredSidecarURL = try XCTUnwrap(sidecarURL)
        let recoveredSidecar = try Data(contentsOf: recoveredSidecarURL)
        XCTAssertTrue(recoveredSidecar.starts(with: originalSidecar))
        let recoveredEvents = try ScarecrowEventsAsset.decodeCanonicalJSONL(recoveredSidecar).events
        XCTAssertTrue(recoveredEvents.contains(where: { $0.id == "legacy-note" && $0.text == "Keep this note" }))
        XCTAssertTrue(recoveredEvents.contains(where: { $0.id == "legacy-transcript" && $0.text == "already captured" }))
        XCTAssertEqual(recoveredEvents.filter { $0.text == "already captured" }.count, 1)
        let newEvent = try XCTUnwrap(recoveredEvents.first(where: { $0.text == "newly recovered" }))
        XCTAssertEqual(newEvent.metadata?[ScarecrowEventMetadataKey.rangeStartMilliseconds], "500")
        XCTAssertEqual(newEvent.metadata?[ScarecrowEventMetadataKey.rangeEndMilliseconds], "750")
        let validatedAudioURL = try await library.validatedAssetURL(for: sessionID)
        XCTAssertEqual(validatedAudioURL.lastPathComponent, "audio.wav")

        let relaunched = ScarecrowRecordingLibrary(
            libraryDirectory: libraryDirectory,
            migratingOutboxDirectory: outboxDirectory)
        try await relaunched.start()
        let restoredRecord = await relaunched.record(for: sessionID)
        let restored = try XCTUnwrap(restoredRecord)
        XCTAssertEqual(restored.derivedEventsFileName, recovered.derivedEventsFileName)
        XCTAssertFalse(restored.isIncomplete)
        let restoredSidecarURL = try await relaunched.validatedEventSidecarURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: try XCTUnwrap(restoredSidecarURL)), recoveredSidecar)
    }

    func testSilenceCompletesAudioOnlyLegacyRowWithoutInventingEvents() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "00000000-0000-4000-8000-000000000202"
        let libraryDirectory = root.appendingPathComponent("RecordingLibrary", isDirectory: true)
        let outboxDirectory = root.appendingPathComponent("Outbox", isDirectory: true)
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: libraryDirectory,
            migratingOutboxDirectory: outboxDirectory)
        try await library.start()
        let sourceWAV = try makeWAV(in: root, sampleFrames: 16_000, id: sessionID)
        _ = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 1),
            audioSourceURL: sourceWAV,
            isIncomplete: true)

        let recovered = try await library.recoverLegacyIncompleteLocalRecord(
            sessionID: sessionID,
            catchUp: ScarecrowTranscriptCatchUp(analyzer: StubAnalyzer(transcripts: [], sampleFrameCount: 16_000)))

        XCTAssertFalse(recovered.isIncomplete)
        XCTAssertNil(recovered.eventsFileName)
        XCTAssertNil(recovered.derivedEventsFileName)
        let sidecarURL = try await library.validatedEventSidecarURL(for: sessionID)
        XCTAssertNil(sidecarURL)
        _ = try await library.validatedAssetURL(for: sessionID)
    }

    func testCorruptOrMissingAudioRetainsIncompleteRowAndDoesNotPublishRevision() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let libraryDirectory = root.appendingPathComponent("RecordingLibrary", isDirectory: true)
        let outboxDirectory = root.appendingPathComponent("Outbox", isDirectory: true)
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: libraryDirectory,
            migratingOutboxDirectory: outboxDirectory)
        try await library.start()

        for (index, shouldRemoveAudio) in [(3, false), (4, true)] {
            let sessionID = String(format: "00000000-0000-4000-8000-%012d", index)
            let sourceWAV = try makeWAV(in: root, sampleFrames: 16_000, id: sessionID)
            _ = try await library.commitLocalRecording(
                sessionID: sessionID,
                createdAt: Date(timeIntervalSince1970: 1),
                audioSourceURL: sourceWAV,
                isIncomplete: true)
            let libraryAudio = libraryDirectory.appendingPathComponent("Assets", isDirectory: true)
                .appendingPathComponent(sessionID, isDirectory: true).appendingPathComponent("audio.wav")
            if shouldRemoveAudio {
                try FileManager.default.removeItem(at: libraryAudio)
            } else {
                try Data(repeating: 0x5A, count: 64).write(to: libraryAudio, options: .atomic)
            }

            do {
                _ = try await library.recoverLegacyIncompleteLocalRecord(
                    sessionID: sessionID,
                    catchUp: ScarecrowTranscriptCatchUp(analyzer: StubAnalyzer(transcripts: [], sampleFrameCount: 16_000)))
                XCTFail("Unavailable or changed source audio must not be promoted")
            } catch {
                XCTAssertNotNil(error)
            }
            let unchangedRecord = await library.record(for: sessionID)
            let unchanged = try XCTUnwrap(unchangedRecord)
            XCTAssertTrue(unchanged.isIncomplete)
            XCTAssertNil(unchanged.derivedEventsFileName)
            XCTAssertNil(unchanged.originalEventsSHA256)
        }
    }

    func testOutboxIdentityBlocksPromotion() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "00000000-0000-4000-8000-000000000205"
        let libraryDirectory = root.appendingPathComponent("RecordingLibrary", isDirectory: true)
        let outboxDirectory = root.appendingPathComponent("Outbox", isDirectory: true)
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: libraryDirectory,
            migratingOutboxDirectory: outboxDirectory)
        try await library.start()
        let sourceWAV = try makeWAV(in: root, sampleFrames: 16_000, id: sessionID)
        _ = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 1),
            audioSourceURL: sourceWAV,
            isIncomplete: true)
        try FileManager.default.createDirectory(
            at: outboxDirectory.appendingPathComponent(sessionID, isDirectory: true),
            withIntermediateDirectories: true)

        do {
            _ = try await library.recoverLegacyIncompleteLocalRecord(
                sessionID: sessionID,
                catchUp: ScarecrowTranscriptCatchUp(analyzer: StubAnalyzer(transcripts: [], sampleFrameCount: 16_000)))
            XCTFail("Potentially transmitted recordings must keep their original identity")
        } catch let error as ScarecrowRecordingLibraryError {
            guard case .storage = error else { return XCTFail("Unexpected error: \(error)") }
        }
        let unchangedRecord = await library.record(for: sessionID)
        XCTAssertTrue(try XCTUnwrap(unchangedRecord).isIncomplete)
    }

    private func temporaryDirectory() throws -> URL {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(
            "scarecrow-legacy-recovery-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        return directory
    }

    private func makeWAV(in directory: URL, sampleFrames: Int, id: String) throws -> URL {
        let url = directory.appendingPathComponent("scarecrow-\(id).wav")
        let writer = ScarecrowWAVWriter(url: url)
        try writer.open()
        let silence = [Int16](repeating: 0, count: 2_048)
        var remaining = sampleFrames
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
}
