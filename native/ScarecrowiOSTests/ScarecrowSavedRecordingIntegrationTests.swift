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
        // persisted, verified library; Phase 1 separately exercises actual Stop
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
            hasVerifiedIPhoneAsset: true, updatedAt: sourceManifest.createdAt)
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
        let cloud = ScarecrowOutboxTests.MockOutboxCloudTransport()
        let outboxDirectory = root.appendingPathComponent("Outbox")
        let library = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        let outbox = ScarecrowOutbox(outboxDirectory: outboxDirectory, transport: cloud,
            nearbySender: sender, recordingLibrary: library, deliveryPolicy: .nearbyOnly, autoPublish: false)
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
        XCTAssertEqual(try Data(contentsOf: libraryAudio), audio)
        XCTAssertEqual(try Data(contentsOf: libraryEvents), events)

        // A process restart retries the same package and validates the exact
        // Swift receipt before purging transport files, never library originals.
        let restoredLibrary = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        let restoredOutbox = ScarecrowOutbox(outboxDirectory: outboxDirectory, transport: cloud,
            nearbySender: sender, recordingLibrary: restoredLibrary, deliveryPolicy: .nearbyOnly, autoPublish: false)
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
        XCTAssertEqual(cloud.cloudCallCount, 0)
    }
}
