import CryptoKit
import Foundation
import XCTest
@testable import ScarecrowShared

final class ScarecrowSavedRecordingContractTests: XCTestCase {
    private struct Fixture: Decodable {
        struct Expected: Decodable {
            let known_event_count: Int
            let event_counts: [String: Int]
            let texts: [String]
            let elapsed: [Int]
        }
        struct Legacy: Decodable {
            let manifest_json: String
            let manifest_digest: String
            let receipt_json: String
            let transcript_jsonl: String
            let event_jsonl: String
        }
        let directory: String
        let audio_base64: String
        let events_jsonl: String
        let manifest_json: String
        let manifest_digest: String
        let receipt_json: String
        let receipt_digest: String
        let transcript_jsonl: String
        let expected: Expected
        let legacy: Legacy
    }

    private func fixture() throws -> Fixture {
        // Resource lookup remains valid when launched outside the checkout.
        let url = try XCTUnwrap(Bundle(for: Self.self).url(
            forResource: "ios_mac_saved_recording", withExtension: "json"))
        return try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: url))
    }

    private func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    func testCanonicalManifestAndReceiptBindExactSourceBytes() throws {
        let fixture = try fixture()
        let audio = try XCTUnwrap(Data(base64Encoded: fixture.audio_base64))
        let events = Data(fixture.events_jsonl.utf8)
        let manifest = try SessionManifestDocument.decodeCanonical(Data(fixture.manifest_json.utf8))
        XCTAssertEqual(manifest.v, 2)
        XCTAssertEqual(try manifest.validatedManifestDigest(), fixture.manifest_digest)
        XCTAssertEqual(manifest.chunkSHA256, digest(audio))
        XCTAssertEqual(manifest.chunkBytes, Int64(audio.count))
        XCTAssertEqual(manifest.eventsSHA256, digest(events))
        XCTAssertEqual(manifest.eventsBytes, Int64(events.count))
        let made = try SessionManifestDocument.make(
            sessionID: manifest.sessionID, chunkSHA256: digest(audio),
            chunkBytes: Int64(audio.count), eventsSHA256: digest(events),
            eventsBytes: Int64(events.count), createdAt: manifest.createdAt)
        XCTAssertEqual(made.manifestDigest, fixture.manifest_digest)
        XCTAssertEqual(try made.document.canonicalData(), Data(fixture.manifest_json.utf8))
        let receipt = try PhoneImportReceipt.decodeCanonical(Data(fixture.receipt_json.utf8))
        XCTAssertEqual(try receipt.receiptDigest(), fixture.receipt_digest)
        XCTAssertEqual(receipt.eventCounts, fixture.expected.event_counts)
        try receipt.validate(
            expectedSessionID: manifest.sessionID,
            expectedManifestDigest: fixture.manifest_digest,
            expectedAudioSHA256: digest(audio), expectedAudioByteCount: Int64(audio.count),
            expectedEventsSHA256: digest(events), expectedEventsByteCount: Int64(events.count))
        var mutatedAudio = audio
        mutatedAudio[mutatedAudio.count - 1] ^= 1
        XCTAssertThrowsError(try receipt.validate(
            expectedSessionID: manifest.sessionID, expectedManifestDigest: fixture.manifest_digest,
            expectedAudioSHA256: digest(mutatedAudio), expectedAudioByteCount: Int64(audio.count)))
        var mutatedEvents = events
        mutatedEvents[mutatedEvents.count - 1] ^= 1
        XCTAssertThrowsError(try receipt.validate(
            expectedSessionID: manifest.sessionID, expectedManifestDigest: fixture.manifest_digest,
            expectedAudioSHA256: digest(audio), expectedAudioByteCount: Int64(audio.count),
            expectedEventsSHA256: digest(mutatedEvents), expectedEventsByteCount: Int64(events.count)))
    }

    func testTimingUnicodeUnknownKindsAndPinnedProjection() throws {
        let fixture = try fixture()
        let asset = try ScarecrowEventsAsset.decodeCanonicalJSONL(Data(fixture.events_jsonl.utf8))
        XCTAssertEqual(asset.events.count, fixture.expected.known_event_count)
        XCTAssertEqual(asset.eventCounts(), fixture.expected.event_counts)
        XCTAssertFalse(asset.events.contains { $0.id == "future" })
        let segments = asset.events.filter { $0.kind == .transcriptSegment }
        XCTAssertEqual(segments.map { $0.metadata?["range_start_ms"] }, ["1250", "3000"])
        XCTAssertEqual(segments.map { $0.metadata?["range_end_ms"] }, ["2750", "3500"])
        XCTAssertEqual(segments.map { $0.metadata?["commit_sequence"] }, ["1", "2"])
        let projected = try asset.legacyTranscriptJSONL(sessionDirectory: fixture.directory)
        XCTAssertEqual(projected, Data(fixture.transcript_jsonl.utf8))
        let rows = try String(decoding: projected, as: UTF8.self).split(separator: "\n").map {
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any])
        }
        let entries = rows.filter { ["transcript", "note"].contains($0["type"] as? String ?? "") }
        XCTAssertEqual(entries.compactMap { $0["text"] as? String }, fixture.expected.texts)
        XCTAssertEqual(entries.compactMap { $0["elapsed"] as? Int }, fixture.expected.elapsed)
    }

    func testLegacyAudioOnlyAndLegacyEventRemainReadable() throws {
        let fixture = try fixture()
        let manifest = try SessionManifestDocument.decodeCanonical(Data(fixture.legacy.manifest_json.utf8))
        XCTAssertEqual(manifest.v, 1)
        XCTAssertNil(manifest.eventsSHA256)
        XCTAssertEqual(try manifest.validatedManifestDigest(), fixture.legacy.manifest_digest)
        let audio = try XCTUnwrap(Data(base64Encoded: fixture.audio_base64))
        let made = try SessionManifestDocument.make(
            sessionID: manifest.sessionID, chunkSHA256: digest(audio),
            chunkBytes: Int64(audio.count), createdAt: manifest.createdAt)
        XCTAssertEqual(try made.document.canonicalData(), Data(fixture.legacy.manifest_json.utf8))
        let receipt = try PhoneImportReceipt.decodeCanonical(Data(fixture.legacy.receipt_json.utf8))
        try receipt.validate(
            expectedSessionID: manifest.sessionID,
            expectedManifestDigest: fixture.legacy.manifest_digest,
            expectedAudioSHA256: digest(audio), expectedAudioByteCount: Int64(audio.count))
        let empty = try ScarecrowEventsAsset.decodeCanonicalJSONL(Data())
        XCTAssertEqual(try empty.legacyTranscriptJSONL(sessionDirectory: fixture.directory),
                       Data(fixture.legacy.transcript_jsonl.utf8))
        let legacy = try ScarecrowEventsAsset.decodeCanonicalJSONL(Data(fixture.legacy.event_jsonl.utf8))
        XCTAssertEqual(legacy.events.first?.kind, .transcriptSegment)
        XCTAssertEqual(legacy.events.first?.text, "Legacy café")
        XCTAssertEqual(legacy.events.first?.metadata?["capture_offset_ms"], "4000")
    }
}
