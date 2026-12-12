import AVFoundation
import CryptoKit
import Foundation
import ScarecrowShared
@_spi(Testing) @testable import ScarecrowiOS
import XCTest

@MainActor
final class ScarecrowSavedRecordingIntegrationTests: XCTestCase {
    // The common fixture uses a descriptive source ID. Actual phone admission
    // requires this canonical runtime ID, also used by the Mac integration.
    private let runtimeSessionID = "00000000-0000-4000-8000-0000000000e2"

    private struct Fixture: Decodable {
        struct Expected: Decodable { let event_counts: [String: Int] }
        let audio_base64: String
        let events_jsonl: String
        let manifest_json: String
        let manifest_digest: String
        let receipt_json: String
        let receipt_digest: String
        let expected: Expected
    }

    private actor ReceiptLossSender: ScarecrowNearbySending {
        struct Attempt: Sendable {
            let record: ScarecrowOutboxRecord
            let audio: Data
            let events: Data
            let manifest: Data
        }
        private let receipt: Data
        private let receiptDigest: String
        private var sent: [Attempt] = []

        init(receipt: Data, receiptDigest: String) {
            self.receipt = receipt
            self.receiptDigest = receiptDigest
        }

        nonisolated func destinationPairID() throws -> String? { "test-pair" }

        func send(record: ScarecrowOutboxRecord, packageDirectory: URL,
                  onProgress: @Sendable @escaping (ScarecrowProgress) -> Void) async throws -> ScarecrowNearbyReceiptEnvelope {
            sent.append(.init(record: record,
                audio: try Data(contentsOf: packageDirectory.appendingPathComponent("audio.wav")),
                events: try Data(contentsOf: packageDirectory.appendingPathComponent("iphone_events.jsonl")),
                manifest: try Data(contentsOf: packageDirectory.appendingPathComponent("manifest.json"))))
            if sent.count == 1 { throw ScarecrowNearbyError.timeout("synthetic receipt loss after peer commit") }
            return .init(sessionID: record.sessionID, receiptDigest: receiptDigest, receipt: receipt)
        }

        func attempts() -> [Attempt] { sent }
    }

    private func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    func testCommonFixtureSurvivesPhoneRestoreReceiptLossRetryAndExactPurge() async throws {
        let fixtureURL = try XCTUnwrap(Bundle(for: Self.self).url(
            forResource: "ios_mac_saved_recording", withExtension: "json"))
        let fixture = try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: fixtureURL))
        let audio = try XCTUnwrap(Data(base64Encoded: fixture.audio_base64))
        let events = Data(fixture.events_jsonl.utf8)
        let sourceManifest = try SessionManifestDocument.decodeCanonical(Data(fixture.manifest_json.utf8))
        let sourceReceipt = try PhoneImportReceipt.decodeCanonical(Data(fixture.receipt_json.utf8))
        XCTAssertEqual(try sourceManifest.validatedManifestDigest(), fixture.manifest_digest)
        XCTAssertEqual(try sourceReceipt.receiptDigest(), fixture.receipt_digest)
        XCTAssertEqual(digest(audio), sourceManifest.chunkSHA256)
        XCTAssertEqual(digest(events), sourceManifest.eventsSHA256)

        // Preserve every raw event, including unknown kinds. This restores a
        // persisted, verified library before its first send. Phase 1 exercises actual Stop
        // enrollment. Re-encoding EventsAsset here would drop the future kind.
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("saved-phone-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let libraryDirectory = root.appendingPathComponent("Library")
        let assetDirectory = libraryDirectory.appendingPathComponent("Assets").appendingPathComponent(runtimeSessionID)
        try FileManager.default.createDirectory(at: assetDirectory, withIntermediateDirectories: true)
        let libraryAudio = assetDirectory.appendingPathComponent("audio.wav")
        let libraryEvents = assetDirectory.appendingPathComponent("iphone_events.jsonl")
        try audio.write(to: libraryAudio, options: .atomic)
        try events.write(to: libraryEvents, options: .atomic)
        let record = ScarecrowRecordingLibraryRecord(sessionID: runtimeSessionID,
            createdAt: sourceManifest.createdAt, audioByteCount: Int64(audio.count), audioSHA256: digest(audio),
            eventsFileName: "iphone_events.jsonl", eventsByteCount: Int64(events.count), eventsSHA256: digest(events),
            hasVerifiedIPhoneAsset: true, firstSendEligible: true, updatedAt: sourceManifest.createdAt)
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([record]).write(to: libraryDirectory.appendingPathComponent("recording_library.json"), options: .atomic)

        // The runtime envelope is deliberately distinct from the pinned source
        // envelope; its immutable asset identities remain exactly the fixture's.
        let made = try SessionManifestDocument.make(sessionID: runtimeSessionID,
            chunkSHA256: digest(audio), chunkBytes: Int64(audio.count),
            eventsSHA256: digest(events), eventsBytes: Int64(events.count), createdAt: sourceManifest.createdAt)
        let runtimeManifest = try made.document.canonicalData()
        XCTAssertNotEqual(made.manifestDigest, fixture.manifest_digest)
        XCTAssertNotEqual(sourceReceipt.sessionID, runtimeSessionID)
        let receipt = PhoneImportReceipt(sessionID: runtimeSessionID, manifestDigest: made.manifestDigest,
            audioSHA256: digest(audio), eventsSHA256: digest(events), audioByteCount: Int64(audio.count),
            eventsByteCount: Int64(events.count), importedAt: sourceManifest.createdAt,
            eventCounts: fixture.expected.event_counts)
        let receiptData = try receipt.canonicalData()
        let sender = ReceiptLossSender(receipt: receiptData, receiptDigest: try receipt.receiptDigest())
        let outboxDirectory = root.appendingPathComponent("Outbox")
        let library = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        let outbox = ScarecrowOutbox(outboxDirectory: outboxDirectory,
            nearbySender: sender, recordingLibrary: library, autoPublish: false)
        let uploader = LiveScarecrowiOSUploader(recordingLibrary: library, outbox: outbox)
        try await uploader.prepare()
        let validatedAudio = try await library.validatedAssetURL(for: runtimeSessionID)
        let validatedEventsURL = try await library.validatedEventSidecarURL(for: runtimeSessionID)
        let validatedEvents = try XCTUnwrap(validatedEventsURL)
        XCTAssertEqual(try Data(contentsOf: validatedAudio), audio)
        XCTAssertEqual(try Data(contentsOf: validatedEvents), events)
        do {
            _ = try await uploader.retryPersistedUpload(sessionID: runtimeSessionID, onProgress: { _ in })
            XCTFail("Lost receipt must retain staging")
        } catch {
            guard case ScarecrowNearbyError.timeout = error else { return XCTFail("Unexpected error: \(error)") }
        }
        let initialAttempts = await sender.attempts()
        let firstAttempt = try XCTUnwrap(initialAttempts.first)
        XCTAssertEqual(firstAttempt.audio, audio)
        XCTAssertEqual(firstAttempt.events, events)
        XCTAssertEqual(firstAttempt.manifest, runtimeManifest)
        XCTAssertEqual(firstAttempt.record.manifestDigest, made.manifestDigest)
        XCTAssertTrue(outbox.hasRetainedBytes(for: runtimeSessionID))
        let unacknowledged = await library.record(for: runtimeSessionID)
        XCTAssertEqual(unacknowledged?.hasVerifiedMacAsset, false)
        XCTAssertEqual(unacknowledged?.firstSendEligible, false)
        XCTAssertEqual(try Data(contentsOf: libraryAudio), audio)
        XCTAssertEqual(try Data(contentsOf: libraryEvents), events)

        // A process restart retries the same package and validates the exact
        // Swift receipt before purging transport files, never library originals.
        let restoredLibrary = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        let restoredOutbox = ScarecrowOutbox(outboxDirectory: outboxDirectory,
            nearbySender: sender, recordingLibrary: restoredLibrary, autoPublish: false)
        let restored = LiveScarecrowiOSUploader(recordingLibrary: restoredLibrary, outbox: restoredOutbox)
        let result = try await restored.retryPersistedUpload(sessionID: runtimeSessionID, onProgress: { _ in })
        XCTAssertEqual(result?.manifestDigest, made.manifestDigest)
        let attempts = await sender.attempts()
        XCTAssertEqual(attempts.count, 2)
        XCTAssertTrue(attempts.allSatisfy { $0.audio == audio && $0.events == events && $0.manifest == runtimeManifest })
        let acknowledged = await restoredOutbox.package(for: runtimeSessionID)
        XCTAssertEqual(acknowledged?.state, .acknowledged)
        XCTAssertFalse(restoredOutbox.hasRetainedBytes(for: runtimeSessionID))
        let packageDirectory = outboxDirectory.appendingPathComponent(runtimeSessionID)
        for name in ["audio.wav", "iphone_events.jsonl", "manifest.json"] {
            XCTAssertFalse(FileManager.default.fileExists(atPath: packageDirectory.appendingPathComponent(name).path))
        }
        let retained = await restoredLibrary.record(for: runtimeSessionID)
        XCTAssertEqual(retained?.hasVerifiedIPhoneAsset, true)
        XCTAssertEqual(retained?.hasVerifiedMacAsset, true)
        XCTAssertEqual(retained?.audioSHA256, sourceManifest.chunkSHA256)
        XCTAssertEqual(retained?.eventsSHA256, sourceManifest.eventsSHA256)
        XCTAssertEqual(try Data(contentsOf: libraryAudio), audio)
        XCTAssertEqual(try Data(contentsOf: libraryEvents), events)
        _ = try await restored.retryPersistedUpload(sessionID: runtimeSessionID, onProgress: { _ in })
        let afterDuplicate = await sender.attempts()
        XCTAssertEqual(afterDuplicate.count, 2, "Exact acknowledgement makes later retry idempotent")

        // Post-receipt retention keeps the library WAV and events for saved detail.
        let retainedDetail = try await restoredLibrary.savedLineDetail(for: runtimeSessionID)
        XCTAssertEqual(retainedDetail.audioSHA256, sourceManifest.chunkSHA256)
        XCTAssertEqual(retainedDetail.eventsSHA256, sourceManifest.eventsSHA256)
        XCTAssertEqual(try Data(contentsOf: retainedDetail.audioURL), audio)
    }

    func testPM4DroppedBufferAndRestartProvenRangesDisableAmbiguousSeek() async throws {
        let sessionID = "00000000-0000-4000-8000-0000000000e4"
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("saved-pm4-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        // Distinct signals on either side of a restart at frame 16_000.
        let before = [Int16](repeating: 12_000, count: 16_000)
        let after = [Int16](repeating: -12_000, count: 16_000)
        let audioURL = root.appendingPathComponent("audio.wav")
        try writeWAV(before + after, to: audioURL)
        let audio = try Data(contentsOf: audioURL)
        let audioDigest = digest(audio)

        let started = Date(timeIntervalSince1970: 1_700_000_000)
        let provenBefore = ScarecrowSessionEvent.transcriptSegment(
            text: "before drop",
            rangeStartMilliseconds: 0,
            rangeEndMilliseconds: 500,
            captureOffsetMilliseconds: 0,
            commitSequence: 1,
            wavFrameTimelineVersion: 1,
            timestamp: started,
            id: "line-before")
        let ambiguous = ScarecrowSessionEvent.transcriptSegment(
            text: "across restart",
            rangeStartMilliseconds: 500,
            rangeEndMilliseconds: 1_500,
            captureOffsetMilliseconds: 0,
            commitSequence: 2,
            wavFrameTimelineVersion: 1,
            timestamp: started.addingTimeInterval(1),
            id: "line-ambiguous")
        let provenAfter = ScarecrowSessionEvent.transcriptSegment(
            text: "after restart",
            rangeStartMilliseconds: 1_000,
            rangeEndMilliseconds: 1_500,
            captureOffsetMilliseconds: 0,
            commitSequence: 3,
            wavFrameTimelineVersion: 1,
            timestamp: started.addingTimeInterval(2),
            id: "line-after")
        let transition = ScarecrowSessionEvent.lifecycle(
            event: "capture_transition",
            metadata: [
                "sample_frame": "16000",
                "sample_rate": "16000",
                "elapsed_gap": "0.250",
                "transition_kind": "interruption",
                "phase": "ended",
            ],
            timestamp: started.addingTimeInterval(0.5),
            id: "transition-restart")
        let gapOutcome = ScarecrowSpeechCloseOutcome(
            microphone: .stopped,
            audio: .durablyClosed,
            speech: .incomplete(reason: "fixture gap"),
            audioCoverage: .init(
                coveredAudioRange: .init(startSeconds: 0, endSeconds: 0.75),
                uncoveredAudioRange: .init(startSeconds: 0.75, endSeconds: 0.875)))
        let coverageGap = try XCTUnwrap(ScarecrowTranscriptCoverageGapEvents.make(
            gapOutcome, timestamp: started.addingTimeInterval(0.6)).first)
        XCTAssertEqual(coverageGap.lifecycleEvent, "transcript_coverage_gap")
        XCTAssertEqual(
            coverageGap.metadata?[ScarecrowEventMetadataKey.wavFrameTimelineVersion], "1")
        let untimed = ScarecrowSessionEvent(
            id: "line-untimed",
            kind: .transcriptSegment,
            timestamp: started.addingTimeInterval(3),
            text: "legacy untimed text")
        let unprovenLegacy = ScarecrowSessionEvent.transcriptSegment(
            text: "legacy timed text",
            rangeStartMilliseconds: 1_500,
            rangeEndMilliseconds: 1_650,
            captureOffsetMilliseconds: 0,
            commitSequence: 4,
            timestamp: started.addingTimeInterval(3.5),
            id: "line-legacy-timed")
        let exactReplay = ScarecrowSessionEvent.transcriptSegment(
            text: "verified replay line",
            rangeStartMilliseconds: 1_700,
            rangeEndMilliseconds: 1_900,
            captureOffsetMilliseconds: 1_700,
            commitSequence: 5,
            sourceID: "file-catch-up",
            timestamp: started.addingTimeInterval(4),
            id: "catchup-verified-fixture")
        let eventsAsset = ScarecrowEventsAsset(events: [
            provenBefore, transition, coverageGap, ambiguous, provenAfter, untimed,
            unprovenLegacy, exactReplay,
        ])
        let eventsData = try eventsAsset.canonicalJSONLData()

        let libraryDirectory = root.appendingPathComponent("Library")
        let library = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await library.start()
        _ = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: started,
            audioSourceURL: audioURL,
            isIncomplete: false,
            eventsAsset: eventsAsset)

        let detail = try await library.savedLineDetail(for: sessionID)
        XCTAssertEqual(detail.wavFrameCount, 32_000)
        XCTAssertEqual(detail.lines.map(\.id), [
            "line-before", "line-ambiguous", "line-after", "line-untimed",
            "line-legacy-timed", "catchup-verified-fixture",
        ])

        let beforeLine = try XCTUnwrap(detail.lines.first { $0.id == "line-before" })
        XCTAssertEqual(beforeLine.provenFrameRange, .init(startFrame: 0, endFrame: 8_000))
        let beforePCM = try ScarecrowSavedLineTimeline.pcmSlice(
            wavData: audio, range: try XCTUnwrap(beforeLine.provenFrameRange))
        XCTAssertEqual(beforePCM.count, 8_000 * 2)
        XCTAssertTrue(beforePCM.withUnsafeBytes { raw in
            (0..<8_000).allSatisfy { index in
                raw.loadUnaligned(fromByteOffset: index * 2, as: Int16.self).littleEndian == 12_000
            }
        })

        let afterLine = try XCTUnwrap(detail.lines.first { $0.id == "line-after" })
        XCTAssertEqual(afterLine.provenFrameRange, .init(startFrame: 16_000, endFrame: 24_000))
        let afterPCM = try ScarecrowSavedLineTimeline.pcmSlice(
            wavData: audio, range: try XCTUnwrap(afterLine.provenFrameRange))
        XCTAssertTrue(afterPCM.withUnsafeBytes { raw in
            (0..<8_000).allSatisfy { index in
                raw.loadUnaligned(fromByteOffset: index * 2, as: Int16.self).littleEndian == -12_000
            }
        })

        let ambiguousLine = try XCTUnwrap(detail.lines.first { $0.id == "line-ambiguous" })
        XCTAssertEqual(ambiguousLine.seekability, .ambiguous)
        XCTAssertFalse(ambiguousLine.canSeek)
        XCTAssertEqual(ambiguousLine.text, "across restart")

        let untimedLine = try XCTUnwrap(detail.lines.first { $0.id == "line-untimed" })
        XCTAssertEqual(untimedLine.seekability, .untimed)
        XCTAssertFalse(untimedLine.canSeek)

        let legacyTimedLine = try XCTUnwrap(detail.lines.first { $0.id == "line-legacy-timed" })
        XCTAssertEqual(legacyTimedLine.seekability, .ambiguous)
        XCTAssertEqual(legacyTimedLine.text, "legacy timed text")
        XCTAssertFalse(legacyTimedLine.canSeek)

        let exactReplayLine = try XCTUnwrap(detail.lines.first { $0.id == "catchup-verified-fixture" })
        XCTAssertEqual(exactReplayLine.provenFrameRange, .init(startFrame: 27_200, endFrame: 30_400))

        // Playback owner plays proven endpoints and switches cleanly.
        let owner = ScarecrowSavedLinePlaybackOwner()
        let firstPreparation = Task {
            try await owner.play(line: beforeLine, detail: detail)
        }
        while owner.preparingLineID == nil { await Task.yield() }
        try await owner.play(line: beforeLine, detail: detail)
        XCTAssertEqual(owner.preparingLineID, "line-before")
        try await firstPreparation.value
        XCTAssertEqual(owner.playingLineID, "line-before")
        XCTAssertTrue(owner.isPlaying)
        try await owner.play(line: afterLine, detail: detail)
        XCTAssertEqual(owner.playingLineID, "line-after")
        owner.stop()
        XCTAssertNil(owner.playingLineID)
        XCTAssertFalse(owner.isPlaying)

        do {
            try await owner.play(line: ambiguousLine, detail: detail)
            XCTFail("an ambiguous line must not seek")
        } catch {
            XCTAssertEqual(error as? ScarecrowSavedLinePlaybackError, .rangeUnavailable)
        }

        owner.setCaptureActive(true)
        do {
            try await owner.play(line: beforeLine, detail: detail)
            XCTFail("saved playback must not take audio from capture")
        } catch {
            XCTAssertEqual(error as? ScarecrowSavedLinePlaybackError, .captureActive)
        }
        owner.setCaptureActive(false)

        // Source mismatch refuses playback without inventing an offset.
        var alteredAudio = audio
        alteredAudio[alteredAudio.count - 1] ^= 0x01
        try alteredAudio.write(to: detail.audioURL, options: .atomic)
        do {
            try await owner.play(line: beforeLine, detail: detail)
            XCTFail("a changed WAV must not play")
        } catch {
            XCTAssertEqual(error as? ScarecrowSavedLinePlaybackError, .sourceMismatch)
        }
        // Restore original bytes for derived-sidecar and interruption checks below.
        try audio.write(to: detail.audioURL, options: .atomic)

        // Simulated interruption relinquishes ownership.
        try await owner.play(line: beforeLine, detail: detail)
        NotificationCenter.default.post(
            name: AVAudioSession.routeChangeNotification,
            object: AVAudioSession.sharedInstance(),
            userInfo: [AVAudioSessionRouteChangeReasonKey: AVAudioSession.RouteChangeReason.categoryChange.rawValue])
        let categoryChangeDoesNotStopPlayback = expectation(description: "own category change does not stop playback")
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) {
            XCTAssertEqual(owner.playingLineID, "line-before")
            categoryChangeDoesNotStopPlayback.fulfill()
        }
        await fulfillment(of: [categoryChangeDoesNotStopPlayback], timeout: 1)
        NotificationCenter.default.post(
            name: AVAudioSession.interruptionNotification,
            object: AVAudioSession.sharedInstance(),
            userInfo: [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.began.rawValue])
        let interrupted = expectation(description: "interruption relinquishes")
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) {
            XCTAssertNil(owner.playingLineID)
            interrupted.fulfill()
        }
        await fulfillment(of: [interrupted], timeout: 1)

        // Recovered derived sidecar identity remains the active timed journal.
        let derivedRelative = "RecoveryRevisions/recovered-\(audioDigest).jsonl"
        let assetDirectory = libraryDirectory.appendingPathComponent("Assets/\(sessionID)")
        let derivedURL = assetDirectory.appendingPathComponent(derivedRelative)
        try FileManager.default.createDirectory(
            at: derivedURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        let derivedEvents = ScarecrowEventsAsset(events: eventsAsset.events + [
            .transcriptSegment(
                text: "recovered line",
                rangeStartMilliseconds: 1_500,
                rangeEndMilliseconds: 1_750,
                captureOffsetMilliseconds: 0,
                commitSequence: 4,
                sourceID: "legacy-file-catch-up",
                timestamp: started.addingTimeInterval(4),
                id: "legacy-catchup-verified-fixture"),
        ])
        let derivedData = try derivedEvents.canonicalJSONLData()
        try derivedData.write(to: derivedURL, options: .atomic)
        guard var record = await library.record(for: sessionID) else {
            return XCTFail("expected library record for derived sidecar promotion")
        }
        record.originalEventsFileName = record.eventsFileName
        record.originalEventsByteCount = record.eventsByteCount
        record.originalEventsSHA256 = record.eventsSHA256
        record.eventsByteCount = Int64(derivedData.count)
        record.eventsSHA256 = digest(derivedData)
        record.derivedEventsFileName = derivedRelative
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([record]).write(
            to: libraryDirectory.appendingPathComponent("recording_library.json"), options: .atomic)
        let relaunched = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await relaunched.start()
        let derivedDetail = try await relaunched.savedLineDetail(for: sessionID)
        XCTAssertEqual(derivedDetail.derivedEventsFileName, derivedRelative)
        XCTAssertEqual(derivedDetail.eventsSHA256, digest(derivedData))
        XCTAssertTrue(derivedDetail.lines.contains { $0.id == "legacy-catchup-verified-fixture" })
        let recovered = try XCTUnwrap(derivedDetail.lines.first { $0.id == "legacy-catchup-verified-fixture" })
        XCTAssertEqual(recovered.provenFrameRange, .init(startFrame: 24_000, endFrame: 28_000))
    }

    func testSavedLineDetailRejectsUnavailableProofAndKeepsIncompleteReadable() async throws {
        let sessionID = "00000000-0000-4000-8000-0000000000e5"
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("saved-untimed-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let audioURL = root.appendingPathComponent("audio.wav")
        try writeWAV([Int16](repeating: 0, count: 1_600), to: audioURL)
        let events = ScarecrowEventsAsset(events: [
            .init(id: "note-1", kind: .note, timestamp: Date(), text: "manual note"),
            .init(id: "t-1", kind: .transcriptSegment, timestamp: Date(), text: "incomplete text"),
            .transcriptSegment(
                text: "legacy range outside wav",
                rangeStartMilliseconds: 0,
                rangeEndMilliseconds: 5_000,
                captureOffsetMilliseconds: 0,
                commitSequence: 1,
                id: "t-legacy"),
        ])
        let library = ScarecrowRecordingLibrary(libraryDirectory: root.appendingPathComponent("Library"))
        try await library.start()
        _ = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: Date(),
            audioSourceURL: audioURL,
            isIncomplete: true,
            eventsAsset: events)
        let detail = try await library.savedLineDetail(for: sessionID)
        XCTAssertTrue(detail.isIncomplete)
        XCTAssertEqual(detail.lines.map(\.id), ["t-1", "t-legacy"])
        XCTAssertTrue(detail.lines.allSatisfy { !$0.canSeek })
        XCTAssertEqual(detail.lines.map(\.text), ["incomplete text", "legacy range outside wav"])
    }

    private func writeWAV(_ samples: [Int16], to url: URL) throws {
        let writer = ScarecrowWAVWriter(url: url)
        try writer.open()
        try samples.withUnsafeBufferPointer { try writer.append($0) }
        try writer.closeDurably()
    }
}
